"""Prove bounded shared HTTP connection reuse using loopback only."""
import ipaddress
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from services.discovery import dice_preview
from services.discovery.sources import http_client as http_client_module
from services.discovery.sources.http_client import RateGate, SourceHttpClient
from services.discovery.sources.errors import SourceError
from services.discovery.sources.collect import _close_source_adapter
from services.discovery.sources import yubhub as yubhub_module
from workers.operations import OperationCancelled


@pytest.fixture
def loopback_socket_guard(monkeypatch):
    """Deny DNS and non-loopback connects before any fixture setup."""
    def require_loopback(address):
        host = address[0] if isinstance(address, tuple) else address
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise AssertionError("source HTTP pooling fixture may connect only to loopback")

    def deny_dns(*_args, **_kwargs):
        raise AssertionError("source HTTP pooling fixture must not perform DNS")

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection

    def loopback_connect(sock, address):
        require_loopback(address)
        return original_connect(sock, address)

    def loopback_connect_ex(sock, address):
        require_loopback(address)
        return original_connect_ex(sock, address)

    def loopback_create_connection(address, *args, **kwargs):
        require_loopback(address)
        return original_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", deny_dns)
    monkeypatch.setattr(socket.socket, "connect", loopback_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", loopback_connect_ex)
    monkeypatch.setattr(socket, "create_connection", loopback_create_connection)


@pytest.fixture
def loopback_http_server(loopback_socket_guard):
    records = []
    records_lock = threading.Lock()
    state = {
        "accepted_connections": 0,
        "closed_connections": 0,
        "connection_closed": threading.Event(),
        "requests": {path: threading.Event() for path in ("/hold", "/cancel")},
        "release": {path: threading.Event() for path in ("/hold", "/cancel")},
        "dice_requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            finally:
                with records_lock:
                    state["closed_connections"] += 1
                    if state["closed_connections"] >= state["accepted_connections"]:
                        state["connection_closed"].set()

        def do_GET(self):
            with records_lock:
                request_number = len(records) + 1
                records.append((self.client_address[1], self.path,
                                self.headers.get("cookie"),
                                self.headers.get("authorization"),
                                503 if self.path == "/server-error" else 200))
            if self.path in state["requests"]:
                state["requests"][self.path].set()
            status = 503 if self.path == "/server-error" else 200
            body = b'{"ok":true}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if request_number == 1:
                self.send_header("Set-Cookie", "session=synthetic; Path=/")
            self.end_headers()
            if self.path in state["release"]:
                self.wfile.write(body[:6])
                self.wfile.flush()
                state["release"][self.path].wait(timeout=4)
                try:
                    self.wfile.write(body[6:])
                    self.wfile.flush()
                except OSError:
                    self.close_connection = True
            else:
                self.wfile.write(body)

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = message["method"]
            with records_lock:
                state["dice_requests"].append((
                    self.client_address[1], method, self.headers.get("Mcp-Session-Id"),
                    self.headers.get("Cookie"), time.monotonic(),
                ))
            if method == "initialize":
                result = {"protocolVersion": dice_preview.MCP_PROTOCOL_VERSION}
            else:
                result = {"structuredContent": {"data": [{
                    "title": "Engineer", "companyName": "Fixture Co",
                    "detailsPageUrl": "https://www.dice.com/job-detail/fixture",
                }]}}
            body = (json.dumps({"id": message["id"], "result": result}).encode()
                    if "id" in message else b"")
            self.send_response(200 if body else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "fixture-session")
                self.send_header("Set-Cookie", "session=discard; Path=/")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *_args):
            return

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self, *args, **kwargs):
            self.accepted_connections = 0
            self.accept_lock = threading.Lock()
            super().__init__(*args, **kwargs)

        def get_request(self):
            request, address = super().get_request()
            with self.accept_lock, records_lock:
                self.accepted_connections += 1
                state["accepted_connections"] = self.accepted_connections
                # A prior connection can close before this one is accepted;
                # re-arm the event so it only reports the current connections.
                if state["closed_connections"] < state["accepted_connections"]:
                    state["connection_closed"].clear()
            return request, address

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, records, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive(), "loopback HTTP fixture thread did not stop"


