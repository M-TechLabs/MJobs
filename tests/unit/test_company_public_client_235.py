"""MJ-REQ-234 slice: public company reads route through SourceHttpClient."""
import hashlib
import socket
import threading
import time
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import httpx

from services.company_discovery import public_client
from services.company_discovery.dns_resolver import ResolverFailure
from services.company_discovery.public_client import (
    ACCEPT,
    MAX_RESPONSE_BYTES,
    HTTPStatusError,
    PublicCompanyClient,
    PublicFetchError,
    USER_AGENT,
)
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient
from tests.fixtures.company_dns import owned_resolvers


class _RawSocket:
    def __init__(self):
        self.connect_calls = []
        self.closed = 0
        self.tls = _TLS()

    def settimeout(self, _timeout):
        pass

    def connect(self, address):
        self.connect_calls.append(address)

    def shutdown(self, _how):
        pass

    def close(self):
        self.closed += 1


class _TLS:
    def __init__(self):
        self.wire = b""
        self.closed = 0
        self.hostname = None

    def settimeout(self, _timeout):
        pass

    def sendall(self, wire):
        self.wire += wire

    def do_handshake(self):
        pass

    def shutdown(self, _how):
        pass

    def close(self):
        self.closed += 1


class _Context:
    def __init__(self):
        self.hostnames = []
        self.minimum_version = None

    def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=True):
        self.hostnames.append(server_hostname)
        sock.tls.hostname = server_hostname
        return sock.tls


class _Response:
    def __init__(self, status=200, body=b"ok", headers=None):
        self.status = status
        self.headers = headers if headers is not None else [
            ("content-length", str(len(body))),
            ("content-type", "text/html"),
        ]
        self.chunks = iter([body, b""])
        self.closed = 0

    def begin(self):
        pass

    def getheaders(self):
        return self.headers

    def read(self, _size):
        return next(self.chunks, b"")

    def close(self):
        self.closed += 1


class _SpySourceHttpClient(SourceHttpClient):
    instances = []

    def __init__(self, **kwargs):
        self.recorded_calls = []
        type(self).instances.append({"kwargs": kwargs, "spy": self})
        super().__init__(**kwargs)

    def get_bytes(self, url, **kwargs):
        self.recorded_calls.append((url, kwargs))
        return super().get_bytes(url, **kwargs)


@contextmanager
def spy_source_http():
    _SpySourceHttpClient.instances = []
    with patch.object(public_client, "SourceHttpClient", _SpySourceHttpClient):
        yield _SpySourceHttpClient.instances


@contextmanager
def fake_wire(client, responses, *, resolve=None):
    if not isinstance(responses, list):
        responses = [responses]
    replies = iter(responses)
    context = _Context()
    raw_sockets = []

    def make_socket(_family=socket.AF_INET, _type=socket.SOCK_STREAM, _proto=0):
        sock = _RawSocket()
        raw_sockets.append(sock)
        return sock

    def make_response(*_args, **_kwargs):
        return next(replies)

    with ExitStack() as stack:
        stack.enter_context(patch.object(
            client, "_resolve",
            return_value=resolve or [(socket.AF_INET, ("8.8.8.8", 443))]))
        stack.enter_context(patch.object(client, "_wait"))
        stack.enter_context(patch(
            "services.company_discovery.public_client.socket.socket",
            side_effect=make_socket))
        stack.enter_context(patch(
            "services.company_discovery.public_client.ssl.create_default_context",
            return_value=context))
        stack.enter_context(patch(
            "services.company_discovery.public_client.http.client.HTTPResponse",
            side_effect=make_response))
        yield context, raw_sockets


