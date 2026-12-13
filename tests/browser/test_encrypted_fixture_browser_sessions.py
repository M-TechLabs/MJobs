"""Opt-in browser-instance restart proof for cookie-only synthetic state."""
from __future__ import annotations

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import secrets
import threading
import unittest
from urllib.parse import urlsplit

from fixtures.browser_ports import bound_browser_socket, create_browser_server
from fixtures.encrypted_browser_sessions import (
    decrypt_cookie_state,
    encrypt_cookie_state,
    revoke_cookie_state,
)
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


class _ReadbackHandler(BaseHTTPRequestHandler):
    observed: list[str] = []

    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        type(self).observed.append(self.path)
        login_value = {"/login-a": "synthetic-session-a",
                       "/login-b": "synthetic-session-b"}.get(self.path)
        expected_readback = {"/readback-a": "synthetic-session-a",
                             "/readback-b": "synthetic-session-b"}.get(self.path)
        body = ("fixture-login" if login_value else
                "fixture-readback" if expected_readback and
                f"mjobs_fixture_session={expected_readback}" in cookie
                else "no-session")
        if login_value:
            self.send_response(200)
            self.send_header("Set-Cookie", f"mjobs_fixture_session={login_value}; HttpOnly; Path=/; SameSite=Lax")
        else:
            self.send_response(200 if body == "fixture-readback" else 401)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode("ascii"))

    def log_message(self, *_args):
        return


@unittest.skipUnless(os.environ.get("MJOBS_RUN_ENCRYPTED_BROWSER_FIXTURE") == "1",
                     "explicit fixture browser slot required")
class EncryptedFixtureBrowserSessionProof(unittest.TestCase):
    def test_two_scoped_sessions_survive_closed_browser_instances(self):
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        _ReadbackHandler.observed = []
        with ExitStack() as cleanup:
            server = create_browser_server(
                lambda port: ThreadingHTTPServer(("127.0.0.1", port), _ReadbackHandler))
            server.daemon_threads = True
            cleanup.callback(server.server_close)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            cleanup.callback(server_thread.join, timeout=5)
            cleanup.callback(server.shutdown)
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            wrong_socket = bound_browser_socket()
            cleanup.callback(wrong_socket.close)
            wrong_port = wrong_socket.getsockname()[1]
            self.assertNotEqual(port, wrong_port)
            wrong_origin = f"http://127.0.0.1:{wrong_port}"
            key = secrets.token_bytes(32)
            workspace, profile = "synthetic-workspace", "synthetic-profile"
            seed_outside_attempts: list[str] = []
            sessions = (("session-a", "/login-a", "/readback-a", "/readback-b",
                         "synthetic-session-a"),
                        ("session-b", "/login-b", "/readback-b", "/readback-a",
                         "synthetic-session-b"))
            wrong_port_attempts: list[str] = []
            external_attempts: list[str] = []
            temporary = PrivateTemporaryDirectory(prefix="mjobs-encrypted-browser-session-")
            cleanup.callback(temporary.cleanup)

            # Seed both independent profiles first. Each Browser and context is closed
            # before any session is restored, so the second phase is a fresh instance.
            for session, login_path, *_ in sessions:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    with ExitStack() as browser_cleanup:
                        browser_cleanup.callback(browser.close)
                        context = browser.new_context(service_workers="block")
                        browser_cleanup.callback(context.close)

                        def seed_route(route):
                            request_url = route.request.url
                            request_origin = (f"{urlsplit(request_url).scheme}://"
                                              f"{urlsplit(request_url).netloc}")
                            if request_origin == origin:
                                route.continue_()
                            else:
                                seed_outside_attempts.append(request_origin)
                                route.abort()

                        context.route("**/*", seed_route)
                        page = context.new_page()
                        self.assertEqual(page.goto(origin + login_path).status, 200)
                        cookies = context.cookies(origin)
                        named = [cookie for cookie in cookies
                                 if cookie["name"] == "mjobs_fixture_session"]
                        self.assertEqual(len(named), 1)
                        cookie = named[0]
                        self.assertEqual(cookie["value"], dict((item[0], item[4])
                                                               for item in sessions)[session])
                        self.assertEqual(cookie["domain"], "127.0.0.1")
                        self.assertEqual(cookie["path"], "/")
                        self.assertTrue(cookie["httpOnly"])
                        self.assertFalse(cookie["secure"])
                        self.assertEqual(cookie["expires"], -1)
                        encrypt_cookie_state(
                            root=temporary.name, key=key, workspace_id=workspace,
                            profile_id=profile, session_id=session, origin=origin,
                            cookie_value=cookie["value"],
                        )
                        cleanup.callback(
                            revoke_cookie_state, root=temporary.name, key=key,
                            workspace_id=workspace, profile_id=profile, session_id=session,
                            origin=origin,
                        )

            # The scope mismatch is rejected before any new Chromium launch.
            for session, *_ in sessions:
                with self.assertRaises(ValueError):
                    decrypt_cookie_state(root=temporary.name, key=key,
                                         workspace_id=workspace, profile_id=profile,
                                         session_id=session, origin=wrong_origin)

            for session, _, own_readback, opposite_readback, expected_cookie in sessions:
                state = decrypt_cookie_state(root=temporary.name, key=key,
                                             workspace_id=workspace, profile_id=profile,
                                             session_id=session, origin=origin)
                self.assertEqual(state["origins"], [])
                self.assertEqual(len(state["cookies"]), 1)
                restored = state["cookies"][0]
                self.assertEqual(restored["value"], expected_cookie)
                self.assertNotIn("url", restored)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    with ExitStack() as browser_cleanup:
                        browser_cleanup.callback(browser.close)
                        context = browser.new_context(storage_state=state,
                                                      service_workers="block")
                        browser_cleanup.callback(context.close)

                        def route_request(route):
                            request_url = route.request.url
                            request_origin = (f"{urlsplit(request_url).scheme}://"
                                              f"{urlsplit(request_url).netloc}")
                            if request_origin == origin:
                                route.continue_()
                            elif request_origin == wrong_origin:
                                wrong_port_attempts.append(request_url)
                                route.abort()
                            else:
                                external_attempts.append(request_origin)
                                route.abort()

                        context.route("**/*", route_request)
                        if session == "session-a":
                            blocked_page = context.new_page()
                            try:
                                with self.assertRaises(PlaywrightError):
                                    blocked_page.goto(wrong_origin + "/intercept-before-egress")
                            finally:
                                blocked_page.close()
                            self.assertEqual(wrong_port_attempts,
                                             [wrong_origin + "/intercept-before-egress"])
                        page = context.new_page()
                        self.assertEqual(page.goto(origin + opposite_readback).status, 401)
                        self.assertEqual(page.goto(origin + own_readback).status, 200)
                        self.assertEqual(page.text_content("body"), "fixture-readback")

            self.assertEqual(external_attempts, [])
            self.assertEqual(seed_outside_attempts, [])
            self.assertEqual(_ReadbackHandler.observed.count("/login-a"), 1)
            self.assertEqual(_ReadbackHandler.observed.count("/login-b"), 1)
            self.assertEqual(_ReadbackHandler.observed.count("/readback-a"), 2)
            self.assertEqual(_ReadbackHandler.observed.count("/readback-b"), 2)
            self.assertNotIn("/intercept-before-egress", _ReadbackHandler.observed)


if __name__ == "__main__":
    unittest.main()