class _ScopedRateClock:
    """Virtual monotonic clock; bound only to the HTTP client module in one test."""

    def __init__(self, start):
        self._now = start

    def monotonic(self):
        return self._now

    def sleep(self, seconds):
        self._now += seconds


class _AdmissionRecordingGate(RateGate):
    """Production RateGate that records each actual admission time."""

    def __init__(self, clock):
        super().__init__()
        self._clock = clock
        self.admissions = []

    def wait(self, rate_limit, *, check,
             poll_interval=http_client_module.CANCELLATION_POLL_INTERVAL,
             remaining_seconds=None):
        super().wait(rate_limit, check=check, poll_interval=poll_interval,
                     remaining_seconds=remaining_seconds)
        self.admissions.append((self._clock.monotonic(), rate_limit))


class _UnpacedAdmissionRecordingGate(_AdmissionRecordingGate):
    """Negative-control gate that admits every request without spacing."""

    def wait(self, rate_limit, *, check,
             poll_interval=http_client_module.CANCELLATION_POLL_INTERVAL,
             remaining_seconds=None):
        check()
        self.admissions.append((self._clock.monotonic(), rate_limit))


def _assert_paced_rate_gate_admissions(admissions):
    assert len(admissions) >= 2, "pacing requires at least two admitted requests"
    for (previous_time, _previous_rate), (current_time, current_rate) in zip(
            admissions, admissions[1:]):
        interval = 60.0 / current_rate
        assert current_time - previous_time >= interval - 1e-9, (
            f"rate gate admitted {current_rate}/min requests "
            f"{current_time - previous_time:.6f}s apart; expected at least {interval:.6f}s"
        )


def test_dice_preview_reuses_one_connection_per_preview_without_cookies_or_cache(
        monkeypatch, loopback_http_server):
    server, _, state = loopback_http_server
    clock = _ScopedRateClock(time.monotonic())
    gate = _AdmissionRecordingGate(clock)
    monkeypatch.setattr(
        dice_preview, "DICE_MCP_ENDPOINT", f"http://127.0.0.1:{server.server_port}/rpc",
    )
    monkeypatch.setattr(dice_preview, "_DICE_RATE_GATE", gate)
    # Replace only the HTTP client module's time binding: production RateGate
    # pacing runs against a virtual clock while global time and other threads
    # keep real monotonic/sleep behaviour.
    monkeypatch.setattr(
        http_client_module, "time",
        SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )

    for connection_count in (1, 2):
        assert len(dice_preview.search_dice_jobs("fixture")) == 1
        assert state["connection_closed"].wait(timeout=2)
        assert state["closed_connections"] == state["accepted_connections"] == connection_count

    requests = state["dice_requests"]
    assert [method for _, method, _, _, _ in requests] == [
        "initialize", "notifications/initialized", "tools/call",
    ] * 2
    assert len({port for port, *_ in requests}) == 2
    assert [session for _, _, session, _, _ in requests] == [
        None, "fixture-session", "fixture-session",
    ] * 2
    assert all(cookie is None for _, _, _, cookie, _ in requests)
    admissions = gate.admissions
    assert len(admissions) == len(requests) == 6
    assert [rate for _timestamp, rate in admissions] == [60] * len(requests)
    _assert_paced_rate_gate_admissions(admissions)


def test_dice_preview_pacing_assertion_rejects_unpaced_rate_gate(
        monkeypatch, loopback_http_server):
    """Negative control: bypassing pacing fails the same admission assertion."""
    server, _, state = loopback_http_server
    clock = _ScopedRateClock(time.monotonic())
    gate = _UnpacedAdmissionRecordingGate(clock)
    monkeypatch.setattr(
        dice_preview, "DICE_MCP_ENDPOINT", f"http://127.0.0.1:{server.server_port}/rpc",
    )
    monkeypatch.setattr(dice_preview, "_DICE_RATE_GATE", gate)
    monkeypatch.setattr(
        http_client_module, "time",
        SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )

    for _ in range(2):
        assert len(dice_preview.search_dice_jobs("fixture")) == 1
        assert state["connection_closed"].wait(timeout=2)

    assert len(gate.admissions) == len(state["dice_requests"]) == 6
    assert len({timestamp for timestamp, _rate in gate.admissions}) == 1
    with pytest.raises(AssertionError, match="rate gate admitted 60/min requests"):
        _assert_paced_rate_gate_admissions(gate.admissions)


