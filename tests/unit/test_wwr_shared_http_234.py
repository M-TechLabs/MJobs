"""Hermetic checks that WWR RSS uses the common bounded source HTTP path."""
import socket
import unittest
from unittest.mock import patch

import httpx

from services.discovery.sources.errors import SourceError
from services.discovery.sources.wwr import FEED_URL, WeWorkRemotely


FEED = b"""<?xml version='1.0'?>
<rss version='2.0'><channel><title>fixture</title><item>
<title>Example Co: Engineer</title>
<guid>https://weworkremotely.com/remote-jobs/example-engineer</guid>
<link>https://weworkremotely.com/remote-jobs/example-engineer</link>
</item></channel></rss>"""


class TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = tuple(chunks)
        self.closed = False

    def __iter__(self):
        yield from self.chunks

    def close(self):
        self.closed = True


class WWRSharedHttpTests(unittest.TestCase):
    def setUp(self):
        self.socket_patches = (
            patch.object(socket.socket, "connect", side_effect=AssertionError("real socket")),
            patch.object(socket.socket, "connect_ex", side_effect=AssertionError("real socket")),
            patch.object(socket, "create_connection", side_effect=AssertionError("real socket")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("real DNS")),
        )
        for patcher in self.socket_patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.socket_patches):
            patcher.stop()

    def test_fixed_feed_uses_shared_headers_and_preserves_rss_facade(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, content=FEED,
                                  headers={"content-type": "application/rss+xml"})

        adapter = WeWorkRemotely(transport=httpx.MockTransport(respond))
        batch = adapter.search()

        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), FEED_URL)
        self.assertEqual(requests[0].headers["user-agent"], "MJobs-Discovery/1.0")
        self.assertEqual(requests[0].headers["accept"],
                         "application/rss+xml, application/xml, text/xml")
        self.assertEqual(batch.endpoint, FEED_URL)
        self.assertEqual(len(batch.items), 1)
        self.assertEqual(batch.items[0].raw["title"], "Example Co: Engineer")
        self.assertEqual(adapter.health(), "HEALTHY")

    def test_redirect_and_retryable_statuses_keep_wwr_codes_and_retry_hints(self):
        cases = (
            (302, {"location": "https://elsewhere.invalid/feed"},
             "SOURCE_UNAVAILABLE", 300),
            (429, {"retry-after": "37"}, "SOURCE_RATE_LIMITED", 37),
            (503, {"retry-after": "45"}, "SOURCE_SERVER_ERROR", 300),
        )
        for status, headers, code, retry in cases:
            with self.subTest(status=status):
                requests = []
                transport = httpx.MockTransport(
                    lambda request: requests.append(request) or httpx.Response(
                        status, headers=headers, content=b"synthetic error body"))
                adapter = WeWorkRemotely(transport=transport)
                with self.assertRaises(SourceError) as failure:
                    adapter.search()
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(failure.exception.retry_seconds, retry)
                self.assertEqual(adapter.health(), code)
                self.assertEqual([str(request.url) for request in requests], [FEED_URL])

    def test_body_and_xml_failures_close_stream_and_adapter_can_be_reused(self):
        streams = [TrackingStream([b"<rss><channel>"]), TrackingStream([b"not xml"])]
        responses = iter(streams)
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(200, stream=next(responses)))
        adapter = WeWorkRemotely(transport=transport)

        with self.assertRaises(SourceError) as body_error:
            adapter.search()
        self.assertEqual(body_error.exception.code, "SOURCE_PAYLOAD_INVALID")
        self.assertTrue(streams[0].closed)
        self.assertEqual(adapter.health(), "SOURCE_PAYLOAD_INVALID")

        with self.assertRaises(SourceError) as xml_error:
            adapter.search()
        self.assertEqual(xml_error.exception.code, "SOURCE_PAYLOAD_INVALID")
        self.assertTrue(streams[1].closed)

        adapter.transport = httpx.MockTransport(
            lambda _request: httpx.Response(200, content=FEED))
        self.assertEqual(len(adapter.search().items), 1)
        self.assertEqual(adapter.health(), "HEALTHY")

    def test_provider_error_closes_response_and_next_request_uses_same_fixture(self):
        stream = TrackingStream([b"private provider diagnostic"])
        calls = []

        def respond(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(429, headers={"retry-after": "23"}, stream=stream)
            return httpx.Response(200, content=FEED, request=request)

        transport = httpx.MockTransport(respond)
        adapter = WeWorkRemotely(transport=transport)
        with self.assertRaises(SourceError) as failure:
            adapter.search()
        self.assertEqual(failure.exception.code, "SOURCE_RATE_LIMITED")
        self.assertEqual(failure.exception.retry_seconds, 23)
        self.assertTrue(stream.closed)
        self.assertEqual(adapter.health(), "SOURCE_RATE_LIMITED")

        self.assertEqual(len(adapter.search().items), 1)
        self.assertEqual(adapter.health(), "HEALTHY")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(request.url == httpx.URL(FEED_URL) for request in calls))

    def test_injected_transport_is_closed_by_request_owner(self):
        class CloseTrackingTransport(httpx.BaseTransport):
            def __init__(self):
                self.closed = False

            def handle_request(self, request):
                return httpx.Response(200, content=FEED, request=request)

            def close(self):
                self.closed = True

        transport = CloseTrackingTransport()
        adapter = WeWorkRemotely(transport=transport)
        self.assertEqual(len(adapter.search().items), 1)
        self.assertTrue(transport.closed)


if __name__ == "__main__":
    unittest.main()
