"""Hermetic parity controls for Remote Rocketship's shared bounded HTTP path."""
import gzip
from io import StringIO
import json
import socket
import zlib

import httpx
import pytest

from services.discovery.sources import remoterocketship as module
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import source_adapter
from services.discovery.sources.remoterocketship import (
    MAX_RESPONSE_BYTES,
    SANDBOX_URL,
    RemoteRocketshipSandbox,
)
from tools.remoterocketship_preview import run_preview
from workers.operations import OperationCancelled


@pytest.fixture(autouse=True)
def deny_real_sockets(monkeypatch):
    """Keep every test in this synthetic suite hermetic."""
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real network access is forbidden in this synthetic suite")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield
    assert attempts == [], "synthetic suite attempted a real socket connection"


class TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = tuple(chunks)
        self.started = False
        self.closed = False

    def __iter__(self):
        self.started = True
        yield from self.chunks

    def close(self):
        self.closed = True


def documented_sandbox_response(count=1):
    return {
        "jobOpenings": [{
            "id": 123456 + index,
            "roleTitle": "Senior Software Engineer",
            "url": "https://company.example/jobs/123",
            "company": {"id": 9988 + index, "name": "Acme"},
        } for index in range(count)],
        "totalCount": 120,
        "paginationCount": 60,
        "pagination": {
            "page": 1, "itemsPerPage": 60, "totalPages": 2,
            "hasNextPage": True, "hasPreviousPage": False,
            "nextPage": SANDBOX_URL + "?filters[page]=2",
        },
        "links": {"next": "https://elsewhere.invalid/next-page"},
    }


def json_transport(payload):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=payload, request=request)

    return httpx.MockTransport(handler), requests


def test_shared_request_keeps_fixed_route_body_headers_and_pagination_cap():
    transport, requests = json_transport(documented_sandbox_response(60))
    adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True},
        transport=transport,
    )
    batch = adapter.search()

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == SANDBOX_URL
    assert request.url.query == b""
    assert json.loads(request.content) == {"filters": {}}
    assert request.headers["user-agent"] == "MJobs-Discovery/1.0"
    assert request.headers["accept"] == "application/json"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept-encoding"] == "identity"
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers

    # Pagination metadata is reported by the provider but never followed: only
    # the first bounded page is read, and the batch never claims completeness.
    assert len(batch.items) == 50
    assert batch.items[0].raw["id"] == 123456
    assert batch.items[-1].raw["id"] == 123456 + 49
    assert batch.items[0].company.identity_parts == ("remote_rocketship_sandbox", "9988")
    assert batch.endpoint == SANDBOX_URL
    assert batch.complete_inventory is False
    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"


def test_adapter_reuses_shared_client_policy_and_shared_transport(monkeypatch):
    captured = {}
    real_client = module.SourceHttpClient

    class SpyClient(real_client):
        def __init__(self, **kwargs):
            captured.update(kwargs)
            super().__init__(**kwargs)

    seen_transport = {}
    transport, _requests = json_transport(documented_sandbox_response())

    def fake_source_transport(check):
        seen_transport["check"] = check
        return transport

    monkeypatch.setattr(module, "SourceHttpClient", SpyClient)
    monkeypatch.setattr(module, "SourceTransport", fake_source_transport)

    adapter = RemoteRocketshipSandbox(sandbox_preview=True, request_timeout=7,
                                      rate_limit=30)
    assert len(adapter.search().items) == 1

    assert callable(seen_transport["check"])
    assert captured["request_timeout"] == 7
    assert captured["rate_limit"] == 30
    assert captured["user_agent"] == "MJobs-Discovery/1.0"
    assert captured["accept"] == "application/json"
    assert captured["identity_encoding_only"] is False
    assert captured["max_body_bytes"] == MAX_RESPONSE_BYTES
    assert captured["admit_rate_limit"] is False
    assert captured["log_label"] == "remoterocketship"


def test_adapter_transport_refuses_any_other_method_or_route():
    transport, requests = json_transport(documented_sandbox_response())
    shim = module._SandboxPostTransport(transport)
    with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
        shim.handle_request(httpx.Request("POST", SANDBOX_URL))
    with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
        shim.handle_request(httpx.Request("GET", "https://elsewhere.invalid/"))
    assert requests == []
    shim.close()


