"""Shared source HTTP client: bounded, cancellable and privacy-preserving."""
import threading
import unittest
from unittest.mock import patch

import httpx

from services.discovery.sources import http_client
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from workers.operations import OperationCancelled, OperationTimedOut


class TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = tuple(chunks)
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            yield chunk

    def close(self):
        self.closed = True


def adapter(handler, **kwargs):
    return SourceHttpClient(
        transport=httpx.MockTransport(handler),
        check=kwargs.pop("check", lambda: None),
        **kwargs,
    )


class SourceHttpClientTests(unittest.TestCase):
    def test_client_keeps_bounded_transport_and_header_contract(self):
        captured = {}
        real_client = httpx.Client

        def capture_client(*args, **kwargs):
            captured.update(kwargs)
            return real_client(*args, **kwargs)

        client = adapter(lambda _request: httpx.Response(200, json={"ok": True}))
        with patch.object(http_client.httpx, "Client", side_effect=capture_client):
            self.assertEqual(client.get_json("https://example.invalid/api"), {"ok": True})

        self.assertIs(captured["follow_redirects"], False)
        self.assertIs(captured["trust_env"], False)
        self.assertEqual(captured["timeout"], 10)
        self.assertEqual(captured["headers"],
                         {"User-Agent": "MJobs-Discovery/1.0", "Accept": "application/json"})

    def test_identity_encoding_is_opt_in_and_rejected_before_body_streaming(self):
        requests = []

        def identity_response(request):
            requests.append(request)
            return httpx.Response(200, content=b'{"ok":true}', headers={
                "content-type": "application/json", "content-encoding": "identity",
            })

        identity_client = adapter(identity_response, identity_encoding_only=True)
        self.assertEqual(identity_client.get_bytes(
            "https://example.invalid/api", content_type="application/json"), b'{"ok":true}')
        self.assertEqual(requests[0].headers["accept-encoding"], "identity")

        class Unreadable(httpx.SyncByteStream):
            def __init__(self):
                self.started = False
                self.closed = False

            def __iter__(self):
                self.started = True
                raise AssertionError("Rejected encoded body must not be consumed")
                yield b""

            def close(self):
                self.closed = True

        rejected_stream = Unreadable()

        def encoded_response(request):
            requests.append(request)
            return httpx.Response(200, stream=rejected_stream, headers={
                "content-type": "application/json", "content-encoding": "gzip",
            })

        with self.assertRaises(SourceError) as raised:
            adapter(encoded_response, identity_encoding_only=True).get_bytes(
                "https://example.invalid/api", content_type="application/json")
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_INVALID")
        self.assertEqual(requests[1].headers["accept-encoding"], "identity")
        self.assertFalse(rejected_stream.started)
        self.assertTrue(rejected_stream.closed)

    def test_request_timeout_is_bounded_by_remaining_worker_budget(self):
        captured = {}
        real_client = httpx.Client

        def capture_client(*args, **kwargs):
            captured.update(kwargs)
            return real_client(*args, **kwargs)

        def check():
            pass

        check.remaining_seconds = lambda: 0.5
        client = adapter(lambda _request: httpx.Response(200, json={}), check=check)
        with patch.object(http_client.httpx, "Client", side_effect=capture_client):
            client.get_json("https://example.invalid/api")
        self.assertEqual(captured["timeout"], 0.5)

    def test_rate_gate_does_not_burst_after_a_wait(self):
        client = SourceHttpClient(transport=object(), rate_limit=60)
        now = [100.0]
        sleeps = []

        def monotonic():
            return now[0]

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        with patch.object(http_client.time, "monotonic", side_effect=monotonic), \
                patch.object(http_client.time, "sleep", side_effect=sleep):
            client._wait_for_rate_limit(1.0)
            first = client._last_request
            client._wait_for_rate_limit(1.0)

        self.assertAlmostEqual(client._last_request, first + 1.0, places=6)
        self.assertEqual(len(sleeps), 1)

    def test_redirect_is_rejected_without_a_second_request(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(302, headers={"location": "https://elsewhere.invalid/"})

        with self.assertRaises(SourceError) as raised:
            adapter(handler).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(len(requests), 1)

    def test_rate_limit_and_server_error_keep_retry_after_contract(self):
        with self.assertRaises(SourceError) as raised:
            adapter(lambda _request: httpx.Response(
                429, headers={"retry-after": "45"})).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_RATE_LIMITED")
        self.assertEqual(raised.exception.retry_seconds, 45)

        with self.assertRaises(SourceError) as raised:
            adapter(lambda _request: httpx.Response(503)).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_SERVER_ERROR")
        self.assertEqual(raised.exception.retry_seconds, 300)

    def test_other_status_is_bounded_and_payload_is_closed(self):
        stream = TrackingStream([b"blocked"])
        with self.assertRaises(SourceError) as raised:
            adapter(lambda _request: httpx.Response(403, stream=stream)).get_json(
                "https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_UNAVAILABLE")
        self.assertEqual(raised.exception.retry_seconds, 300)
        self.assertTrue(stream.closed)

    def test_invalid_json_and_byte_ceiling_fail_closed_and_close_stream(self):
        invalid = TrackingStream([b"not json"])
        with self.assertRaises(SourceError) as raised:
            adapter(lambda _request: httpx.Response(200, stream=invalid)).get_json(
                "https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_INVALID")
        self.assertTrue(invalid.closed)

        oversized = TrackingStream([b"x" * 2048])
        with self.assertRaises(SourceError) as raised:
            adapter(lambda _request: httpx.Response(200, stream=oversized),
                    max_body_bytes=1024).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_LIMIT")
        self.assertTrue(oversized.closed)

    def test_timeout_and_network_failures_keep_retry_contract(self):
        def timeout(_request):
            raise httpx.ConnectTimeout("synthetic timeout")

        with self.assertRaises(SourceError) as raised:
            adapter(timeout).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_TIMEOUT")
        self.assertEqual(raised.exception.retry_seconds, 120)

        def network(_request):
            raise httpx.ConnectError("synthetic network failure")

        with self.assertRaises(SourceError) as raised:
            adapter(network).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_NETWORK_ERROR")
        self.assertEqual(raised.exception.retry_seconds, 120)

    def test_body_deadline_closes_response_before_source_time_limit(self):
        # Drive the client's monotonic clock explicitly. A loaded CI runner can
        # stall between reading the worker budget and dispatching the request,
        # expiring a short wall-clock budget before any body is streamed. The
        # controlled clock keeps dispatch inside the 50ms budget and advances
        # past the body deadline only while the response body is iterated.
        clock = [100.0]

        class SlowStream(httpx.SyncByteStream):
            def __init__(self):
                self.iterated = False
                self.closed = False

            def __iter__(self):
                self.iterated = True
                yield b'{"jobs": ['
                clock[0] = 100.1
                yield b"]}"

            def close(self):
                self.closed = True

        class BudgetCheck:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return max(0.0, 100.05 - clock[0])

        stream = SlowStream()
        with patch.object(http_client.time, "monotonic",
                          side_effect=lambda: clock[0]):
            with self.assertRaises(SourceError) as raised:
                adapter(lambda _request: httpx.Response(200, stream=stream),
                        check=BudgetCheck()).get_json("https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_TIME_LIMIT")
        self.assertTrue(stream.iterated,
                        "The response body was never streamed before the budget expired")
        self.assertTrue(stream.closed)

    def test_pre_dispatch_budget_expiry_skips_dispatch_without_body_stream(self):
        # Model the loaded-runner stall that used to make the body-deadline
        # fixture flaky: setup after the budget read spends the whole 50ms
        # budget before the transport starts. Production must fail closed
        # before dispatch, leaving no request or response stream to close.
        clock = [100.0]
        requests = []
        stream = TrackingStream([b'{"jobs": []}'])

        class BudgetCheck:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return max(0.0, 100.05 - clock[0])

        def handler(request):
            requests.append(request)
            return httpx.Response(200, stream=stream)

        real_client = httpx.Client

        def stalled_setup(*args, **kwargs):
            clock[0] += 0.06
            return real_client(*args, **kwargs)

        with patch.object(http_client.httpx, "Client", side_effect=stalled_setup), \
                patch.object(http_client.time, "monotonic",
                             side_effect=lambda: clock[0]):
            with self.assertRaises(SourceError) as raised:
                adapter(handler, check=BudgetCheck()).get_json(
                    "https://example.invalid/api")
        self.assertEqual(raised.exception.code, "SOURCE_TIME_LIMIT")
        self.assertEqual(requests, [])
        self.assertFalse(stream.closed)

    def test_local_budget_expiry_wins_over_matching_body_deadline(self):
        clock = [100.0]

        class DripBody(httpx.SyncByteStream):
            closed = False

            def __iter__(self):
                clock[0] = 100.81
                yield b'{"jobs": []}'

            def close(self):
                self.closed = True

        stream = DripBody()

        def check():
            if clock[0] >= 100.8:
                raise OperationTimedOut("OPERATION_TIMEOUT")

        def remaining_seconds():
            check()
            return max(0.0, 100.8 - clock[0])

        check.remaining_seconds = remaining_seconds
        client = adapter(lambda _request: httpx.Response(200, stream=stream),
                         check=check, request_timeout=2)
        with patch.object(http_client.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(OperationTimedOut):
                client.get_json("https://example.invalid/api", poll_interval=60)
        self.assertTrue(stream.closed)

    def test_provider_body_deadline_remains_time_limit_with_longer_local_budget(self):
        clock = [100.0]

        class DripBody(httpx.SyncByteStream):
            closed = False

            def __iter__(self):
                clock[0] = 105.01
                yield b'{"jobs": []}'

            def close(self):
                self.closed = True

        stream = DripBody()

        def check():
            if clock[0] >= 110.0:
                raise OperationTimedOut("OPERATION_TIMEOUT")

        check.remaining_seconds = lambda: max(0.0, 110.0 - clock[0])
        client = adapter(lambda _request: httpx.Response(200, stream=stream),
                         check=check, request_timeout=2)
        with patch.object(http_client.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(SourceError) as raised:
                client.get_json("https://example.invalid/api", poll_interval=60)
        self.assertEqual(raised.exception.code, "SOURCE_TIME_LIMIT")
        self.assertTrue(stream.closed)

    def test_cancellation_is_preserved_and_owned_stream_is_closed(self):
        started = threading.Event()
        released = threading.Event()
        cancellation = OperationCancelled("synthetic cancel")
        errors = []

        class StalledStream(httpx.SyncByteStream):
            def __iter__(self):
                started.set()
                released.wait(2)
                yield b'{"jobs": []}'

            def close(self):
                released.set()

        def check():
            if started.is_set():
                raise cancellation

        client = SourceHttpClient(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, stream=StalledStream())),
            check=check,
            request_timeout=2,
            watcher_name="mjobs-test-source-http",
        )

        def run():
            try:
                client.get_json("https://example.invalid/api", poll_interval=0.01)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(started.wait(1))
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [cancellation])

    def test_logging_carries_no_source_inputs(self):
        with self.assertLogs("mjobs.source_http", level="DEBUG") as captured:
            adapter(lambda _request: httpx.Response(200, json={}),
                    log_label="remotive").get_json(
                "https://example.invalid/api",
                params={"search": "PRIVATE-SEARCH-TERM"},
            )
        text = "\n".join(captured.output)
        self.assertIn("outcome=ok", text)
        self.assertNotIn("PRIVATE-SEARCH-TERM", text)
        self.assertNotIn("example.invalid", text)
        self.assertNotIn("search=", text)


if __name__ == "__main__":
    unittest.main()