@pytest.fixture
def yubhub_loopback_server(loopback_socket_guard):
    records = []
    records_lock = threading.Lock()
    state = {
        "accepted_connections": 0,
        "closed_connections": 0,
        "all_connections_closed": threading.Event(),
        "cancel_path": None,
        "cancelled_request": threading.Event(),
        "release_cancelled_request": threading.Event(),
        "status_by_path": {},
    }

    rows = [
        {"id": f"job_fixture-{index}", "title": "Backend Engineer",
         "company": "Fixture Co", "source_url": f"https://careers.fixture.example/jobs/{index}",
         "location": "Remote", "work_arrangement": "remote"}
        for index in (1, 2)
    ]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            finally:
                with records_lock:
                    state["closed_connections"] += 1
                    if state["closed_connections"] >= state["accepted_connections"]:
                        state["all_connections_closed"].set()

        def do_GET(self):
            with records_lock:
                request_number = len(records) + 1
                records.append((self.client_address[1], self.path,
                                self.headers.get("cookie"),
                                self.headers.get("authorization")))
            status = state["status_by_path"].get(self.path, 200)
            if self.path == "/search":
                payload = {"data": {"jobs": rows}}
            else:
                job_id = self.path.rsplit("/", 1)[-1]
                row = next(row for row in rows if row["id"] == job_id)
                payload = {"data": {"job": {
                    "id": row["id"], "title": row["title"],
                    "company": row["company"], "source_url": row["source_url"],
                    "description": "synthetic detail",
                }}}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if (request_number == 1 or self.path == "/search"
                    or self.path.startswith("/stats/job/")):
                self.send_header("Set-Cookie", "session=synthetic; Path=/")
            self.end_headers()
            if self.path == state["cancel_path"]:
                self.wfile.write(body[:8])
                self.wfile.flush()
                state["cancelled_request"].set()
                state["release_cancelled_request"].wait(timeout=4)
                try:
                    self.wfile.write(body[8:])
                    self.wfile.flush()
                except OSError:
                    self.close_connection = True
            else:
                self.wfile.write(body)

        def log_message(self, *_args):
            return

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self, *args, **kwargs):
            self.accepted_connections = 0
            super().__init__(*args, **kwargs)

        def get_request(self):
            request, address = super().get_request()
            with records_lock:
                self.accepted_connections += 1
                state["accepted_connections"] += 1
                # A prior connection can close before this one is accepted;
                # re-arm the event so it only reports the current connections.
                if state["closed_connections"] < state["accepted_connections"]:
                    state["all_connections_closed"].clear()
            return request, address

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, records, state
    finally:
        state["release_cancelled_request"].set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive(), "YubHub loopback fixture thread did not stop"


def _wire_yubhub_to_loopback(monkeypatch, server):
    root = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(yubhub_module, "API_URL", root + "/search")
    monkeypatch.setattr(
        yubhub_module, "listing_url",
        lambda raw: f"{root}/stats/job/{raw['id']}",
    )
    real_urlsplit = yubhub_module.urlsplit

    def fixture_origin_urlsplit(url):
        parsed = real_urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1":
            return real_urlsplit("https://api.yubhub.co" + parsed.path)
        return parsed

    # The adapter still applies its production same-origin validator; this
    # fixture maps only its synthetic loopback URLs to the allowed API origin.
    monkeypatch.setattr(yubhub_module, "urlsplit", fixture_origin_urlsplit)
    return root


def _capture_yubhub_http_clients(monkeypatch, adapter):
    clients = []
    create_client = adapter._new_http_client

    def capture(max_response_bytes, **kwargs):
        client = create_client(max_response_bytes, **kwargs)
        clients.append((max_response_bytes, kwargs.get("pool", False), client))
        return client

    monkeypatch.setattr(adapter, "_new_http_client", capture)
    return clients


