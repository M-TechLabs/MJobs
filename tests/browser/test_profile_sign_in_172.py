"""Synthetic loopback sign-in survives a Chromium and application restart."""
import os
import secrets
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from services.applications.browser_profiles import (
    begin_owned_browser_session,
    browser_profile_path,
)
from services.documents.private_storage import create_private_directory
from tests.browser.test_windows_browser_profile_readmission_127 import (
    _chromium_launch_args,
    _chromium_persistent_context,
    _deny_only_proxy,
)


class _Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/login":
            self._html(200, b'<form method="post"><input name="user">'
                       b'<input type="password" name="pass"><button>Sign in</button></form>')
        elif self.path == "/private":
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
            if cookie and cookie.value in self.server.sessions:
                self._html(200, b"fixture-authenticated")
            else:
                self._html(401, b"sign-in-required")
        else:
            self._html(404, b"missing")

    def _html(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b'<link rel="icon" href="data:,"><body>' + body + b"</body>")

    def do_POST(self):
        self.server.attempts += 1
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path != "/login" or fields != {"user": ["fixture"], "pass": ["synthetic-only"]}:
            self._html(403, b"denied")
            return
        token = secrets.token_hex(24)
        self.server.sessions.add(token)
        self.send_response(303)
        self.send_header("Set-Cookie", f"session={token}; Max-Age=300; Path=/; HttpOnly; SameSite=Strict")
        self.send_header("Location", "/private")
        self.end_headers()


@contextmanager
def _site():
    with ThreadingHTTPServer(("127.0.0.1", 0), _Site) as server:
        server.sessions = set()
        server.attempts = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _visit(root: Path, port: int, label: str, *, login: bool):
    origin = f"http://127.0.0.1:{port}"
    with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": label if login else "other"}):
        profile = browser_profile_path(root, initialize=True)
    assert profile == root / "browser-profile" / label
    with _deny_only_proxy() as (proxy, proxy_port):
        args = _chromium_launch_args(origin_port=port, proxy_port=proxy_port)
        owned = begin_owned_browser_session(profile)
        try:
            with _chromium_persistent_context(label, profile, args) as context:
                context.route("**/*", lambda route: route.continue_()
                              if urlsplit(route.request.url)[:2] == urlsplit(origin)[:2]
                              else route.abort())
                page = context.new_page()
                page.set_default_timeout(5000)
                response = page.goto(origin + "/private")
                if login:
                    assert response.status == 401
                    page.goto(origin + "/login")
                    page.locator("[name=user]").fill("fixture")
                    page.locator("[name=pass]").fill("synthetic-only")
                    page.get_by_role("button").click()
                    page.wait_for_url(origin + "/private")
                else:
                    assert response.status == 200
                assert page.locator("body").inner_text() == "fixture-authenticated"
                assert page.evaluate("document.cookie") == ""
        except BaseException:
            owned.abandon()
            raise
        assert owned.end()
        assert proxy.rejections.count == 0
    assert browser_profile_path(root) == profile


@pytest.mark.parametrize("label", ["review", "browser-profile"])
def test_pinned_profile_keeps_server_session_after_restart(tmp_path, label):
    root = tmp_path / "synthetic-app"
    create_private_directory(root)
    with _site() as site:
        _visit(root, site.server_port, label, login=True)
        _visit(root, site.server_port, label, login=False)
        # A new interpreter has no in-memory browser, cookie or selection state.
        child = subprocess.run([
            sys.executable, "-c",
            ("import sys; from pathlib import Path; "
             "from tests.browser.test_profile_sign_in_172 import _visit; "
             "_visit(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], login=False)"),
            str(root), str(site.server_port), label,
        ], capture_output=True, timeout=40, check=False)
        assert child.returncode == 0, "synthetic restart readmission failed"
        assert site.attempts == 1
