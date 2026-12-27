"""MJ-REQ-004: bounded lifecycle checks for GmailReadonlyMailbox under fake I/O.

Covers initiation through timeout/deadline expiry, oversized stream termination,
error classification without exception/secret leakage, client teardown, and
subsequent safe scan() recovery on the same adapter instance.
"""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from services.mailbox import gmail_verification as gmail
from services.mailbox.gmail_verification import (
    GMAIL_READONLY_SCOPE,
    GmailMailboxError,
    GmailReadonlyMailbox,
    MAX_REQUEST_SECONDS,
    MAX_RESPONSE_BYTES,
    MAX_SCAN_SECONDS,
)


def _encoded_body(text: str) -> dict:
    data = base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")
    return {"mimeType": "text/plain", "body": {"data": data}}


def _token_response() -> httpx.Response:
    return httpx.Response(200, json={
        "access_token": "tok-value-for-test",
        "scope": GMAIL_READONLY_SCOPE,
        "token_type": "Bearer",
    })


def _list_response(message_id: str = "msg-1") -> httpx.Response:
    return httpx.Response(200, json={"messages": [{"id": message_id}]})


def _metadata_response(message_id: str = "msg-1") -> httpx.Response:
    return httpx.Response(200, json={
        "id": message_id,
        "internalDate": "1796128200000",
        "payload": {
            "headers": [
                {"name": "From", "value": "jobs@greenhouse.io"},
                {"name": "Subject", "value": "Verification code for application"},
                {"name": "Date", "value": "Tue, 01 Dec 2026 12:30:00 +0000"},
            ]
        },
    })


def _full_response(message_id: str = "msg-1", code: str = "738214") -> httpx.Response:
    return httpx.Response(200, json={
        "id": message_id,
        "payload": _encoded_body(f"Your verification code is {code}."),
    })


def _healthy_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "oauth2.googleapis.com":
        return _token_response()
    if request.url.path.endswith("/messages"):
        return _list_response()
    if request.url.params.get("format") == "metadata":
        return _metadata_response()
    return _full_response()


class _TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], on_chunk=None, on_close=None) -> None:
        self._chunks = chunks
        self._on_chunk = on_chunk
        self._on_close = on_close
        self.closed = False

    def __iter__(self):
        for index, chunk in enumerate(self._chunks):
            if self._on_chunk is not None:
                self._on_chunk(index)
            yield chunk

    def close(self) -> None:
        self.closed = True
        if self._on_close is not None:
            self._on_close()


class _TrackingClient:
    """Thin wrapper around httpx.Client that records open/close and per-call timeouts."""

    def __init__(self, handler, *, record: dict, **kwargs) -> None:
        self._client = httpx.Client(transport=httpx.MockTransport(handler), **kwargs)
        self._record = record
        self._record["opened"] += 1
        self._record["trust_env"].append(kwargs.get("trust_env"))
        self._record["follow_redirects"].append(kwargs.get("follow_redirects"))

    def __enter__(self) -> "_TrackingClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._client.close()
        self._record["closed"] += 1
        return False

    def stream(self, method: str, url: str, **kwargs):
        self._record["timeouts"].append(kwargs.get("timeout"))
        return self._client.stream(method, url, **kwargs)


def _new_record() -> dict:
    return {
        "opened": 0,
        "closed": 0,
        "trust_env": [],
        "follow_redirects": [],
        "timeouts": [],
    }


def test_request_timeout_exception_closes_client_and_allows_subsequent_safe_scan():
    record = _new_record()
    attempts = {"count": 0}
    events: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            events.append(f"token:{attempts['count']}")
            return _token_response()
        if request.url.path.endswith("/messages") and attempts["count"] == 0:
            events.append("list:timeout")
            raise httpx.ReadTimeout("upstream detail with sensitive-fragment", request=request)
        events.append(f"healthy:{request.url.path}")
        return _healthy_handler(request)

    def factory(**kwargs):
        return _TrackingClient(handler, record=record, **kwargs)

    mailbox = GmailReadonlyMailbox(
        client_id="client-id-placeholder",
        client_secret="client-secret-placeholder",
        refresh_token="refresh-placeholder",
        client_factory=factory,
    )

    with pytest.raises(GmailMailboxError) as exc_info:
        mailbox.scan()

    assert exc_info.value.code == "GMAIL_REQUEST_TIMEOUT"
    assert "sensitive-fragment" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert record["opened"] == 1
    assert record["closed"] == 1
    assert record["trust_env"] == [False]
    assert record["follow_redirects"] == [False]
    assert all(
        isinstance(timeout, httpx.Timeout)
        and timeout.read is not None
        and 0 < timeout.read <= MAX_REQUEST_SECONDS
        for timeout in record["timeouts"]
    )

    attempts["count"] = 1
    result = mailbox.scan()

    assert record["opened"] == 2
    assert record["closed"] == 2
    assert result["headers_scanned"] == 1
    assert [c["code"] for c in result["candidates"]] == ["738214"]
    assert "tok-value-for-test" not in repr(result)
    assert "refresh-placeholder" not in repr(result)