def test_yubhub_search_reuses_operation_local_loopback_connection(
        monkeypatch, yubhub_loopback_server):
    server, records, state = yubhub_loopback_server
    _wire_yubhub_to_loopback(monkeypatch, server)
    adapter = yubhub_module.YubHub(request_timeout=2, rate_limit=30)
    clients = _capture_yubhub_http_clients(monkeypatch, adapter)

    batch = adapter.search()

    assert len(batch.items) == 2
    assert [record[1] for record in records] == [
        "/search", "/stats/job/job_fixture-1", "/stats/job/job_fixture-2",
    ]
    assert len([record for record in records if record[1] == "/search"]) == 1
    detail_ports = [record[0] for record in records if record[1].startswith("/stats/job/")]
    assert len(detail_ports) == 2 and detail_ports[0] == detail_ports[1]
    assert server.accepted_connections == 2  # one listing connection plus one detail pool
    assert (clients[0][0], clients[0][1]) == (
        yubhub_module.MAX_RESPONSE_BYTES, False,
    ), "listing must retain its one-request transport"
    assert [(maximum, pool) for maximum, pool, _client in clients[1:]] == [(
        yubhub_module.MAX_DETAIL_RESPONSE_BYTES, True,
    )]
    assert all(client.is_closed for _maximum, _pool, client in clients)
    assert [record[2] for record in records] == [None] * len(records)
    assert [record[3] for record in records] == [None] * len(records)
    assert state["all_connections_closed"].wait(timeout=2)
    assert state["closed_connections"] == state["accepted_connections"]


@pytest.mark.parametrize("outcome", ("failure", "cancellation"))
def test_yubhub_search_closes_operation_pools_after_failure_or_cancellation(
        monkeypatch, yubhub_loopback_server, outcome):
    server, records, state = yubhub_loopback_server
    _wire_yubhub_to_loopback(monkeypatch, server)
    if outcome == "failure":
        state["status_by_path"]["/search"] = 503

    def check():
        if state["cancelled_request"].is_set():
            raise OperationCancelled("synthetic YubHub loopback cancellation")

    adapter = yubhub_module.YubHub(request_timeout=2, rate_limit=30, check=check)
    clients = _capture_yubhub_http_clients(monkeypatch, adapter)
    try:
        if outcome == "failure":
            with pytest.raises(SourceError, match="^SOURCE_SERVER_ERROR$"):
                adapter.search()
            assert [record[1] for record in records] == ["/search"]
        else:
            state["cancel_path"] = "/stats/job/job_fixture-1"
            with pytest.raises(OperationCancelled, match="^synthetic YubHub loopback cancellation$"):
                adapter.search()
            assert state["cancelled_request"].is_set()
            assert [record[1] for record in records] == [
                "/search", "/stats/job/job_fixture-1",
            ]
    finally:
        state["release_cancelled_request"].set()

    if outcome == "failure":
        assert [(maximum, pool) for maximum, pool, _client in clients] == [
            (yubhub_module.MAX_RESPONSE_BYTES, False),
        ]
    else:
        assert [pool for _maximum, pool, _client in clients] == [False, True]
    assert all(client.is_closed for _maximum, _pool, client in clients)
    assert [record[2] for record in records] == [None] * len(records)
    assert [record[3] for record in records] == [None] * len(records)
    assert state["all_connections_closed"].wait(timeout=2)


def test_source_http_client_reuses_loopback_connection_and_closes_pool(loopback_http_server):
    server, records, _state = loopback_http_server
    root = f"http://127.0.0.1:{server.server_port}"

    with SourceHttpClient(request_timeout=2, rate_limit=600, pool=True) as client:
        assert client.get_json(root + "/first", content_type="application/json") == {"ok": True}
        assert client.get_json(root + "/second", content_type="application/json") == {"ok": True}

    assert client.is_closed
    assert _state["connection_closed"].wait(timeout=2), "owned pooled connection stayed open after close"
    assert server.accepted_connections == 1
    assert [record[1] for record in records] == ["/first", "/second"]
    assert records[0][0] == records[1][0], "serial requests did not reuse the same TCP connection"
    assert [record[2] for record in records] == [None, None], "response cookie crossed request boundary"
    assert [record[3] for record in records] == [None, None], "authorization crossed request boundary"
    with pytest.raises(SourceError, match="^SOURCE_HTTP_CLIENT_CLOSED$"):
        client.get_json(root + "/after-close", content_type="application/json")


