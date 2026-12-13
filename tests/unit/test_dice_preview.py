"""Unit tests for the read-only ephemeral Dice MCP preview client."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest

from services.discovery.dice_preview import (
    DICE_MCP_ENDPOINT,
    MAX_RESPONSE_BYTES,
    MAX_RESULTS,
    MCP_PROTOCOL_VERSION,
    DicePreviewError,
    search_dice_jobs,
)


def _sse_frame(payload: dict[str, Any], *, event: str = "message") -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")


def _sample_jobs(count: int = 3) -> list[dict[str, str]]:
    return [
        {
            "title": f"Python Engineer {idx}",
            "companyName": f"Synthetic Corp {idx}",
            "detailsPageUrl": f"https://www.dice.com/job-detail/synthetic-{idx}",
        }
        for idx in range(1, count + 1)
    ]


def test_search_dice_jobs_sse_happy_path_and_request_shape() -> None:
    recorded: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == DICE_MCP_ENDPOINT
        assert request.method == "POST"
        body = json.loads(request.content.decode("utf-8"))
        headers = {k.lower(): v for k, v in request.headers.items()}
        recorded.append((body["method"], headers, body))

        if body["method"] == "initialize":
            assert body["params"]["capabilities"] == {}
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "text/event-stream",
                    "Mcp-Session-Id": "sess-123",
                    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                },
                content=_sse_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "protocolVersion": MCP_PROTOCOL_VERSION,
                            "capabilities": {},
                            "serverInfo": {"name": "dice-mcp", "version": "1.0"},
                        },
                    }
                ),
            )
        if body["method"] == "notifications/initialized":
            assert headers.get("mcp-session-id") == "sess-123"
            assert headers.get("mcp-protocol-version") == MCP_PROTOCOL_VERSION
            return httpx.Response(202)
        if body["method"] == "tools/call":
            assert headers.get("mcp-session-id") == "sess-123"
            assert headers.get("mcp-protocol-version") == MCP_PROTOCOL_VERSION
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=_sse_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "structuredContent": {
                                "data": [
                                    {
                                        "title": "  Senior   Python\tDev ",
                                        "companyName": "Acme\x07 Labs",
                                        "detailsPageUrl": "https://dice.com/job-detail/synthetic-1?ref=1#frag",
                                    },
                                    {
                                        "title": "Backend Engineer",
                                        "companyName": "Beta Inc",
                                        "detailsPageUrl": "https://www.dice.com:443/job-detail/synthetic-2/",
                                    },
                                    {
                                        "title": "Platform Engineer",
                                        "companyName": "Gamma LLC",
                                        "detailsPageUrl": "https://www.dice.com/job-detail/synthetic-3",
                                    },
                                ]
                            }
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected method: {body['method']}")

    jobs = search_dice_jobs(
        "  python   developer ",
        "  Remote  ",
        transport=httpx.MockTransport(handler),
    )

    assert [m for m, _, _ in recorded] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert all(h.get("accept-encoding") == "identity" for _, h, _ in recorded)
    call_body = recorded[2][2]
    assert call_body["params"] == {
        "name": "search_jobs",
        "arguments": {
            "keyword": "python developer",
            "jobs_per_page": MAX_RESULTS,
            "location": "Remote",
        },
    }
    assert jobs == [
        {
            "title": "Senior Python Dev",
            "company": "Acme Labs",
            "url": "https://www.dice.com/job-detail/synthetic-1",
        },
        {
            "title": "Backend Engineer",
            "company": "Beta Inc",
            "url": "https://www.dice.com/job-detail/synthetic-2/",
        },
        {
            "title": "Platform Engineer",
            "company": "Gamma LLC",
            "url": "https://www.dice.com/job-detail/synthetic-3",
        },
    ]
    assert all(set(item.keys()) == {"title", "company", "url"} for item in jobs)


def test_search_dice_jobs_json_response_and_omitted_location() -> None:
    captured_args: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        captured_args.update(body["params"]["arguments"])
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"structuredContent": {"data": _sample_jobs(15)}},
            },
        )

    jobs = search_dice_jobs("rust", "   ", transport=httpx.MockTransport(handler))
    assert captured_args == {"keyword": "rust", "jobs_per_page": 10}
    assert len(jobs) == MAX_RESULTS


def test_sse_fragmented_chunks_ignores_server_requests_and_returns_before_stream_close() -> None:
    class UnclosedAfterMatchStream(httpx.SyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        def __iter__(self):
            for chunk in self._chunks:
                yield chunk
            raise AssertionError("Stream should not be read after matching JSON-RPC id")

    # Includes comment, server-initiated request (ignored), CRLF split across chunks,
    # and multi-line data frame.
    notification = b": keepalive\r\nevent: message\r\ndata: {\"jsonrpc\":\"2.0\",\"id\":99,\"method\":\"sampling/createMessage\"}\r\n\r\n"
    match_json = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"structuredContent": {"data": _sample_jobs(1)}},
        }
    )
    mid = len(match_json) // 2
    chunks = [
        notification[:25],
        notification[25:] + b"data: " + match_json[:mid].encode("utf-8") + b"\r",
        b"\ndata: " + match_json[mid:].encode("utf-8") + b"\r\n\r\n",
    ]
    # Wait: SSE joins multiple data lines with "\n"; split at a whitespace boundary or test single data line split across chunks:
    single_line_chunks = [
        notification[:25],
        notification[25:] + b"data: " + match_json[:mid].encode("utf-8"),
        match_json[mid:].encode("utf-8") + b"\r",
        b"\n\r\n",
    ]
    assert len(chunks) == 3

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=UnclosedAfterMatchStream(single_line_chunks),
        )

    jobs = search_dice_jobs("go", transport=httpx.MockTransport(handler))
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Python Engineer 1"


def test_sse_early_close_raises_stream_closed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b'data: {"jsonrpc":"2.0","id":2,"result":{}}\n',  # missing blank line terminator
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DICE_STREAM_CLOSED"


@pytest.mark.parametrize(
    ("keyword", "location", "timeout"),
    [
        ("", None, 5.0),
        ("   ", None, 5.0),
        ("x" * 201, None, 5.0),
        ("bad\nkeyword", None, 5.0),
        (123, None, 5.0),
        ("python", "bad\x00loc", 5.0),
        ("python", "y" * 201, 5.0),
        ("python", None, 0.0),
        ("python", None, -1.0),
        ("python", None, True),
        ("python", None, 99.0),
    ],
)
def test_invalid_inputs_rejected(keyword: Any, location: Any, timeout: Any) -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport should not be called on invalid input")

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs(keyword, location, transport=httpx.MockTransport(unexpected), timeout=timeout)
    assert exc_info.value.code == "DICE_INVALID_INPUT"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.dice.com/job-detail/1",
        "https://example.invalid/job-detail/1",
        "https://jobs.dice.com/job-detail/1",
        "https://user:secret@www.dice.com/job-detail/1",
        "https://www.dice.com:8443/job-detail/1",
        "https://www.dice.com:abc/job-detail/1",
        "https://www.dice.com:/job-detail/1",
        "https://www.dice.com/jobs/1",
        "https://www.dice.com/job-detail/",
        "https://www.dice.com/job-detail/a/b",
        "https://www.dice.com/job-detail/slug//",
        "https://www.dice.com/job-detail/..",
        "https://www.dice.com/job-detail/bad%20slug",
        "/job-detail/1",
        "javascript:alert(1)",
        "",
    ],
)
def test_invalid_result_links_rejected(bad_url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "structuredContent": {
                        "data": [
                            {
                                "title": "Engineer",
                                "companyName": "Synthetic Co",
                                "detailsPageUrl": bad_url,
                            }
                        ]
                    }
                },
            },
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DICE_INVALID_LINK"
    if bad_url:
        assert bad_url not in str(exc_info.value)


def test_response_size_limit_enforced_without_body_leak() -> None:
    oversized = b" " * (MAX_RESPONSE_BYTES + 1)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=oversized,
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DICE_PAYLOAD_LIMIT"


def test_redirect_http_protocol_and_rpc_errors_sanitized() -> None:
    secret_marker = "SECRET_BODY_TOKEN_DO_NOT_LEAK"

    def redirect_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://example.invalid/"}, text=secret_marker)

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(redirect_handler))
    assert exc_info.value.code == "DICE_REDIRECT_BLOCKED"
    assert secret_marker not in str(exc_info.value)

    def bad_status_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text=secret_marker)

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(bad_status_handler))
    assert exc_info.value.code == "DICE_HTTP_ERROR"
    assert secret_marker not in str(exc_info.value)

    def bad_proto_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "MCP-Protocol-Version": "1999-01-01"},
            json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(bad_proto_handler))
    assert exc_info.value.code == "DICE_PROTOCOL_ERROR"

    def bad_session_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Mcp-Session-Id": "bad session id"},
            json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(bad_session_handler))
    assert exc_info.value.code == "DICE_PROTOCOL_ERROR"

    def rpc_error_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": secret_marker}},
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(rpc_error_handler))
    assert exc_info.value.code == "DICE_RPC_ERROR"
    assert secret_marker not in str(exc_info.value)


def test_total_deadline_enforced_across_stream_chunks() -> None:
    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"jsonrpc":"2.0","id":1,'
            time.sleep(0.15)
            yield b'"result":{"protocolVersion":"2025-11-25"}}\n\n'

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=SlowStream(),
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler), timeout=0.05)
    assert exc_info.value.code == "DICE_TIMEOUT"


@pytest.mark.parametrize(
    ("status_code", "body_bytes", "expected_code"),
    [
        (200, b"", "DICE_HTTP_ERROR"),
        (204, b"", "DICE_HTTP_ERROR"),
        (202, b"{}", "DICE_PROTOCOL_ERROR"),
    ],
)
def test_notification_requires_202_with_no_body(
    status_code: int, body_bytes: bytes, expected_code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            )
        return httpx.Response(status_code, content=body_bytes)

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler))
    assert exc_info.value.code == expected_code


def test_non_identity_content_encoding_rejected() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            content=b"\x1f\x8b\x08\x00",
        )

    with pytest.raises(DicePreviewError) as exc_info:
        search_dice_jobs("python", transport=httpx.MockTransport(handler))
    assert exc_info.value.code == "DICE_PROTOCOL_ERROR"
