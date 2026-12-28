"""The local fixture request deadline also governs terminal transport errors."""

from unittest.mock import patch

import httpx
import pytest

from services.discovery import pipeline
from workers.operations import OperationCancelled


def test_late_transport_error_does_not_replace_fixture_deadline():
    clock = [100.0]
    requests = []

    def handle(request):
        requests.append(request.url)
        clock[0] += pipeline.MOCK_REQUEST_TIMEOUT + 1
        raise httpx.ConnectError("synthetic transport failure", request=request)

    with patch.object(pipeline, "SourceTransport", return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient("http://127.0.0.1:8090")
    try:
        with patch("time.monotonic", side_effect=lambda: clock[0]):
            with pytest.raises(httpx.TimeoutException):
                client.get(client.origin + "/jobs")
        assert len(requests) == 1
        assert clock[0] == 111.0
        assert not hasattr(client._request_state, "check")
    finally:
        client.close()


@pytest.mark.parametrize("cancelled", [False, True])
def test_transport_error_preserves_early_error_and_worker_stop(cancelled):
    clock = [100.0]
    stop = OperationCancelled()
    failure = httpx.ConnectError("synthetic transport failure")

    def check():
        if cancelled and clock[0] > 100.0:
            raise stop

    def handle(request):
        clock[0] += 11 if cancelled else 1
        raise failure

    with patch.object(pipeline, "SourceTransport", return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient("http://127.0.0.1:8090", check=check)
    try:
        with patch("time.monotonic", side_effect=lambda: clock[0]):
            with pytest.raises(OperationCancelled if cancelled else httpx.ConnectError) as raised:
                client.get(client.origin + "/jobs")
        assert raised.value is (stop if cancelled else failure)
        assert not hasattr(client._request_state, "check")
    finally:
        client.close()
