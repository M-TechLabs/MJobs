"""Recovered owned-wire regressions under the current fixed-origin Slack contract.

Only the injected transport can map a synthetic logical URL to an owned peer.
These tests make no request to Slack and do not claim external TLS/delivery.
"""
from contextlib import suppress
import json
import logging
import socket
import threading
import time
import httpx
import pytest
from services.discovery.sources.http_transport import SourceTransport
from services.notifications.configuration import parse_config
from services.notifications.providers.slack import SlackProvider, _Deadline
from tests.unit.test_slack_provider import config_data, event

TOKEN = "synthetic_slack_webhook_secret"

class HTTPPeer:
    """Single owned bounded thread/socket with deterministic synthetic replies."""
    def __init__(self, *, status=200, body=b"ok", headers=None, mode="normal", method="POST"):
        self.status, self.body, self.mode = status, body, mode
        self.method = method.encode("ascii")
        self.headers = [("Content-Type", "text/plain")] if headers is None else list(headers)
        self.requests = []
        self.connections = 0
        self.errors = []
        self.stop = threading.Event()
        self.received = threading.Event()
        self.lock = threading.Lock()
        self.active = None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.server.bind(("127.0.0.1", 0))
            self.server.listen(4)
            self.server.settimeout(.1)
            self.port = self.server.getsockname()[1]
        except BaseException:
            self.server.close()
            raise
        self.thread = threading.Thread(target=self._serve, name="owned-slack-http-fixture")

    def __enter__(self):
        try:
            self.thread.start()
        except BaseException:
            self.server.close()
            raise
        return self

    def __exit__(self, *args):
        self.stop.set()
        with self.lock:
            active = self.active
        if active is not None:
            with suppress(OSError):
                active.shutdown(socket.SHUT_RDWR)
            active.close()
        self.server.close()
        self.thread.join(3)
        if self.thread.is_alive():
            raise RuntimeError("SLACK_FIXTURE_THREAD_DID_NOT_STOP")
        if self.errors:
            raise AssertionError("SLACK_FIXTURE_ERROR:" + ",".join(self.errors))

    def _read_request(self, connection):
        data = bytearray()
        while b"\r\n\r\n" not in data:
            if len(data) >= 8192:
                raise ValueError("HEADERS_TOO_LARGE")
            chunk = connection.recv(min(1024, 8192 - len(data)))
            if not chunk:
                raise ValueError("HEADERS_INCOMPLETE")
            data.extend(chunk)
        header, body = bytes(data).split(b"\r\n\r\n", 1)
        lines = header.split(b"\r\n")
        method, target, version = lines[0].split(b" ")
        if method != self.method or version != b"HTTP/1.1":
            raise ValueError("UNEXPECTED_REQUEST")
        headers = {}
        for line in lines[1:]:
            name, value = line.split(b":", 1)
            key = name.lower()
            if key in headers:
                raise ValueError("DUPLICATE_REQUEST_HEADER")
            headers[key] = value.strip()
        if self.method == b"POST":
            size = int(headers.get(b"content-length", b"-1"))
        else:
            if b"content-length" in headers:
                raise ValueError("UNEXPECTED_BODY")
            if body:
                raise ValueError("UNEXPECTED_BODY")
            size = 0
        if not 0 <= size <= 8192:
            raise ValueError("BODY_TOO_LARGE")
        body = bytearray(body)
        while len(body) < size:
            chunk = connection.recv(min(1024, size - len(body)))
            if not chunk:
                raise ValueError("BODY_INCOMPLETE")
            body.extend(chunk)
        if len(body) != size:
            raise ValueError("BODY_LENGTH_MISMATCH")
        self.requests.append({"target": target, "body": bytes(body), "headers": headers})
        self.received.set()

    def _respond(self, connection):
        if self.mode == "lost_ack":
            return
        if self.mode == "slow_headers":
            self.stop.wait(4)
            return
        length = len(self.body) + (1 if self.mode == "truncated" else 0)
        rows = [
            ("Content-Length", str(length)), ("Connection", "close"), *self.headers,
        ]
        response = (
            "HTTP/1.1 " + str(self.status) + " Synthetic\r\n"
            + "".join(name + ": " + value + "\r\n" for name, value in rows)
            + "\r\n"
        ).encode("ascii")
        connection.sendall(response)
        if self.mode == "slow_body":
            connection.sendall(self.body[:1])
            self.stop.wait(4)
            return
        connection.sendall(self.body)

    def _serve(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self.stop.is_set():
                    self.errors.append("ACCEPT_FAILED")
                return
            with self.lock:
                self.active = connection
            self.connections += 1
            try:
                with connection:
                    connection.settimeout(2)
                    self._read_request(connection)
                    self._respond(connection)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A bounded client may close an oversized or timed-out reply.
            except OSError:
                if not self.stop.is_set():
                    self.errors.append("SOCKET_FAILED")
            except Exception as error:
                self.errors.append(type(error).__name__)
            finally:
                with self.lock:
                    self.active = None


class LoopbackTransport(httpx.BaseTransport):
    """Only the test harness can remap the fixed synthetic logical destination."""
    def __init__(self, port, host='hooks.slack.com', deadline_type=_Deadline, method="POST"):
        self.port = port
        self.host = host
        self.deadline_type = deadline_type
        self.method = method
        self.requests = 0
        self.deadline = None
        self.closed = False
        self.inner = SourceTransport(self._check)

    def _check(self):
        if self.deadline is None:
            raise RuntimeError("LOOPBACK_DEADLINE_MISSING")
        self.deadline()

    def handle_request(self, request):
        if (request.url.scheme != "https" or request.url.host != self.host
                or request.url.port not in (None, 443) or request.method != self.method):
            raise RuntimeError("NON_SYNTHETIC_LOGICAL_TARGET")
        self.requests += 1
        self.deadline = self.deadline_type(request.extensions["timeout"]["read"])
        target = "http://127.0.0.1:" + str(self.port) + request.url.raw_path.decode("ascii")
        if self.method == "POST":
            mapped = httpx.Request(
                "POST", target, headers=request.headers, content=request.read(),
                extensions=request.extensions.copy(),
            )
        else:
            mapped = httpx.Request(
                self.method, target, headers=request.headers,
                extensions=request.extensions.copy(),
            )
        return self.inner.handle_request(mapped)

    def close(self):
        self.closed = True
        self.inner.close()


def local_provider(tmp_path, transport):
    return SlackProvider(parse_config(config_data(tmp_path, request_timeout=2)),
                         transport=transport, environ={"SLACK_SYNTHETIC_TOKEN": TOKEN})


def test_actual_loopback_ack_and_payload_then_owned_teardown(tmp_path):
    with HTTPPeer() as peer, LoopbackTransport(peer.port) as transport:
        result = local_provider(tmp_path, transport).send(event())
        assert (result.status, result.code) == ("DELIVERED", "NOTIFICATION_SERVER_ACKNOWLEDGED")
        assert peer.connections == len(peer.requests) == transport.requests == 1
        request = peer.requests[0]
        assert request["target"].decode() == "/services/T0123456789/B0123456789/" + TOKEN
        assert json.loads(request["body"]) == {"text": event().message, "mrkdwn": False}
        assert request["headers"][b"accept-encoding"] == b"identity"
        assert b"private-operation-id" not in request["body"]
    assert transport.closed and not peer.thread.is_alive() and peer.server.fileno() == -1


@pytest.mark.parametrize("mode", ["lost_ack", "truncated"])
def test_actual_post_without_complete_ack_is_unknown(tmp_path, mode):
    with HTTPPeer(mode=mode) as peer, LoopbackTransport(peer.port) as transport:
        result = local_provider(tmp_path, transport).send(event())
        assert peer.received.is_set() and len(peer.requests) == 1
        assert result.status == "UNKNOWN" and result.message_id is None
    assert not peer.thread.is_alive() and transport.closed


@pytest.mark.parametrize("status,code,delay", [
    (401, "NOTIFICATION_AUTH_REJECTED", 0),
    (403, "NOTIFICATION_DESTINATION_REJECTED", 0),
    (400, "NOTIFICATION_DESTINATION_REJECTED", 0),
    (429, "NOTIFICATION_RATE_LIMITED", 3),
])
def test_actual_local_rejections_and_rate_headers(tmp_path, status, code, delay):
    with HTTPPeer(status=status, body=b"PRIVATE_ERROR", headers=[("Retry-After", "3")]) as peer, LoopbackTransport(peer.port) as transport:
        result = local_provider(tmp_path, transport).send(event())
        assert (result.status, result.code, result.retry_after) == ("REJECTED", code, delay)
        assert peer.connections == len(peer.requests) == 1
        assert "PRIVATE_ERROR" not in repr(result)


@pytest.mark.parametrize("mode", ["slow_headers", "slow_body"])
def test_actual_socket_deadline_is_bounded_and_peer_stops(tmp_path, mode):
    started = time.monotonic()
    with HTTPPeer(mode=mode) as peer, LoopbackTransport(peer.port) as transport:
        result = local_provider(tmp_path, transport).send(event())
        assert (result.status, result.code) == ("UNKNOWN", "NOTIFICATION_DELIVERY_TIMEOUT")
        assert time.monotonic() - started < 3.5
        assert len(peer.requests) == 1
    assert time.monotonic() - started < 5 and not peer.thread.is_alive() and transport.closed


def test_actual_oversized_raw_reply_is_bounded(tmp_path):
    with HTTPPeer(body=b"x" * 8193) as peer, LoopbackTransport(peer.port) as transport:
        result = local_provider(tmp_path, transport).send(event())
        assert result.code == "NOTIFICATION_ACK_TOO_LARGE" and len(peer.requests) == 1
    assert not peer.thread.is_alive() and transport.closed


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_actual_secret_redirect_and_response_headers_do_not_log(tmp_path, caplog, level):
    headers = [("Location", "https://hooks.slack.com/services/" + TOKEN), ("X-Private-Value", TOKEN)]
    with HTTPPeer(status=302, headers=headers) as peer, LoopbackTransport(peer.port) as transport:
        with caplog.at_level(level):
            result = local_provider(tmp_path, transport).send(event())
        assert result.status == "UNKNOWN" and len(peer.requests) == 1
        assert TOKEN not in caplog.text + repr(result)
    assert not peer.thread.is_alive() and transport.closed
