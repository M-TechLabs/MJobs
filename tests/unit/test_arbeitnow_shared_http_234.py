"""Synthetic parity controls for Arbeitnow's shared bounded HTTP path."""
import json
import socket

import httpx
import pytest

from services.discovery.sources import arbeitnow as arbeitnow_module
from services.discovery.sources.arbeitnow import API_URL, Arbeitnow, _finite_json_float, _invalid_json_constant
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from workers.operations import OperationCancelled


@pytest.fixture(autouse=True)
def deny_real_sockets(monkeypatch):
    """Keep every test in this synthetic suite hermetic even if a transport patch is missed."""
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real network access is forbidden in this synthetic suite")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    yield
    assert attempts == [], "synthetic suite attempted a real socket connection"


def test_strict_policy_and_remotive_defaults_are_independent():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=b'{"value":NaN}', headers={"content-type": "application/json"})

    transport = httpx.MockTransport(respond)
    default = SourceHttpClient(transport=transport)
    assert default.get_json("https://fixture.invalid/jobs")["value"] != 0
    strict = SourceHttpClient(transport=transport, user_agent="MJobs-Discovery/1.0",
                              max_body_bytes=1000, log_label="arbeitnow")
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        strict.get_json("https://fixture.invalid/jobs", content_type="application/json",
                        parse_constant=_invalid_json_constant, parse_float=_finite_json_float)
    assert len(requests) == 2


def test_arbeitnow_shared_transport_keeps_one_request_identity_status_and_sanitized_errors(caplog):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "17"}, text="private diagnostic")

    adapter = Arbeitnow(transport=httpx.MockTransport(respond))
    with pytest.raises(SourceError) as failure:
        adapter.search()
    assert failure.value.code == "SOURCE_RATE_LIMITED"
    assert failure.value.retry_seconds == 17
    assert len(requests) == 1
    assert requests[0].url == API_URL
    assert requests[0].headers["user-agent"] == "MJobs-Discovery/1.0"
    assert requests[0].headers["accept"] == "application/json"
    assert "private diagnostic" not in caplog.text


def test_cancelled_transport_keeps_native_exception_and_releases_semaphore():
    cancelled = []
    stop = OperationCancelled("synthetic cancellation")

    def respond(_request):
        cancelled.append(True)
        raise httpx.ReadTimeout("private transport detail")

    def check():
        if cancelled:
            raise stop

    adapter = Arbeitnow(transport=httpx.MockTransport(respond), check=check)
    with pytest.raises(OperationCancelled) as failure:
        adapter.search()
    assert failure.value is stop
    assert adapter.health() == "NOT_CHECKED"
    adapter.check = lambda: None
    adapter.transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"data": []}))
    assert adapter.search().items == ()


def test_cancelled_before_semaphore_releases_slot_without_request():
    cancelled = []
    stop = OperationCancelled("cancel before slot")

    def check():
        if cancelled:
            raise stop

    adapter = Arbeitnow(transport=httpx.MockTransport(lambda _request: pytest.fail("must not request")), check=check)
    cancelled.append(True)
    with pytest.raises(OperationCancelled):
        adapter.search()
    assert adapter._request_slots.acquire(blocking=False)
    adapter._request_slots.release()


def test_pacing_expiry_prevents_get_and_success_admits_exactly_once(monkeypatch):
    now = [0.0]
    requests = []
    admission_calls = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(arbeitnow_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr("services.discovery.sources.http_client.SourceTransport",
                        lambda _check: httpx.MockTransport(respond))
    monkeypatch.setattr(arbeitnow_module, "SourceTransport",
                        lambda _check: httpx.MockTransport(respond))

    expired = Arbeitnow(request_timeout=2)
    def expire_during_admission():
        admission_calls.append("expired")
        now[0] = 2.0
    expired._wait_for_rate_limit = expire_during_admission
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        expired.search()
    assert requests == []
    assert admission_calls == ["expired"]

    now[0] = 0.0
    admission_calls.clear()
    successful = Arbeitnow(request_timeout=2)
    successful._wait_for_rate_limit = lambda: admission_calls.append("admitted")
    assert successful.search().items == ()
    assert admission_calls == ["admitted"]
    assert len(requests) == 1


def test_client_setup_expiry_prevents_dispatch_and_releases_slot(monkeypatch):
    now = [0.0]
    requests = []
    real_client = httpx.Client

    def setup_expiring_client(*args, **kwargs):
        client = real_client(*args, **kwargs)
        now[0] = 2.0
        return client

    monkeypatch.setattr(arbeitnow_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr("services.discovery.sources.http_client.httpx.Client", setup_expiring_client)
    adapter = Arbeitnow(request_timeout=2, transport=httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(200, json={"data": []})))
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        adapter.search()
    assert requests == []
    assert adapter._request_slots.acquire(blocking=False)
    adapter._request_slots.release()
