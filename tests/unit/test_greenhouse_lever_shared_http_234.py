"""MJ-REQ-234: Greenhouse and Lever use the shared bounded HTTP client."""
import inspect
import logging
import unittest
from unittest.mock import patch

import httpx

from services.discovery.sources import greenhouse, http_client
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RateGate, RequestPolicy, SourceHttpClient
from services.discovery.sources.lever import Lever

POSTING = "00000000-0000-4000-8000-000000000001"


def adapters(transport, **kwargs):
    return (greenhouse.Greenhouse("example", transport=transport, **kwargs),
            Lever("global:example", transport=transport, **kwargs))


class SharedClientAdoptionTests(unittest.TestCase):
    def test_adapters_own_no_direct_http_stack(self):
        source = inspect.getsource(greenhouse) + inspect.getsource(
            inspect.getmodule(Lever))
        for forbidden in ("httpx.Client(", "SourceTransport(", "client.stream(",
                          "iter_bytes(", "threading.Thread("):
            self.assertNotIn(forbidden, source)

    def test_every_request_goes_through_shared_client(self):
        calls = []
        real = SourceHttpClient.get_json

        def spy(client, url, **kwargs):
            calls.append((type(client), url))
            return real(client, url, **kwargs)

        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, json={"jobs": []} if "greenhouse" in request.url.host else [],
            request=request))
        for adapter in adapters(transport):
            with patch.object(SourceHttpClient, "get_json", spy):
                adapter._request("/jobs" if isinstance(adapter, greenhouse.Greenhouse) else "")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(kind is SourceHttpClient for kind, _url in calls))

    def test_headers_and_cookie_isolation_are_preserved(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json=[], request=request,
                                  headers={"Set-Cookie": "session=secret; Path=/"})

        board = Lever("global:example", transport=httpx.MockTransport(handler))
        with board._request_client_scope():
            board._request("", {"mode": "json"})
            board._request("", {"mode": "json"})
        self.assertEqual(len(seen), 2)
        for request in seen:
            self.assertEqual(request.headers["user-agent"], "MJobs/0.1 public-read-only")
            self.assertEqual(request.headers["accept"], "application/json")
            self.assertNotIn("cookie", request.headers)

    def test_redirect_is_refused_after_exactly_one_request(self):
        for adapter_type, name in ((greenhouse.Greenhouse, "example"),
                                   (Lever, "global:example")):
            with self.subTest(adapter=adapter_type.__name__):
                requests = []

                def handler(request):
                    requests.append(request)
                    return httpx.Response(302, headers={"location": "https://evil.example/x"},
                                          request=request)

                adapter = adapter_type(name, transport=httpx.MockTransport(handler))
                with self.assertRaisesRegex(SourceError, "^SOURCE_REDIRECT_BLOCKED$"):
                    adapter._get("")
                self.assertEqual(len(requests), 1)
                self.assertEqual(adapter.health(), "SOURCE_REDIRECT_BLOCKED")

    def test_body_over_the_byte_ceiling_is_refused(self):
        body = b"[" + b" " * 5_000_001 + b"]"
        for adapter in adapters(httpx.MockTransport(lambda request: httpx.Response(
                200, content=body, headers={"content-type": "application/json"},
                request=request))):
            with self.subTest(adapter=type(adapter).__name__):
                with self.assertRaisesRegex(SourceError, "^SOURCE_PAYLOAD_LIMIT$"):
                    adapter._get("")

    def test_bounded_body_just_under_the_ceiling_is_accepted(self):
        body = b"[" + b" " * 4_000_000 + b"]"
        adapter = Lever("global:example", transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=body, headers={"content-type": "application/json"},
                request=request)))
        self.assertEqual(adapter._get(""), [])
        self.assertEqual(adapter.health(), "HEALTHY")

    def test_shared_logging_never_contains_tenant_or_url(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(503, request=request))
        adapter = greenhouse.Greenhouse("private-tenant-marker", transport=transport)
        with self.assertLogs("mjobs.source_http", logging.DEBUG) as captured:
            with self.assertRaises(SourceError):
                adapter._get("/jobs")
        text = "\n".join(captured.output)
        self.assertIn("label=greenhouse", text)
        self.assertNotIn("private-tenant-marker", text)
        self.assertNotIn("boards-api", text)

    def test_pacing_state_survives_client_turnover(self):
        adapter = greenhouse.Greenhouse("example", rate_limit=60)
        first = adapter._new_http_client()
        second = adapter._new_http_client()
        self.assertIs(first._rate_gate, second._rate_gate)
        adapter._last_request = 12.5
        self.assertEqual(second._last_request, 12.5)
        scoped = []
        with adapter._request_client_scope():
            scoped.append(adapter._scoped_http_client)
        self.assertTrue(scoped[0].is_closed)
        self.assertIsNone(adapter._scoped_http_client)


