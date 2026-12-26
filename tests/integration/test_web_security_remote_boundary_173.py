"""MJ-REQ-172 reopened offline proof: remote paths, HTTPS/proxy and cookie surface.

Synthetic hosts, headers and records only. No deployed host is contacted.
These tests pin what the application can establish without Cloudflare Access:
public-host private routes require affirmative same-origin context, spoofed
Access/proxy/cookie headers cannot authenticate or authorize, the public origin
is always HTTPS (including generated redirects) with HSTS, and the API/web
sources issue and read no session cookies of their own.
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
HSTS = "max-age=31536000; includeSubDomains"
PUBLIC_ORIGIN = f"https://{PUBLIC_HOST}"


async def raw_asgi_request(app, method, path, headers, *, scheme="http"):
    """Dispatch a raw ASGI request with an explicit backend scheme."""
    seen = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            seen["status"] = message["status"]
            raw = message.get("headers", [])
            seen["header_list"] = [(k.decode().lower(), v.decode()) for k, v in raw]
            seen["headers"] = dict(seen["header_list"])
        elif message["type"] == "http.response.body":
            seen["body"] = seen.get("body", b"") + message.get("body", b"")

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": scheme, "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("203.0.113.9", 1), "server": ("127.0.0.1", 80),
    }
    await app(scope, receive, send)
    return seen


class RemoteSecurityBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-web-remote-173-")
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

    def assert_browser_headers(self, response, *, public=True):
        for name, value in BROWSER_SECURITY_HEADERS.items():
            self.assertEqual(response.headers.get(name.lower()), value, name)
        if public:
            self.assertEqual(response.headers.get("strict-transport-security"), HSTS)
        else:
            self.assertNotIn("strict-transport-security", response.headers)

    def test_public_host_origin_and_redirects_stay_https_behind_plain_http_backend(self):
        # Give the real static fallback a directory with an index, regardless of
        # whether the checkout has a frontend build.
        redirect_path = "/assets/redirect-probe"
        static_dir = self.root / "web" / "dist" / redirect_path.lstrip("/")
        static_dir.mkdir(parents=True)
        (static_dir / "index.html").write_text("<p>Redirect probe</p>", encoding="utf-8")
        with patch("apps.api.main.__file__", str(self.root / "api" / "main.py")):
            app = self.app(PUBLIC_HOST)
        # Cloudflare terminates TLS at the edge and forwards plain HTTP to the API.
        # The public origin must still be HTTPS, and redirects must never downgrade.
        for extra in ({}, {
            "x-forwarded-proto": "http",
            "x-forwarded-host": "localhost",
            "forwarded": "for=127.0.0.1;proto=http;host=localhost",
        }):
            with self.subTest(extra=extra):
                redirect = asyncio.run(raw_asgi_request(
                    app, "GET", redirect_path,
                    {"host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN, **extra},
                    scheme="http",
                ))
                self.assertEqual(redirect["status"], 307)
                self.assertEqual(redirect["headers"]["location"],
                                 f"{PUBLIC_ORIGIN}{redirect_path}/")
                self.assertEqual(redirect["headers"]["strict-transport-security"], HSTS)
                self.assertNotIn("set-cookie", redirect["headers"])

                allowed = asyncio.run(raw_asgi_request(
                    app, "GET", "/profiles",
                    {"host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN, **extra},
                    scheme="http",
                ))
                self.assertEqual(allowed["status"], 200)
                self.assertIn(PRIVATE_MARKER.encode(), allowed["body"])

                downgraded = asyncio.run(raw_asgi_request(
                    app, "GET", "/profiles",
                    {"host": PUBLIC_HOST, "origin": f"http://{PUBLIC_HOST}", **extra},
                    scheme="http",
                ))
                self.assertEqual(downgraded["status"], 403)
                self.assertNotIn(PRIVATE_MARKER.encode(), downgraded["body"])
                self.assertEqual(downgraded["headers"]["strict-transport-security"], HSTS)

        # Untrusted proxy headers cannot downgrade a backend request either.
        https_behind_http_header = asyncio.run(raw_asgi_request(
            app, "GET", "/profiles",
            {"host": PUBLIC_HOST, "origin": f"http://{PUBLIC_HOST}",
             "x-forwarded-proto": "https", "forwarded": "proto=https"},
            scheme="https",
        ))
        self.assertEqual(https_behind_http_header["status"], 403)
        self.assertNotIn(PRIVATE_MARKER.encode(), https_behind_http_header["body"])

        public = self.client(PUBLIC_HOST)
        denied = public.get("/profiles", headers={"host": PUBLIC_HOST}, follow_redirects=False)
        self.assertEqual(denied.status_code, 403)
        self.assert_browser_headers(denied)
        self.assertNotIn("set-cookie", denied.headers)

        allowed_read = public.get("/profiles", headers={
            "host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN}, follow_redirects=False)
        self.assertEqual(allowed_read.status_code, 200)
        self.assert_browser_headers(allowed_read)
        self.assertIn(PRIVATE_MARKER, allowed_read.text)

        local_health = public.get("/health", headers={"host": LOCAL_HOST})
        self.assertEqual(local_health.status_code, 200)
        self.assert_browser_headers(local_health, public=False)

        # The unhandled-error path is outside user middleware; it must still carry HSTS.
        with TestClient(self.app(PUBLIC_HOST), raise_server_exceptions=False) as client:
            with patch("apps.api.main.get_search_profile",
                       side_effect=RuntimeError("synthetic-private-email@example.test")):
                error = client.get("/search-profiles/private", headers={
                    "host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN})
        self.assertEqual(error.status_code, 500)
        self.assertEqual(error.json(), {"detail": "Internal server error"})
        self.assert_browser_headers(error)
        self.assertNotIn("synthetic-private-email", error.text)

    def test_spoofed_proxy_access_and_cookie_headers_cannot_authenticate_remote_paths(self):
        client = self.client(PUBLIC_HOST)
        spoof_sets = (
            {
                "cf-access-authenticated-user-email": "owner@example.test",
                "cf-access-jwt-assertion": "synthetic.jwt.assertion",
                "x-forwarded-user": "owner@example.test",
                "x-remote-user": "owner@example.test",
                "cf-connecting-ip": "127.0.0.1",
            },
            {
                "x-forwarded-for": "127.0.0.1", "x-real-ip": "127.0.0.1",
                "x-forwarded-host": "localhost", "x-forwarded-proto": "https",
                "forwarded": "for=127.0.0.1;proto=https;host=localhost",
            },
            {
                "cookie": "CF_Authorization=synthetic-session-token; session=synthetic-session-token",
                "x-forwarded-uri": "/profiles", "x-original-url": f"{PUBLIC_ORIGIN}/profiles",
                "x-rewrite-url": "/profiles",
            },
        )
        for extra in spoof_sets:
            for method, path, body in (("GET", "/profiles", None),
                                       ("POST", "/jobs/manual", {})):
                with self.subTest(method=method, path=path, extra=extra):
                    response = client.request(method, path, json=body,
                                              headers={"host": PUBLIC_HOST, **extra},
                                              follow_redirects=False)
                    self.assertEqual(response.status_code, 403)
                    self.assert_browser_headers(response)
                    self.assertNotIn(PRIVATE_MARKER, response.text)
                    self.assertNotIn("synthetic-session-token", response.text)
                    self.assertNotIn("synthetic.jwt.assertion", response.text)
                    self.assertNotIn("set-cookie", response.headers)
                    foreign = client.request(method, path, json=body, headers={
                        "host": PUBLIC_HOST, "origin": "https://attacker.example", **extra})
                    self.assertEqual(foreign.status_code, 403)

        # Path-rewrite headers do not change the route that the application serves.
        health = client.get("/health", headers={
            "host": PUBLIC_HOST, "x-original-url": f"{PUBLIC_ORIGIN}/profiles",
            "x-rewrite-url": "/profiles", "x-forwarded-uri": "/profiles"})
        self.assertEqual(health.status_code, 200)
        self.assertNotIn(PRIVATE_MARKER, health.text)

        # Proxy/identity headers cannot make an unlisted Host trusted.
        rebound = client.get("/profiles", headers={
            "host": "rebound.example", "origin": "http://rebound.example",
            "sec-fetch-site": "same-origin", "x-forwarded-host": PUBLIC_HOST,
            "cf-access-authenticated-user-email": "owner@example.test"})
        self.assertEqual(rebound.status_code, 400)
        self.assertNotIn(PRIVATE_MARKER, rebound.text)
        self.assertNotIn("set-cookie", rebound.headers)

        # The test-client hostname is not a trusted local host in public mode.
        test_host = client.get("/profiles", headers={"host": "testserver"})
        self.assertEqual(test_host.status_code, 400)
        self.assertNotIn(PRIVATE_MARKER, test_host.text)

        # Host casing normalizes to the same public boundary.
        uppercase = client.get("/profiles", headers={"host": PUBLIC_HOST.upper()})
        self.assertEqual(uppercase.status_code, 403)
        self.assert_browser_headers(uppercase)
        self.assertNotIn(PRIVATE_MARKER, uppercase.text)

    def test_remote_private_paths_require_same_origin_and_public_exemptions_stay_public(self):
        client = self.client(PUBLIC_HOST)
        private_paths = ("/profiles", "/profiles/fixture", "/settings", "/operations",
                         "/search-profiles/private", "/openapi.json", "/docs", "/redoc",
                         "/does-not-exist")
        for path in private_paths:
            for extra in ({}, {"sec-fetch-site": "cross-site"},
                          {"origin": "https://attacker.example"},
                          {"referer": "https://attacker.example/form"}):
                with self.subTest(path=path, extra=extra):
                    response = client.get(path, headers={"host": PUBLIC_HOST, **extra},
                                          follow_redirects=False)
                    self.assertEqual(response.status_code, 403)
                    self.assert_browser_headers(response)
                    self.assertNotIn(PRIVATE_MARKER, response.text)
                    self.assertNotIn("set-cookie", response.headers)
            allowed = client.get(path, headers={
                "host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN}, follow_redirects=False)
            self.assertNotEqual(allowed.status_code, 403, (path, allowed.text))
            self.assert_browser_headers(allowed)
            if path in ("/profiles", "/profiles/fixture"):
                self.assertEqual(allowed.status_code, 200)
                self.assertIn(PRIVATE_MARKER, allowed.text)

        public_paths = ("/", "/health", "/ready", "/readiness", "/favicon.ico",
                        "/favicon.svg", "/__deployment", "/assets/")
        for path in public_paths:
            with self.subTest(path=path):
                response = client.get(path, headers={
                    "host": PUBLIC_HOST, "origin": "https://attacker.example",
                    "sec-fetch-site": "cross-site"}, follow_redirects=False)
                self.assertNotEqual(response.status_code, 403)
                self.assert_browser_headers(response)
                self.assertNotIn(PRIVATE_MARKER, response.text)
                self.assertNotIn("set-cookie", response.headers)
                if path == "/__deployment":
                    self.assertEqual(set(response.json()), {"commit", "version", "operation_mode"})
                if path == "/health":
                    self.assertFalse(response.json()["external_submission_enabled"])

        # Similar-looking paths and raw traversal do not inherit a public exemption.
        for path in ("/health/", "/healthz", "/readyz", "/__deployment/", "/assets"):
            response = client.get(path, headers={"host": PUBLIC_HOST}, follow_redirects=False)
            self.assertEqual(response.status_code, 403, path)
            self.assertNotIn(PRIVATE_MARKER, response.text)
        app = self.app(PUBLIC_HOST)
        for path in ("/assets/../profiles", "/assets/%2e%2e/profiles", "//profiles"):
            result = asyncio.run(raw_asgi_request(
                app, "GET", path, {"host": PUBLIC_HOST}))
            self.assertNotEqual(result["status"], 200, path)
            self.assertNotIn(PRIVATE_MARKER.encode(), result.get("body", b""))
            self.assertEqual(result["headers"]["strict-transport-security"], HSTS)

    def test_api_and_web_sources_issue_no_session_cookie_of_their_own(self):
        public = self.client(PUBLIC_HOST)
        edge_cookie = {"cookie": "CF_Authorization=synthetic-edge-session"}
        denied = public.get("/profiles", headers={"host": PUBLIC_HOST, **edge_cookie})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(PRIVATE_MARKER, denied.text)
        self.assertNotIn("synthetic-edge-session", denied.text)
        self.assertNotIn("set-cookie", denied.headers)

        allowed = public.get("/profiles", headers={
            "host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN, **edge_cookie})
        self.assertEqual(allowed.status_code, 200)
        self.assertIn(PRIVATE_MARKER, allowed.text)
        self.assertNotIn("set-cookie", allowed.headers)
        self.assertEqual(allowed.headers.get("cache-control"), "no-store")

        local = self.client()
        responses = [
            local.get("/profiles", headers={"host": LOCAL_HOST, **edge_cookie}),
            local.get("/health", headers={"host": LOCAL_HOST, **edge_cookie}),
            local.post("/jobs/manual", json={}, headers={"host": LOCAL_HOST, **edge_cookie}),
            local.post("/jobs/manual", json={}, headers={
                "host": LOCAL_HOST, "origin": "https://attacker.example", **edge_cookie}),
            local.get("/does-not-exist", headers={"host": LOCAL_HOST, **edge_cookie}),
            local.post("/health", json={}, headers={"host": LOCAL_HOST, **edge_cookie}),
            public.get("/profiles/", headers={
                "host": PUBLIC_HOST, "origin": PUBLIC_ORIGIN, **edge_cookie},
                follow_redirects=False),
        ]
        for response in responses:
            self.assertNotIn("set-cookie", response.headers)
            self.assertNotIn("synthetic-edge-session", response.text)

        cookie_writer = re.compile(
            r"\.set_cookie\s*\(|"
            r"headers\s*\[\s*['\"]set-cookie['\"]\s*\]\s*=|"
            r"headers\.append\s*\(\s*['\"]set-cookie['\"]|"
            r"setdefault\s*\(\s*['\"]set-cookie['\"]", re.IGNORECASE)
        production_roots = [ROOT / "apps" / "api", ROOT / "packages",
                            ROOT / "services", ROOT / "workers"]
        offenders = []
        for base in production_roots:
            for path in base.rglob("*.py"):
                if "__pycache__" in path.parts or path.name.startswith("test_"):
                    continue
                for number, line in enumerate(
                        path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if cookie_writer.search(line):
                        offenders.append(f"{path.relative_to(ROOT).as_posix()}:{number}")
        self.assertEqual(offenders, [])

        web_sources = [path for path in (ROOT / "apps" / "web" / "src").rglob("*")
                       if path.suffix in {".ts", ".tsx", ".js", ".jsx"}
                       and ".test." not in path.name and "__tests__" not in path.parts]
        self.assertGreater(len(web_sources), 20)
        cookie_readers = [
            f"{path.relative_to(ROOT).as_posix()}:{number}"
            for path in web_sources
            for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"document\s*\.\s*cookie", line)]
        self.assertEqual(cookie_readers, [])


if __name__ == "__main__":
    unittest.main()