@pytest.mark.parametrize("source, code", [
    ({"provider": "remoterocketship"}, "SOURCE_PREVIEW_NOT_ENABLED"),
    ({"provider": "remoterocketship", "sandbox_preview": True, "api_key": "secret"},
     "SOURCE_CREDENTIALS_UNSUPPORTED"),
    ({"provider": "remoterocketship", "sandbox_preview": True, "api_key": "  "},
     "SOURCE_CREDENTIALS_UNSUPPORTED"),
])
def test_preview_and_credential_refusals_are_unchanged(source, code):
    with pytest.raises(SourceError, match="^" + code + "$"):
        source_adapter(source)


def test_operator_preview_refuses_environment_credentials_without_request():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=documented_sandbox_response())

    with pytest.raises(SourceError, match="^SOURCE_CREDENTIALS_UNSUPPORTED$"):
        run_preview(transport=httpx.MockTransport(handler),
                    environ={"RR_API_KEY": "secret"}, stdout=StringIO())
    assert requests == []


@pytest.mark.parametrize("status, headers, code", [
    (302, {"location": "https://elsewhere.invalid/"}, "SOURCE_REDIRECT_BLOCKED"),
    (429, {"retry-after": "17"}, "SOURCE_UNAVAILABLE"),
    (500, {}, "SOURCE_UNAVAILABLE"),
    (503, {"retry-after": "45"}, "SOURCE_UNAVAILABLE"),
    (404, {}, "SOURCE_UNAVAILABLE"),
])
def test_http_status_and_redirect_keep_original_adapter_codes(status, headers, code):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, headers=headers, content=b"private diagnostic",
                              request=request)

    adapter = RemoteRocketshipSandbox(sandbox_preview=True,
                                      transport=httpx.MockTransport(handler))
    with pytest.raises(SourceError) as failure:
        adapter.search()

    assert failure.value.code == code
    assert failure.value.retry_seconds == 60
    assert adapter.health() == code
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert str(requests[0].url) == SANDBOX_URL


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("private timeout detail"),
    httpx.ConnectError("private connect detail"),
])
def test_network_and_timeout_failures_keep_sanitized_network_code(error):
    def handler(_request):
        raise error

    adapter = RemoteRocketshipSandbox(sandbox_preview=True,
                                      transport=httpx.MockTransport(handler))
    with pytest.raises(SourceError) as failure:
        adapter.search()

    assert failure.value.code == "SOURCE_NETWORK_ERROR"
    assert failure.value.retry_seconds == 60
    assert "private" not in str(failure.value)
    assert adapter.health() == "SOURCE_NETWORK_ERROR"


def test_invalid_media_type_is_refused_before_json_parsing():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"},
                              content=b"<html>not JSON</html>", request=request)

    adapter = RemoteRocketshipSandbox(sandbox_preview=True,
                                      transport=httpx.MockTransport(handler))
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        adapter.search()
    assert adapter.health() == "SOURCE_PAYLOAD_INVALID"
    assert len(requests) == 1


@pytest.mark.parametrize("encoding, encode", [
    ("gzip", gzip.compress),
    ("deflate", zlib.compress),
])
def test_decodable_compressed_responses_keep_established_decoding(encoding, encode):
    # The old direct client requested identity yet accepted compressed
    # responses HTTPX could decode. The shared client keeps that behavior via
    # identity_encoding_only=False while this adapter transport retains the
    # exact Accept-Encoding identity request header.
    payload = documented_sandbox_response()
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json",
                     "content-encoding": encoding},
            content=encode(json.dumps(payload).encode()),
            request=request,
        )

    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(handler),
    )
    batch = adapter.search()

    assert len(batch.items) == 1
    assert batch.items[0].raw["id"] == 123456
    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert str(requests[0].url) == SANDBOX_URL
    assert json.loads(requests[0].content) == {"filters": {}}
    assert requests[0].headers["accept-encoding"] == "identity"