class SharedClientPolicyNegativeControlTests(unittest.TestCase):
    """The opt-in policy must not change the default contract of other adapters."""

    def client(self, handler, **kwargs):
        return SourceHttpClient(transport=httpx.MockTransport(handler), **kwargs)

    def test_default_client_keeps_shared_error_codes(self):
        cases = ((404, "SOURCE_UNAVAILABLE"), (503, "SOURCE_SERVER_ERROR"),
                 (429, "SOURCE_RATE_LIMITED"))
        for status, code in cases:
            with self.subTest(status=status):
                client = self.client(lambda request, s=status: httpx.Response(s, request=request))
                with self.assertRaisesRegex(SourceError, f"^{code}$"):
                    client.get_json("https://example.invalid/a")

    def test_default_client_converts_transport_errors(self):
        def handler(request):
            raise httpx.ConnectError("synthetic", request=request)

        with self.assertRaisesRegex(SourceError, "^SOURCE_NETWORK_ERROR$"):
            self.client(handler).get_json("https://example.invalid/a")

    def test_default_client_payload_codes(self):
        client = self.client(lambda request: httpx.Response(
            200, content=b"{", headers={"content-type": "application/json"}, request=request))
        with self.assertRaisesRegex(SourceError, "^SOURCE_PAYLOAD_INVALID$"):
            client.get_json("https://example.invalid/a", content_type="application/json")
        wrong = self.client(lambda request: httpx.Response(
            200, content=b"{}", headers={"content-type": "text/plain"}, request=request))
        with self.assertRaisesRegex(SourceError, "^SOURCE_PAYLOAD_INVALID$"):
            wrong.get_json("https://example.invalid/a", content_type="application/json")

    def test_policy_raises_adapter_codes_and_raw_transport_errors(self):
        policy = RequestPolicy(
            status_error=lambda response: SourceError(f"X_{response.status_code}", 7),
            content_type_error_code="X_TYPE", invalid_json_error_code="X_JSON",
            raw_transport_errors=True)
        with self.assertRaisesRegex(SourceError, "^X_404$") as raised:
            self.client(lambda request: httpx.Response(404, request=request),
                        policy=policy).get_json("https://example.invalid/a")
        self.assertEqual(raised.exception.retry_seconds, 7)

        def handler(request):
            raise httpx.ConnectError("synthetic", request=request)

        with self.assertRaises(httpx.ConnectError):
            self.client(handler, policy=policy).get_json("https://example.invalid/a")
        bad = self.client(lambda request: httpx.Response(
            200, content=b"{", headers={"content-type": "application/json"}, request=request),
            policy=policy)
        with self.assertRaisesRegex(SourceError, "^X_JSON$"):
            bad.get_json("https://example.invalid/a", content_type="application/json")

    def test_policy_status_hook_is_not_used_for_success_or_redirect(self):
        calls = []
        policy = RequestPolicy(status_error=lambda response: calls.append(1) or SourceError("X"))
        ok = self.client(lambda request: httpx.Response(200, json={}, request=request), policy=policy)
        self.assertEqual(ok.get_json("https://example.invalid/a"), {})
        redirect = self.client(lambda request: httpx.Response(
            302, headers={"location": "/x"}, request=request), policy=policy)
        with self.assertRaisesRegex(SourceError, "^SOURCE_REDIRECT_BLOCKED$"):
            redirect.get_json("https://example.invalid/a")
        self.assertEqual(calls, [])

    def test_clients_share_one_pacing_gate(self):
        gate = RateGate()
        first = SourceHttpClient(transport=object(), rate_gate=gate)
        second = SourceHttpClient(transport=object(), rate_gate=gate)
        first._last_request = 5.0
        self.assertEqual(second._last_request, 5.0)
        self.assertIsNot(SourceHttpClient(transport=object())._rate_gate, gate)

    def test_late_wake_rebases_admission_without_bursting(self):
        client = SourceHttpClient(transport=object(), rate_limit=600)
        client._last_request = 0.0
        now = [0.0]
        wakes = []

        def sleep(seconds):
            wakes.append(seconds)
            now[0] = 0.5 if len(wakes) == 1 else now[0] + seconds

        with patch.object(http_client.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(http_client.time, "sleep", side_effect=sleep):
            client._wait_for_rate_limit(0.05)
            first = now[0]
            client._wait_for_rate_limit(0.05)
        self.assertAlmostEqual(now[0] - first, 0.1)

    def test_pooled_client_reuses_and_closes_an_injected_transport_once(self):
        closes = []

        class Tracking(httpx.MockTransport):
            def close(self):
                closes.append(1)

        client = SourceHttpClient(
            transport=Tracking(lambda request: httpx.Response(200, json=[], request=request)),
            pool=True, policy=RequestPolicy(pool_injected_transport=True))
        client.get_json("https://example.invalid/a")
        client.get_json("https://example.invalid/b")
        self.assertEqual(closes, [])
        client.close()
        self.assertEqual(closes, [1])

    def test_pool_ignores_injected_transport_by_default(self):
        closes = []

        class Tracking(httpx.MockTransport):
            def close(self):
                closes.append(1)

        client = SourceHttpClient(
            transport=Tracking(lambda request: httpx.Response(200, json=[], request=request)),
            pool=True)
        client.get_json("https://example.invalid/a")
        client.get_json("https://example.invalid/b")
        self.assertEqual(closes, [1, 1])


if __name__ == "__main__":
    unittest.main()
