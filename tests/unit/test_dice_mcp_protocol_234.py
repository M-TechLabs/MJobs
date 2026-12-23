"""Synthetic checks for the connected Dice MCP protocol boundary."""
import json
import logging

import httpx
import pytest

from services.discovery.dice_mcp_protocol import (
    MAX_LINE_BYTES,
    MAX_RESPONSE_BYTES,
    MAX_SSE_EVENTS,
    DicePreviewError,
    read_rpc_response,
)
from services.discovery.dice_preview import search_dice_jobs


@pytest.mark.parametrize("body", [
    b"data: " + b"x" * MAX_LINE_BYTES,
    b"data: {}\n\n" * (MAX_SSE_EVENTS + 1),
])
def test_sse_line_and_event_limits(body):
    with pytest.raises(DicePreviewError) as failure:
        read_rpc_response({"content-type": "text/event-stream"}, iter([body]), expected_id=1)
    assert failure.value.code == "DICE_PAYLOAD_LIMIT"


def test_post_status_is_logged_without_replaying_or_exposing_provider_data(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "45"}, text="fixture-response-secret")

    class TrackingTransport(httpx.MockTransport):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    transport = TrackingTransport(handler)
    with caplog.at_level(logging.DEBUG, logger="mjobs.source_http"):
        with pytest.raises(DicePreviewError) as failure:
            search_dice_jobs("fixture-request-secret", transport=transport)
    assert failure.value.code == "DICE_HTTP_ERROR"
    assert transport.closed
    assert len(requests) == 1
    request = requests[0]
    assert json.loads(request.content)["method"] == "initialize"
    assert request.headers["user-agent"] == "MJobs-Discovery/1.0"
    assert 0 < request.extensions["timeout"]["connect"] <= 5
    assert request.extensions["timeout"]["read"] <= 10
    records = [record.getMessage() for record in caplog.records if record.name == "mjobs.source_http"]
    assert records == ["source_http label=dice_preview outcome=SOURCE_RATE_LIMITED status=429 retry_seconds=45"]
    assert "fixture-response-secret" not in str(failure.value)


def test_shared_byte_budget_enforced_on_unframed_response():
    class OversizedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b" " * MAX_RESPONSE_BYTES
            yield b"x"

    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=OversizedStream(),
    ))
    with pytest.raises(DicePreviewError) as failure:
        search_dice_jobs("fixture", transport=transport)
    assert failure.value.code == "DICE_PAYLOAD_LIMIT"
