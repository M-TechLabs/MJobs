"""MJ-REQ-234: remaining source adapters share the central rate gate contract."""
from __future__ import annotations

import httpx
import pytest

from services.discovery.sources import http_client
from services.discovery.sources.arbeitnow import Arbeitnow
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RateGate, SourceHttpClient
from services.discovery.sources.remoteok import RemoteOK
from services.discovery.sources.usajobs import USAJobs
from services.discovery.sources.wwr import WeWorkRemotely
from services.discovery.sources.yubhub import YubHub
from workers.operations import OperationCancelled


class _Check:
    def __call__(self):
        pass

    def remaining_seconds(self):
        return 10.0


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(
    ("factory", "expected_interval"),
    [
        (lambda: Arbeitnow(rate_limit=600), 0.1),
        (lambda: RemoteOK(rate_limit=600), 0.1),
        (lambda: WeWorkRemotely(rate_limit=600), 0.1),
        (lambda: USAJobs(rate_limit=600), 0.1),
        (lambda: YubHub(rate_limit=30), 2.0),
        (lambda: BrowserCollection(
            "fixture", check=_Check(),
            trusted_origin="http://127.0.0.1:18080", rate_limit=60), 1.0),
    ],
)
def test_remaining_adapters_use_shared_rate_gate_pacing(
        monkeypatch, factory, expected_interval):
    clock = _Clock()
    monkeypatch.setattr(http_client.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(http_client.time, "sleep", clock.sleep)

    adapter = factory()
    assert isinstance(adapter._rate_gate, RateGate)
    adapter._wait_for_rate_limit()
    assert clock.now == 0.0
    adapter._wait_for_rate_limit()

    assert clock.now == pytest.approx(expected_interval)
    assert clock.sleeps
    assert all(0 < delay <= 0.05 for delay in clock.sleeps)


def test_rate_gate_rebases_after_late_wake_and_keeps_cancellation(monkeypatch):
    clock = _Clock()
    original_sleep = clock.sleep
    overshoot = [True]

    def sleep(seconds):
        original_sleep(seconds)
        if overshoot[0]:
            overshoot[0] = False
            clock.now += 5.0

    monkeypatch.setattr(http_client.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(http_client.time, "sleep", sleep)
    gate = RateGate()

    gate.wait(60, check=lambda: None, poll_interval=0.05)
    clock.now += 0.2
    gate.wait(60, check=lambda: None, poll_interval=0.05)
    rebased_at = clock.now
    sleeps_before = len(clock.sleeps)
    gate.wait(60, check=lambda: None, poll_interval=0.05)
    assert clock.now - rebased_at == pytest.approx(1.0)
    assert len(clock.sleeps) > sleeps_before

    stopped = []
    stop = OperationCancelled("synthetic rate cancellation")

    def check():
        if stopped:
            raise stop

    gate.wait(1, check=check, poll_interval=0.05)
    stopped.append(True)
    with pytest.raises(OperationCancelled) as failure:
        gate.wait(1, check=check, poll_interval=0.05)
    assert failure.value is stop


def test_rate_gate_respects_remaining_budget_without_dispatch_or_long_sleep(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(http_client.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(http_client.time, "sleep", clock.sleep)
    gate = RateGate()
    gate.wait(60, check=lambda: None, poll_interval=0.05)

    def remaining():
        return max(0.0, 0.25 - clock.now)

    with pytest.raises(SourceError) as failure:
        gate.wait(60, check=lambda: None, poll_interval=0.05,
                  remaining_seconds=remaining)
    assert failure.value.code == "SOURCE_TIME_LIMIT"
    assert clock.now == pytest.approx(0.25)
    assert all(0 < delay <= 0.05 for delay in clock.sleeps)


def test_source_http_client_delegates_admission_to_rate_gate(monkeypatch):
    calls = []
    gate = RateGate()

    def wait(rate_limit, *, check, poll_interval, remaining_seconds=None):
        calls.append((rate_limit, check, poll_interval, remaining_seconds))

    monkeypatch.setattr(gate, "wait", wait)
    check = lambda: None
    client = SourceHttpClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, content=b"{}")),
        check=check, rate_limit=17, rate_gate=gate,
    )
    client._wait_for_rate_limit(0.02, check=check)
    assert calls == [(17, check, 0.02, None)]
