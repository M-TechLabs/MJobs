"""MJ-REQ-172 web-security sustain checks on the real application factory.

Synthetic hosts and records only. These cover request-boundary properties the
existing origin/Referer suites do not pin: Host allow-listing (DNS rebinding),
public-exemption path confusion, the API's cookie surface, public-host exposure
of the generated API schema, the CSP directive set, and the absence of raw-HTML
sinks in production web sources.
"""
import asyncio
import copy
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import BROWSER_SECURITY_HEADERS, create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE

PUBLIC_HOST = "mjobs.example.test"
LOCAL_HOST = "127.0.0.1:8090"
PRIVATE_MARKER = "alex@example.test"
ROOT = Path(__file__).resolve().parents[2]


async def raw_asgi_get(app, path, headers):
    """Dispatch an unnormalized path, as a non-browser client or proxy can."""
    seen = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            seen["status"] = message["status"]
            seen["headers"] = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            seen["body"] = seen.get("body", b"") + message.get("body", b"")

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("203.0.113.9", 1), "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)
    return seen


class WebSecuritySustainTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-web-sec-173-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'security.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def app(self, public_host=""):
        with patch.dict(os.environ, {"MJOBS_PUBLIC_HOST": public_host}):
            return create_app(self.store, "http://127.0.0.1:8090", self.root,
                              "redis://127.0.0.1:1/0", operation_mode="PERSONAL")

    def client(self, public_host=""):
        client = TestClient(self.app(public_host))
        self.clients.append(client)
        return client

    def test_unlisted_host_is_rejected_even_with_matching_same_origin_metadata(self):
        # DNS rebinding: the attacker's page and the rebound API share a host,
        # so Origin and Sec-Fetch-Site look "same-origin" unless Host is allow-listed.
        for public_host in ("", PUBLIC_HOST):
            client = self.client(public_host)
            for host in ("rebound.example", "localhost.rebound.example",
                         "127.0.0.1.rebound.example", "mjobs.example.test.rebound.example"):
                with self.subTest(public_host=public_host, host=host):
                    response = client.get("/profiles", headers={
                        "host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"})
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn(PRIVATE_MARKER, response.text)
                    mutation = client.post("/jobs/manual", json={}, headers={
                        "host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"})
                    self.assertEqual(mutation.status_code, 400)

    def test_listed_local_host_still_reads_and_public_host_denies_headerless_reads(self):
        local = self.client().get("/profiles", headers={"host": LOCAL_HOST})
        self.assertEqual(local.status_code, 200)
        self.assertIn(PRIVATE_MARKER, local.text)

        public = self.client(PUBLIC_HOST)
        denied = public.get("/profiles", headers={"host": PUBLIC_HOST})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(PRIVATE_MARKER, denied.text)
        allowed = public.get("/profiles", headers={
            "host": PUBLIC_HOST, "origin": f"https://{PUBLIC_HOST}"})
        self.assertEqual(allowed.status_code, 200)

    def test_public_path_exemptions_cannot_be_used_to_reach_private_routes(self):
        for public_host, host in (("", LOCAL_HOST), (PUBLIC_HOST, PUBLIC_HOST)):
            app = self.app(public_host)
            for path in ("/assets/../profiles", "/assets/x/../../profiles", "/health/../profiles",
                         "/assets/%2e%2e/profiles", "//profiles"):
                for extra in ({}, {"origin": "https://attacker.example"},
                              {"sec-fetch-site": "cross-site"}):
                    with self.subTest(public_host=public_host, path=path, extra=extra):
                        result = asyncio.run(raw_asgi_get(app, path, {"host": host, **extra}))
                        self.assertNotEqual(result["status"], 200)
                        self.assertNotIn(PRIVATE_MARKER.encode(), result.get("body", b""))
                        for name, value in BROWSER_SECURITY_HEADERS.items():
                            self.assertEqual(result["headers"][name.lower()], value)

    def test_generated_api_schema_is_not_a_public_read_on_the_public_host(self):
        public = self.client(PUBLIC_HOST)
        for path in ("/openapi.json", "/docs", "/redoc"):
            with self.subTest(path=path):
                response = public.get(path, headers={"host": PUBLIC_HOST})
                self.assertEqual(response.status_code, 403)
                cross_site = public.get(path, headers={
                    "host": PUBLIC_HOST, "origin": "https://attacker.example"})
                self.assertEqual(cross_site.status_code, 403)

    def test_api_issues_no_cookies_on_reads_mutations_or_denials(self):
        client = self.client()
        responses = [
            client.get("/profiles", headers={"host": LOCAL_HOST}),
            client.get("/health", headers={"host": LOCAL_HOST}),
            client.post("/jobs/manual", json={}, headers={"host": LOCAL_HOST}),
            client.post("/jobs/manual", json={}, headers={
                "host": LOCAL_HOST, "origin": "https://attacker.example"}),
            client.get("/profiles", headers={"host": "rebound.example"}),
            client.get("/does-not-exist", headers={"host": LOCAL_HOST}),
        ]
        self.assertEqual([r.status_code for r in responses][3:5], [403, 400])
        for response in responses:
            self.assertNotIn("set-cookie", response.headers)

    def test_csp_has_no_script_or_style_escape_hatches_and_blocks_framing(self):
        csp = BROWSER_SECURITY_HEADERS["Content-Security-Policy"]
        directives = {part.split()[0]: part.split()[1:] for part in csp.split(";") if part.strip()}
        for token in ("'unsafe-inline'", "'unsafe-eval'", "'unsafe-hashes'", "*", "http:", "https:"):
            for name in ("default-src", "script-src", "style-src", "connect-src", "object-src"):
                self.assertNotIn(token, directives.get(name, []), (name, token))
        self.assertEqual(directives["script-src"], ["'self'"])
        self.assertEqual(directives["object-src"], ["'none'"])
        self.assertEqual(directives["frame-ancestors"], ["'none'"])
        self.assertEqual(directives["base-uri"], ["'self'"])
        self.assertEqual(directives["form-action"], ["'self'"])
        response = self.client().get("/health", headers={"host": LOCAL_HOST})
        self.assertEqual(response.headers["content-security-policy"], csp)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


class WebSourceSinkTests(unittest.TestCase):
    SINKS = re.compile(
        r"dangerouslySetInnerHTML|\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML|"
        r"document\.write\w*\(|\beval\(|new Function\(|\bsrcDoc\b|"
        r"setAttribute\(\s*['\"]on\w+['\"]")

    def test_production_web_sources_have_no_raw_html_or_code_execution_sinks(self):
        sources = [path for path in (ROOT / "apps" / "web" / "src").rglob("*")
                   if path.suffix in {".ts", ".tsx", ".js", ".jsx"}
                   and ".test." not in path.name and "__tests__" not in path.parts]
        self.assertGreater(len(sources), 20)
        offenders = [f"{path.relative_to(ROOT).as_posix()}:{number}"
                     for path in sources
                     for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                     if self.SINKS.search(line)]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