def test_mid_stream_deadline_expiry_classifies_timeout_closes_stream_and_recovers(monkeypatch):
    record = _new_record()
    clock = {"now": 100.0}
    stream_events = {"chunks_yielded": 0, "stream_closed": False}
    phase = {"fail": True}

    monkeypatch.setattr(gmail.time, "monotonic", lambda: clock["now"])

    def on_chunk(index: int) -> None:
        stream_events["chunks_yielded"] += 1
        if index == 0:
            # Advance past the scan deadline before the second chunk is processed.
            clock["now"] = 100.0 + MAX_SCAN_SECONDS + 1.0

    def on_close() -> None:
        stream_events["stream_closed"] = True

    def handler(request: httpx.Request) -> httpx.Response:
        if phase["fail"] and request.url.path.endswith("/messages"):
            body = json.dumps({"messages": [{"id": "msg-1"}]}).encode("utf-8")
            mid = len(body) // 2
            stream = _TrackingStream([body[:mid], body[mid:]], on_chunk=on_chunk, on_close=on_close)
            return httpx.Response(200, stream=stream, headers={"content-type": "application/json"})
        return _healthy_handler(request)

    mailbox = GmailReadonlyMailbox(
        client_id="client-id-placeholder",
        client_secret="client-secret-placeholder",
        refresh_token="refresh-placeholder",
        client_factory=lambda **kwargs: _TrackingClient(handler, record=record, **kwargs),
    )

    with pytest.raises(GmailMailboxError) as exc_info:
        mailbox.scan()

    assert exc_info.value.code == "GMAIL_REQUEST_TIMEOUT"
    assert stream_events["chunks_yielded"] == 1
    assert stream_events["stream_closed"] is True
    assert record["opened"] == 1
    assert record["closed"] == 1

    # Subsequent scan starts with a fresh deadline and succeeds cleanly.
    phase["fail"] = False
    result = mailbox.scan()
    assert record["opened"] == 2
    assert record["closed"] == 2
    assert result["headers_scanned"] == 1
    assert [c["code"] for c in result["candidates"]] == ["738214"]


def test_exhausted_deadline_skips_follow_up_request_and_allows_next_scan(monkeypatch):
    record = _new_record()
    clock = {"now": 500.0}
    requests: list[str] = []
    phase = {"exhaust": True}

    monkeypatch.setattr(gmail.time, "monotonic", lambda: clock["now"])

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.host == "oauth2.googleapis.com":
            if phase["exhaust"]:
                clock["now"] += MAX_SCAN_SECONDS + 0.5
            return _token_response()
        return _healthy_handler(request)

    mailbox = GmailReadonlyMailbox(
        client_id="client-id-placeholder",
        client_secret="client-secret-placeholder",
        refresh_token="refresh-placeholder",
        client_factory=lambda **kwargs: _TrackingClient(handler, record=record, **kwargs),
    )

    with pytest.raises(GmailMailboxError) as exc_info:
        mailbox.scan()

    assert exc_info.value.code == "GMAIL_REQUEST_TIMEOUT"
    # Listing endpoint must never be called after deadline is exhausted.
    assert requests == ["/token"]
    assert record["closed"] == 1

    phase["exhaust"] = False
    result = mailbox.scan()
    assert record["closed"] == 2
    assert result["headers_scanned"] == 1
    assert [c["code"] for c in result["candidates"]] == ["738214"]


def test_oversized_response_stream_stops_early_and_allows_subsequent_scan():
    record = _new_record()
    stream_events = {"chunks_yielded": 0, "stream_closed": False}
    phase = {"oversized": True}

    def on_chunk(_index: int) -> None:
        stream_events["chunks_yielded"] += 1

    def on_close() -> None:
        stream_events["stream_closed"] = True

    def handler(request: httpx.Request) -> httpx.Response:
        if phase["oversized"] and request.url.path.endswith("/messages"):
            chunk = b"x" * (MAX_RESPONSE_BYTES + 1)
            stream = _TrackingStream([chunk, b"never-read"], on_chunk=on_chunk, on_close=on_close)
            return httpx.Response(200, stream=stream, headers={"content-type": "application/json"})
        return _healthy_handler(request)

    mailbox = GmailReadonlyMailbox(
        client_id="client-id-placeholder",
        client_secret="client-secret-placeholder",
        refresh_token="refresh-placeholder",
        client_factory=lambda **kwargs: _TrackingClient(handler, record=record, **kwargs),
    )

    with pytest.raises(GmailMailboxError) as exc_info:
        mailbox.scan()

    assert exc_info.value.code == "GMAIL_RESPONSE_TOO_LARGE"
    assert stream_events["chunks_yielded"] == 1
    assert stream_events["stream_closed"] is True
    assert record["closed"] == 1

    phase["oversized"] = False
    result = mailbox.scan()
    assert record["closed"] == 2
    assert result["headers_scanned"] == 1
    assert [c["code"] for c in result["candidates"]] == ["738214"]


@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [
        (401, "GMAIL_CREDENTIAL_REJECTED"),
        (403, "GMAIL_CREDENTIAL_REJECTED"),
        (503, "GMAIL_PROVIDER_UNAVAILABLE"),
    ],
)
def test_http_error_classification_redacts_body_and_allows_subsequent_scan(status_code, expected_code):
    record = _new_record()
    phase = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if phase["fail"] and request.url.path.endswith("/messages"):
            return httpx.Response(status_code, text="internal-provider-detail")
        return _healthy_handler(request)

    mailbox = GmailReadonlyMailbox(
        client_id="client-id-placeholder",
        client_secret="client-secret-placeholder",
        refresh_token="refresh-placeholder",
        client_factory=lambda **kwargs: _TrackingClient(handler, record=record, **kwargs),
    )

    with pytest.raises(GmailMailboxError) as exc_info:
        mailbox.scan()

    assert exc_info.value.code == expected_code
    assert "internal-provider-detail" not in str(exc_info.value)
    assert record["closed"] == 1

    phase["fail"] = False
    result = mailbox.scan()
    assert record["closed"] == 2
    assert result["headers_scanned"] == 1
    assert [c["code"] for c in result["candidates"]] == ["738214"]