class PublicCompanySharedHttpTests(unittest.TestCase):
    def test_public_request_is_dispatched_through_shared_source_http_client(self):
        client = PublicCompanyClient("https://example.test/jobs")
        body = b"<html>public page</html>"
        wire_response = _Response(headers=[
            ("content-length", str(len(body))),
            ("content-type", "text/html"),
        ], body=body)
        deadline = time.monotonic() + 10
        try:
            with spy_source_http() as instances, fake_wire(client, wire_response) as (
                    context, raw_sockets), self.assertLogs("mjobs.source_http", level="DEBUG") as logs:
                response = client._request_once(client.website, deadline)

            self.assertEqual(len(instances), 1)
            config = instances[0]["kwargs"]
            self.assertIsNotNone(config["transport"])
            self.assertIs(config["check"].__self__, config["transport"])
            self.assertIsInstance(config["request_timeout"], int)
            self.assertEqual(config["request_timeout"], 10)
            self.assertIsInstance(config["rate_limit"], int)
            self.assertEqual(config["rate_limit"], 60)
            self.assertEqual(config["user_agent"], USER_AGENT)
            self.assertEqual(config["accept"], ACCEPT)
            self.assertEqual(config["accept"], "text/html,application/xhtml+xml,*/*;q=0.1")
            self.assertIs(config["identity_encoding_only"], True)
            self.assertEqual(config["max_body_bytes"], MAX_RESPONSE_BYTES)
            self.assertEqual(config["watcher_name"], "mjobs-public-fetch-cancellation")
            self.assertEqual(config["log_label"], "company-public-fetch")
            self.assertIs(config["admit_rate_limit"], False)
            self.assertIsInstance(config["policy"], RequestPolicy)
            self.assertTrue(callable(config["policy"].status_error))

            calls = instances[0]["spy"].recorded_calls
            self.assertEqual(len(calls), 1)
            called_url, call_kwargs = calls[0]
            self.assertEqual(called_url, client.website)
            self.assertNotIn("absolute_deadline", call_kwargs)
            self.assertEqual(call_kwargs["redirect_error_code"], "SOURCE_REDIRECT_BLOCKED")
            self.assertEqual(call_kwargs["poll_interval"], public_client.DNS_POLL_INTERVAL)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, body)
            self.assertEqual(str(response.url), client.website)
            self.assertEqual(context.hostnames, ["example.test"])
            self.assertGreaterEqual(context.minimum_version, public_client.ssl.TLSVersion.TLSv1_2)
            self.assertEqual(len(raw_sockets), 1)
            self.assertEqual(raw_sockets[0].connect_calls, [("8.8.8.8", 443)])
            wire = raw_sockets[0].tls.wire
            self.assertTrue(wire.startswith(b"GET /jobs HTTP/1.1\r\n"))
            self.assertIn(b"Host: example.test:443\r\n", wire)
            self.assertIn(f"User-Agent: {USER_AGENT}\r\n".encode("ascii"), wire)
            self.assertIn(f"Accept: {ACCEPT}\r\n".encode("ascii"), wire)
            self.assertIn(b"Accept-Encoding: identity\r\n", wire)
            self.assertIn(b"Connection: close\r\n", wire)
            self.assertEqual(client._sockets, set())
            self.assertFalse(any(
                thread.name == "mjobs-public-fetch-cancellation"
                for thread in threading.enumerate()
            ))
            output = "\n".join(logs.output)
            self.assertIn("label=company-public-fetch", output)
            self.assertIn("outcome=ok", output)
            self.assertNotIn("example.test", output)
        finally:
            client.close()

    def test_private_dns_answers_fail_closed_before_any_socket(self):
        cases = (
            "DNS_PRIVATE",
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
             (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.2", 443))],
        )
        for case in cases:
            answers = (
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.2", 443))]
                if case == "DNS_PRIVATE" else case
            )
            expected = "DNS_PRIVATE"
            with self.subTest(expected=expected, answers=len(answers)):
                client = PublicCompanyClient("https://example.test/jobs")
                try:
                    with owned_resolvers(answers=answers) as resolver, \
                            patch.object(client, "_wait"), \
                            patch("services.company_discovery.public_client.socket.socket",
                                  side_effect=AssertionError("No socket after unsafe DNS")):
                        with self.assertRaisesRegex(PublicFetchError, expected):
                            client._request_once(client.website, time.monotonic() + 10)
                    resolver.assert_reaped()
                    self.assertEqual(client._sockets, set())
                finally:
                    client.close()

    def test_cross_origin_redirect_is_blocked_before_second_shared_request(self):
        client = PublicCompanyClient("https://example.test/jobs")
        redirect = _Response(302, body=b"", headers=[
            ("content-length", "0"),
            ("location", "https://127.0.0.1/private"),
        ])
        try:
            with spy_source_http() as instances, fake_wire(client, redirect) as (
                    _context, raw_sockets), patch.object(client, "_load_robots"):
                with self.assertRaisesRegex(PublicFetchError, "REDIRECT_BLOCKED"):
                    client.get(client.website)
            self.assertEqual(len(instances), 1)
            self.assertEqual(len(instances[0]["spy"].recorded_calls), 1)
            self.assertEqual(len(raw_sockets), 1)
            self.assertEqual(raw_sockets[0].connect_calls, [("8.8.8.8", 443)])
            self.assertEqual(client.blocked_redirect(), {
                "location": "https://127.0.0.1/private",
                "target": "https://127.0.0.1/private",
                "duplicate_location": False,
            })
            self.assertEqual(client._sockets, set())
        finally:
            client.close()

    def test_same_origin_redirects_use_shared_client_and_preserve_history(self):
        client = PublicCompanyClient("https://example.test/jobs")
        body = b"careers-page"
        replies = [
            _Response(302, body=b"", headers=[
                ("content-length", "0"),
                ("location", "/careers"),
            ]),
            _Response(200, body=body, headers=[
                ("content-length", str(len(body))),
                ("content-type", "text/html"),
            ]),
        ]
        try:
            with spy_source_http() as instances, fake_wire(client, replies) as (
                    context, raw_sockets), patch.object(client, "_load_robots"):
                response = client.get(client.website)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, body)
            self.assertEqual(str(response.url), "https://example.test/careers")
            self.assertEqual([item.status_code for item in response.history], [302])
            self.assertEqual(len(instances), 2)
            self.assertEqual([len(item["spy"].recorded_calls) for item in instances], [1, 1])
            self.assertEqual(len(raw_sockets), 2)
            self.assertEqual(context.hostnames, ["example.test", "example.test"])
            self.assertIn(b"GET /jobs HTTP/1.1\r\n", raw_sockets[0].tls.wire)
            self.assertIn(b"GET /careers HTTP/1.1\r\n", raw_sockets[1].tls.wire)
            self.assertEqual(
                [sock.connect_calls for sock in raw_sockets],
                [[("8.8.8.8", 443)], [("8.8.8.8", 443)]],
            )
            self.assertEqual(client._sockets, set())
        finally:
            client.close()

    def test_http_status_errors_keep_public_metadata_through_shared_client(self):
        body = b"remote-error-body"
        digest = hashlib.sha256(body).hexdigest()
        for status, code in ((300, "HTTP_STATUS_ERROR"), (401, "HTTP_STATUS_BLOCKED"),
                             (403, "HTTP_STATUS_BLOCKED"), (429, "HTTP_STATUS_BLOCKED"),
                             (500, "HTTP_STATUS_ERROR")):
            with self.subTest(status=status):
                client = PublicCompanyClient("https://example.test/jobs")
                headers = [("content-length", str(len(body))), ("content-type", "text/plain")]
                if status == 300:
                    headers.append(("location", "https://example.test/next"))
                reply = _Response(status, body=body, headers=headers)
                try:
                    with spy_source_http() as instances, fake_wire(client, reply), \
                            patch.object(client, "_load_robots"):
                        with self.assertRaises(HTTPStatusError) as raised:
                            client.get(client.website)
                    self.assertEqual(len(instances), 1)
                    self.assertEqual(len(instances[0]["spy"].recorded_calls), 1)
                    error = raised.exception
                    self.assertEqual(error.code, code)
                    self.assertEqual(error.status_code, status)
                    self.assertEqual(error.final_url, client.website)
                    self.assertEqual(error.response_sha256, digest)
                    self.assertEqual(error.redirect_count, 0)
                    self.assertEqual(str(error), code)
                    self.assertEqual(client._sockets, set())
                finally:
                    client.close()

    def test_cancellation_before_dispatch_does_not_create_shared_client(self):
        class Stop(Exception):
            pass

        stop = Stop("stop")

        def check():
            raise stop

        client = PublicCompanyClient("https://example.test/jobs", check=check)
        try:
            with spy_source_http() as instances:
                with self.assertRaises(Stop) as caught:
                    client._request_once(client.website, time.monotonic() + 10)
            self.assertIs(caught.exception, stop)
            self.assertEqual(instances, [])
            self.assertEqual(client._sockets, set())
        finally:
            client.close()

    def test_dns_timeout_is_not_overridden_by_shared_client_deadline_watcher(self):
        client = PublicCompanyClient("https://example.test/jobs")

        def delayed_timeout(*_args, **_kwargs):
            # Let the shared cancellation watcher observe the request deadline
            # while the resolver still owns the lookup and its typed timeout.
            time.sleep(0.16)
            raise PublicFetchError("DNS_TIMEOUT") from ResolverFailure("DNS_TIMEOUT")

        try:
            with patch.object(client, "_resolve", side_effect=delayed_timeout), \
                    patch.object(client, "_wait"):
                with self.assertRaises(PublicFetchError) as caught:
                    client._request_once(client.website, time.monotonic() + 0.05)
            self.assertEqual(caught.exception.code, "DNS_TIMEOUT")
            self.assertEqual(str(caught.exception), "DNS_TIMEOUT")
            self.assertIsInstance(caught.exception.__cause__, ResolverFailure)
            self.assertEqual(client._sockets, set())
            self.assertFalse(any(
                thread.name == "mjobs-public-fetch-cancellation"
                for thread in threading.enumerate()
            ))
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
