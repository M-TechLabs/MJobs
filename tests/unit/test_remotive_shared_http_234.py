"""Remotive adopts the shared HTTP client without changing its normal contract."""
import threading
import unittest
from unittest.mock import patch

import httpx

from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from services.discovery.sources.remotive import Remotive
from workers.operations import OperationCancelled


def remotive(handler, **kwargs):
    check = kwargs.pop("check", lambda: None)
    return Remotive(transport=httpx.MockTransport(handler), check=check, **kwargs)


class RemotiveSharedHttpTests(unittest.TestCase):
    def test_search_uses_shared_client_and_emits_one_bounded_get(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"jobs": []})

        adapter = remotive(handler)
        self.assertIsInstance(adapter._http, SourceHttpClient)
        self.assertEqual(adapter.search(search_term="engineer").items, ())

        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url).split("?")[0], "https://remotive.com/api/remote-jobs")
        self.assertEqual(request.headers["user-agent"], "MJobs-Discovery/1.0")
        self.assertEqual(request.headers["accept"], "application/json")
        self.assertEqual(adapter.health(), "HEALTHY")

    def test_repeated_searches_do_not_reuse_a_cached_body_or_conditional_get(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"jobs": []})

        adapter = remotive(handler)
        adapter.search()
        adapter.search()

        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertNotIn("if-none-match", request.headers)
            self.assertNotIn("if-modified-since", request.headers)

    def test_error_codes_and_health_remain_unchanged(self):
        def handler(request):
            target = str(request.url)
            if "status-500" in target:
                return httpx.Response(500, text="Server Error")
            if "status-429" in target:
                return httpx.Response(429, headers={"retry-after": "45"})
            if "invalid-json" in target:
                return httpx.Response(200, text="not json")
            raise httpx.ConnectTimeout("synthetic timeout")

        adapter = remotive(handler)

        with self.assertRaises(SourceError) as raised:
            adapter.search(search_term="status-500")
        self.assertEqual(raised.exception.code, "SOURCE_SERVER_ERROR")
        self.assertEqual(adapter.health(), "SOURCE_SERVER_ERROR")

        with self.assertRaises(SourceError) as raised:
            adapter.search(search_term="status-429")
        self.assertEqual(raised.exception.code, "SOURCE_RATE_LIMITED")
        self.assertEqual(raised.exception.retry_seconds, 45)
        self.assertEqual(adapter.health(), "SOURCE_RATE_LIMITED")

        with self.assertRaises(SourceError) as raised:
            adapter.search(search_term="invalid-json")
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_INVALID")
        self.assertEqual(adapter.health(), "SOURCE_PAYLOAD_INVALID")

        with self.assertRaises(SourceError) as raised:
            adapter.search()
        self.assertEqual(raised.exception.code, "SOURCE_TIMEOUT")
        self.assertEqual(adapter.health(), "SOURCE_TIMEOUT")

    def test_redirect_and_payload_ceiling_fail_closed(self):
        adapter = remotive(
            lambda _request: httpx.Response(302, headers={"location": "https://elsewhere.invalid/"}))
        with self.assertRaises(SourceError) as raised:
            adapter.search()
        self.assertEqual(raised.exception.code, "SOURCE_REDIRECT_BLOCKED")

        class LargeStream(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(80):
                    yield b"x" * 65536

        adapter = remotive(lambda _request: httpx.Response(200, stream=LargeStream()))
        with self.assertRaises(SourceError) as raised:
            adapter.search()
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_LIMIT")
        self.assertEqual(adapter.health(), "SOURCE_PAYLOAD_LIMIT")

    def test_cancellation_is_not_rewritten_and_stream_is_closed(self):
        started = threading.Event()
        closed = threading.Event()
        cancellation = OperationCancelled("synthetic cancel")

        class StalledStream(httpx.SyncByteStream):
            def __iter__(self):
                started.set()
                closed.wait(2)
                yield b'{"jobs": []}'

            def close(self):
                closed.set()

        def check():
            if started.is_set():
                raise cancellation

        adapter = remotive(
            lambda _request: httpx.Response(200, stream=StalledStream()),
            check=check,
            request_timeout=2,
        )
        error = []

        def run():
            try:
                adapter.search()
            except BaseException as failure:
                error.append(failure)

        thread = threading.Thread(target=run)
        with patch("services.discovery.sources.remotive.CANCELLATION_POLL_INTERVAL", 0.01):
            thread.start()
            self.assertTrue(started.wait(1))
            thread.join(2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(error, [cancellation])
        self.assertTrue(closed.is_set())

    def test_search_terms_are_sent_but_never_logged(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"jobs": []})

        adapter = remotive(handler)
        with self.assertLogs("mjobs.source_http", level="DEBUG") as captured:
            adapter.search(search_term="PRIVATE-SEARCH-TERM")
        text = "\n".join(captured.output)
        self.assertIn("search=PRIVATE-SEARCH-TERM", str(requests[0].url))
        self.assertNotIn("PRIVATE-SEARCH-TERM", text)
        self.assertIn("label=remotive", text)


if __name__ == "__main__":
    unittest.main()
