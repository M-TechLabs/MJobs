"""MJ-REQ-004: a shared deadline includes provider rate admission."""
from unittest.mock import patch

import httpx
import pytest

from services.discovery.sources import http_client
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient
from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut


METHODS = ("get_json", "get_bytes", "get_bytes_with_content_type")


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("late", [False, True])
def test_deadline_interrupts_rate_wait_without_dispatch(method, late):
    clock = [100.0]
    requests = []
    transport = httpx.MockTransport(lambda request: requests.append(request))
    client = SourceHttpClient(rate_limit=1, policy=RequestPolicy(late_rate_admission=late))
    client._last_request = clock[0]

    def sleep(seconds):
        clock[0] += seconds

    with patch.object(http_client.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(http_client.time, "sleep", side_effect=sleep), \
            patch.object(http_client, "SourceTransport", return_value=transport):
        with pytest.raises(SourceError) as raised:
            getattr(client, method)("https://example.invalid/jobs", absolute_deadline=100.12)
    assert raised.value.code == "SOURCE_TIME_LIMIT"
    assert clock[0] <= 100.18, "rate admission outlived the explicit operation deadline"
    assert requests == []


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("error_type", [OperationCancelled, OperationTimedOut, OperationControlUnavailable])
def test_worker_stop_wins_over_expired_deadline(method, late, error_type):
    clock = [100.0]
    error = error_type()

    def check():
        if clock[0] >= 100.1:
            raise error

    client = SourceHttpClient(check=check, rate_limit=1,
                              policy=RequestPolicy(late_rate_admission=late))
    client._last_request = clock[0]
    transport = httpx.MockTransport(lambda request: pytest.fail("stopped operation dispatched"))
    with patch.object(http_client.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(http_client.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
            patch.object(http_client, "SourceTransport", return_value=transport):
        with pytest.raises(error_type) as raised:
            getattr(client, method)("https://example.invalid/jobs", absolute_deadline=100.1)
    assert raised.value is error


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("late", [False, True])
def test_real_clock_deadline_stops_before_one_second_rate_reservation(method, late):
    import time

    client = SourceHttpClient(rate_limit=60, policy=RequestPolicy(late_rate_admission=late))
    start = time.monotonic()
    client._last_request = start
    with patch.object(http_client, "SourceTransport", return_value=httpx.MockTransport(
            lambda request: pytest.fail("expired request dispatched"))):
        with pytest.raises(SourceError) as raised:
            getattr(client, method)("https://example.invalid/jobs", absolute_deadline=start + 0.12)
    assert raised.value.code == "SOURCE_TIME_LIMIT"
    assert time.monotonic() - start < 0.75


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("late", [False, True])
def test_next_request_recovers_without_bypassing_reserved_spacing(method, late):
    clock = [100.0]
    dispatched = []
    client = SourceHttpClient(rate_limit=60, policy=RequestPolicy(late_rate_admission=late))
    client._last_request = clock[0]

    def transport_factory(check):
        def handle(request):
            dispatched.append(clock[0])
            return httpx.Response(200, json={"ok": True})
        return httpx.MockTransport(handle)

    def sleep(seconds):
        clock[0] += seconds

    with patch.object(http_client.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(http_client.time, "sleep", side_effect=sleep), \
            patch.object(http_client, "SourceTransport", side_effect=transport_factory):
        with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
            getattr(client, method)("https://example.invalid/jobs", absolute_deadline=100.12)
        result = getattr(client, method)("https://example.invalid/jobs", absolute_deadline=103.0)
    assert result
    assert dispatched == [102.0]