def test_source_http_pool_close_waits_for_inflight_response(loopback_http_server):
    server, _records, state = loopback_http_server
    root = f"http://127.0.0.1:{server.server_port}"
    client = SourceHttpClient(request_timeout=2, rate_limit=600, pool=True)
    results = []
    failures = []

    def request():
        try:
            results.append(client.get_json(root + "/hold", content_type="application/json"))
        except BaseException as failure:
            failures.append(failure)

    requester = threading.Thread(target=request)
    requester.start()
    assert state["requests"]["/hold"].wait(timeout=2), "loopback request did not reach its handler"
    close_finished = threading.Event()
    closer = threading.Thread(target=lambda: (client.close(), close_finished.set()))
    closer.start()
    deadline = time.monotonic() + 1
    while not client.is_closed and time.monotonic() < deadline:
        time.sleep(0.005)
    assert client.is_closed
    assert not close_finished.is_set(), "pool close returned before the response finished"
    state["release"]["/hold"].set()
    requester.join(timeout=2)
    closer.join(timeout=2)

    assert not requester.is_alive()
    assert not closer.is_alive()
    assert failures == []
    assert results == [{"ok": True}]
    assert close_finished.is_set()
    assert state["connection_closed"].wait(timeout=2)


def test_source_http_pool_cancellation_and_error_release_request_ownership(loopback_http_server):
    server, records, state = loopback_http_server
    root = f"http://127.0.0.1:{server.server_port}"
    cancel = threading.Event()
    cancelled = [False]
    stop = OperationCancelled("synthetic loopback cancellation")

    def check():
        if cancel.is_set() and not cancelled[0]:
            cancelled[0] = True
            raise stop

    client = SourceHttpClient(check=check, request_timeout=2, rate_limit=600, pool=True)
    failures = []

    def request_cancelled():
        try:
            client.get_json(root + "/cancel", content_type="application/json")
        except BaseException as failure:
            failures.append(failure)

    requester = threading.Thread(target=request_cancelled)
    requester.start()
    assert state["requests"]["/cancel"].wait(timeout=2), "cancellable request did not reach its handler"
    cancel.set()
    requester.join(timeout=2)
    state["release"]["/cancel"].set()
    requester.join(timeout=2)
    assert not requester.is_alive(), "cancellation did not release the in-flight request"
    assert failures == [stop]

    cancel.clear()
    with pytest.raises(SourceError, match="^SOURCE_SERVER_ERROR$"):
        client.get_json(root + "/server-error", content_type="application/json")
    assert client.get_json(root + "/after-error", content_type="application/json") == {"ok": True}
    client.close()
    assert client.is_closed
    assert [record[2] for record in records] == [None] * len(records)
    assert [record[3] for record in records] == [None] * len(records)


@pytest.mark.parametrize("outcome", ("success", "failure", "cancellation"))
def test_adapter_close_failure_does_not_replace_collection_outcome(outcome, caplog):
    class FailingCloseAdapter:
        def close(self):
            raise RuntimeError("synthetic close failure with private detail")

    def collect_outcome():
        try:
            if outcome == "success":
                return "collected"
            if outcome == "failure":
                raise SourceError("SOURCE_UNAVAILABLE")
            raise OperationCancelled("synthetic cancellation")
        finally:
            _close_source_adapter(FailingCloseAdapter())

    if outcome == "success":
        assert collect_outcome() == "collected"
    elif outcome == "failure":
        with pytest.raises(SourceError, match="^SOURCE_UNAVAILABLE$"):
            collect_outcome()
    else:
        with pytest.raises(OperationCancelled, match="^synthetic cancellation$"):
            collect_outcome()

    assert "source_adapter_close_failed" in caplog.text
    assert "private detail" not in caplog.text