def test_corrupt_compressed_response_keeps_sanitized_network_failure():
    stream = TrackingStream([b"not a gzip stream"])

    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json",
                     "content-encoding": "gzip"},
            stream=stream,
            request=request,
        )),
    )
    with pytest.raises(SourceError) as failure:
        adapter.search()

    assert failure.value.code == "SOURCE_NETWORK_ERROR"
    assert failure.value.retry_seconds == 60
    assert adapter.health() == "SOURCE_NETWORK_ERROR"
    assert stream.closed


def test_compressed_response_oversize_is_bounded_by_decoded_bytes():
    decoded_body = (b'{"jobOpenings":[]}'
                    + b" " * (MAX_RESPONSE_BYTES - len(b'{"jobOpenings":[]}') + 1))
    assert len(decoded_body) == MAX_RESPONSE_BYTES + 1
    compressed = gzip.compress(decoded_body)
    assert len(compressed) < MAX_RESPONSE_BYTES
    stream = TrackingStream([compressed])

    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json",
                     "content-encoding": "gzip"},
            stream=stream,
            request=request,
        )),
    )
    with pytest.raises(SourceError) as failure:
        adapter.search()

    assert failure.value.code == "SOURCE_RESPONSE_TOO_LARGE"
    assert failure.value.retry_seconds == 60
    assert adapter.health() == "SOURCE_RESPONSE_TOO_LARGE"
    assert stream.started
    assert stream.closed


def test_compressed_response_whole_command_deadline_applies_to_decoded_stream(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    compressed = gzip.compress(b'{"jobOpenings":[]}')

    class CompressedDrip(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            clock[0] = 3.0
            yield compressed

        def close(self):
            self.closed = True

    stream = CompressedDrip()
    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        request_timeout=2,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200,
            headers={"content-type": "application/json",
                     "content-encoding": "gzip"},
            stream=stream,
            request=request,
        )),
    )
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        adapter.search()
    assert adapter.health() == "SOURCE_TIME_LIMIT"
    assert stream.closed


def test_identity_content_encoding_remains_accepted():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json",
                     "content-encoding": "identity"},
            content=b'{"jobOpenings":[]}',
            request=request,
        )

    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(handler),
    )
    assert adapter.search().items == ()
    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"
    assert len(requests) == 1
    assert requests[0].headers["accept-encoding"] == "identity"


def test_response_byte_bound_is_exact_and_oversize_keeps_original_code():
    padding = MAX_RESPONSE_BYTES - len(b'{"jobOpenings":[]}')
    exact_body = b'{"jobOpenings":[]}' + b" " * padding
    assert len(exact_body) == MAX_RESPONSE_BYTES
    exact_requests = []

    def exact_handler(request):
        exact_requests.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"},
                              content=exact_body, request=request)

    exact_adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(exact_handler),
    )
    assert exact_adapter.search().items == ()
    assert len(exact_requests) == 1

    stream = TrackingStream([b"x" * MAX_RESPONSE_BYTES, b"y"])
    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"content-type": "application/json"}, stream=stream,
            request=request)),
    )
    with pytest.raises(SourceError) as failure:
        adapter.search()
    assert failure.value.code == "SOURCE_RESPONSE_TOO_LARGE"
    assert failure.value.retry_seconds == 60
    assert adapter.health() == "SOURCE_RESPONSE_TOO_LARGE"
    assert stream.closed


@pytest.mark.parametrize("body", [
    b"not json",
    b'{"jobOpenings":[],"totalCount":NaN}',
    b'{"jobOpenings":[],"totalCount":Infinity}',
    b'{"jobOpenings":[],"totalCount":-Infinity}',
    b'{"jobOpenings":[]',
    b"\xff\xfe",
])
def test_strict_json_failures_keep_original_sanitized_contract(body):
    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"content-type": "application/json"}, content=body,
            request=request)),
    )
    with pytest.raises(SourceError) as failure:
        adapter.search()
    assert failure.value.code == "SOURCE_NETWORK_ERROR"
    assert failure.value.retry_seconds == 60
    assert adapter.health() == "SOURCE_NETWORK_ERROR"


@pytest.mark.parametrize("payload", [
    {"jobs": []},
    {"jobOpenings": "not-a-list"},
    {"jobOpenings": [None]},
    {"jobOpenings": [{"id": True, "roleTitle": "Engineer",
                      "company": {"name": "Acme"}}]},
    {"jobOpenings": [{"id": " ", "roleTitle": "Engineer",
                      "company": {"name": "Acme"}}]},
    {"jobOpenings": [{"id": 1, "roleTitle": " ", "company": {"name": "Acme"}}]},
    {"jobOpenings": [{"id": 1, "roleTitle": "Engineer",
                      "company": {"name": " "}}]},
    {"jobOpenings": [{"id": 1, "roleTitle": "Engineer", "company": {}}]},
])
def test_documented_response_shape_refusal_is_unchanged(payload):
    transport, requests = json_transport(payload)
    adapter = RemoteRocketshipSandbox(sandbox_preview=True, transport=transport)
    with pytest.raises(SourceError, match="^SOURCE_INVALID_RESPONSE$"):
        adapter.search()
    assert adapter.health() == "SOURCE_INVALID_RESPONSE"
    assert len(requests) == 1


def test_whole_command_deadline_sets_status_and_closes_shared_stream(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    class Drip(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            clock[0] = 3.0
            yield b'{"jobOpenings":[]}'

        def close(self):
            self.closed = True

    stream = Drip()
    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True, request_timeout=2,
        transport=httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"content-type": "application/json"}, stream=stream,
            request=request)),
    )
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        adapter.search()
    assert adapter.health() == "SOURCE_TIME_LIMIT"
    assert stream.closed


def test_cancellation_propagates_natively_and_adapter_can_be_reused():
    stop = OperationCancelled("synthetic cancellation")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=documented_sandbox_response(), request=request)

    def check():
        if requests:
            raise stop

    adapter = RemoteRocketshipSandbox(
        sandbox_preview=True, check=check,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(OperationCancelled) as failure:
        adapter.search()
    assert failure.value is stop
    assert adapter.health() == "NOT_CHECKED"

    adapter.check = lambda: None
    adapter.transport, _ = json_transport(documented_sandbox_response())
    assert len(adapter.search().items) == 1


def test_injected_transport_is_closed_on_success_and_failure():
    class CloseTrackingTransport(httpx.BaseTransport):
        def __init__(self, response):
            self.response = response
            self.closed = False

        def handle_request(self, request):
            return self.response(request)

        def close(self):
            self.closed = True

    success_transport = CloseTrackingTransport(
        lambda request: httpx.Response(200, json=documented_sandbox_response(),
                                       request=request))
    adapter = RemoteRocketshipSandbox(sandbox_preview=True,
                                      transport=success_transport)
    assert len(adapter.search().items) == 1
    assert success_transport.closed

    failure_transport = CloseTrackingTransport(
        lambda request: httpx.Response(429, request=request))
    failing = RemoteRocketshipSandbox(sandbox_preview=True,
                                      transport=failure_transport)
    with pytest.raises(SourceError, match="^SOURCE_UNAVAILABLE$"):
        failing.search()
    assert failure_transport.closed


@pytest.mark.parametrize("kwargs, code", [
    ({"request_timeout": 1}, "SOURCE_INVALID_REQUEST_TIMEOUT"),
    ({"request_timeout": 61}, "SOURCE_INVALID_REQUEST_TIMEOUT"),
    ({"request_timeout": True}, "SOURCE_INVALID_REQUEST_TIMEOUT"),
    ({"rate_limit": 0}, "SOURCE_INVALID_RATE_LIMIT"),
    ({"rate_limit": 601}, "SOURCE_INVALID_RATE_LIMIT"),
    ({"rate_limit": True}, "SOURCE_INVALID_RATE_LIMIT"),
    ({"concurrency": 0}, "SOURCE_INVALID_CONCURRENCY"),
    ({"concurrency": 9}, "SOURCE_INVALID_CONCURRENCY"),
    ({"concurrency": True}, "SOURCE_INVALID_CONCURRENCY"),
])
def test_constructor_bounds_remain_explicit(kwargs, code):
    with pytest.raises(ValueError, match="^" + code + "$"):
        RemoteRocketshipSandbox(sandbox_preview=True, **kwargs)
