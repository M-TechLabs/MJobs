"""Opt-in Windows post-close Chromium Default/Network readmission diagnostic."""
from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from services.applications import browser_profiles
from services.applications.browser_profiles import (
    BrowserProfileUnsafe,
    HEADLESS_PROFILE_ARGS, begin_owned_browser_session,
    browser_profile_path,
)
from services.documents import private_storage
from services.documents.private_storage import (
    PrivateStorageError,
    create_private_directory,
)
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


_MAX_PROXY_REJECTIONS = 32
_LAUNCH_STAGES = frozenset({
    "sync_playwright",
    "launch_persistent_context",
    "context_close",
    "sync_playwright_exit",
})
_LAUNCH_ERROR_CODES = {
    "Error": "PLAYWRIGHT_ERROR",
    "TimeoutError": "PLAYWRIGHT_TIMEOUT",
    "TargetClosedError": "PLAYWRIGHT_TARGET_CLOSED",
    "PermissionError": "OS_PERMISSION_DENIED",
    "FileNotFoundError": "OS_FILE_NOT_FOUND",
    "OSError": "OS_ERROR",
}


class _BoundedRejections:
    """Count denials without retaining request URLs or growing without bound."""

    def __init__(self, limit: int = _MAX_PROXY_REJECTIONS):
        if type(limit) is not int or limit < 0:
            raise ValueError("invalid rejection limit")
        self._limit = limit
        self._count = 0
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def record(self) -> None:
        with self._lock:
            if self._count < self._limit:
                self._count += 1


class _LoopbackFixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        body = (
            b'<!doctype html><html><head><link rel="icon" href="data:,"></head>'
            b"<body>Synthetic loopback fixture</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Set-Cookie",
            "synthetic_session=fixture-cookie-marker; Path=/; Max-Age=300; HttpOnly; SameSite=Lax",
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - suppress raw server logs
        return


@contextlib.contextmanager
def _loopback_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackFixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _DenyOnlyProxyHandler(BaseHTTPRequestHandler):
    """Reject every proxy request and keep only a bounded count."""

    def _reject(self):
        self.server.rejections.record()
        self.close_connection = True
        try:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        except OSError:
            return

    do_CONNECT = _reject
    do_GET = _reject
    do_HEAD = _reject
    do_POST = _reject
    do_PUT = _reject
    do_PATCH = _reject
    do_DELETE = _reject
    do_OPTIONS = _reject
    do_TRACE = _reject

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self._reject
        raise AttributeError(name)

    def log_message(self, format, *args):  # noqa: A002 - suppress raw server logs
        return


class _DenyOnlyProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, *, limit: int = _MAX_PROXY_REJECTIONS):
        self.rejections = _BoundedRejections(limit)
        super().__init__(address, _DenyOnlyProxyHandler)


@contextlib.contextmanager
def _deny_only_proxy(*, limit: int = _MAX_PROXY_REJECTIONS):
    server = _DenyOnlyProxyServer(("127.0.0.1", 0), limit=limit)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _chromium_launch_args(*, origin_port: int, proxy_port: int) -> list[str]:
    if (type(origin_port) is not int or type(proxy_port) is not int
            or not 0 < origin_port <= 65535 or not 0 < proxy_port <= 65535):
        raise ValueError("invalid loopback port")
    return [
        # Scope all non-bypassed HTTP/HTTPS traffic to the local deny-only proxy;
        # only the explicit owned loopback test origin bypasses it.
        f"--proxy-server=http://127.0.0.1:{proxy_port}",
        f"--proxy-bypass-list=<-loopback>;127.0.0.1:{origin_port}",
        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        # Constrain background, update, telemetry, DNS-prefetch, QUIC/UDP and
        # non-proxied WebRTC traffic during the controlled launch.
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-sync",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--no-pings",
        "--disable-quic",
        "--dns-prefetch-disable",
        "--no-first-run",
        "--no-default-browser-check",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--disable-features=MediaRouter,OptimizationHints,Translate,"
        "AutofillServerCommunication,InterestFeedContentSuggestions,"
        "NetworkTimeServiceQuerying",
    ]


def _launch_failure_code(error: BaseException) -> str:
    return _LAUNCH_ERROR_CODES.get(type(error).__name__, "OTHER_ERROR")


def _launch_failure_message(label: str, stage: str, error: BaseException) -> str:
    if label not in {"default", "review"}:
        label = "unknown"
    if stage not in _LAUNCH_STAGES:
        stage = "other"
    return "PLAYWRIGHT_LAUNCH_REFUSED " + json.dumps({
        "profile_role": label,
        "stage": stage,
        "failure": _launch_failure_code(error),
    }, sort_keys=True)


@contextlib.contextmanager
def _chromium_persistent_context(label: str, profile: Path, args: list[str]):
    """Launch Chromium while never exposing raw Playwright exception text."""
    failure = None
    manager = None
    stage = "sync_playwright"
    try:
        from playwright.sync_api import sync_playwright
        manager = sync_playwright()
        playwright = manager.__enter__()
        stage = "launch_persistent_context"
        context = playwright.chromium.launch_persistent_context(
            str(profile), headless=True, args=[*HEADLESS_PROFILE_ARGS, *args],
        )
    except Exception as error:
        failure = _launch_failure_message(label, stage, error)
        error = None
        if manager is not None:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass
    if failure is not None:
        raise AssertionError(failure)
    try:
        yield context
    finally:
        close_failure = None
        try:
            context.close()
        except Exception as error:
            close_failure = _launch_failure_message(label, "context_close", error)
            error = None
        try:
            manager.__exit__(None, None, None)
        except Exception as error:
            if close_failure is None:
                close_failure = _launch_failure_message(label, "sync_playwright_exit", error)
            error = None
        if close_failure is not None:
            raise AssertionError(close_failure)


def _expected_role_map(app_root: Path, profile: Path) -> dict[Path, str]:
    profile_root = app_root / "browser-profile"
    roles = {
        app_root.absolute(): "root",
        profile_root.absolute(): "profile_root",
        profile.absolute(): "profile" if profile != profile_root else "profile_root",
        (profile / "Default").absolute(): "Default",
        (profile / "Default" / "Network").absolute(): "Default/Network",
    }
    for parts in (("Default", "Network", "Cookies"), ("Default", "Cookies")):
        base = profile.joinpath(*parts)
        for suffix in ("", "-journal", "-shm", "-wal"):
            alias = "Cookies" if not suffix else f"sidecar:Cookies{suffix}"
            roles[base.with_name(base.name + suffix).absolute()] = alias
    return roles


@contextlib.contextmanager
def _guard_trace(app_root: Path, profile: Path):
    """Wrap real guards in-scope and record only redacted refusal enums."""
    roles = _expected_role_map(app_root, profile)
    events: list[dict[str, str]] = []
    state = {"acl_rejected": False}

    orig_unalias = browser_profiles._unalias
    orig_req_dir = browser_profiles.require_private_directory
    orig_req_file = browser_profiles.require_private_file_path
    orig_verify_acl = private_storage.verify_acl_policy

    def role_for(target: str | Path) -> str:
        return roles.get(Path(target).absolute(), "other")

    def traced_unalias(path: Path) -> None:
        try:
            orig_unalias(path)
        except BrowserProfileUnsafe:
            events.append({
                "guard": "unalias",
                "role_alias": role_for(path),
                "result": "REPARSE_OR_ALIAS_REFUSED",
            })
            raise

    def traced_req_dir(path: str | Path) -> None:
        state["acl_rejected"] = False
        try:
            orig_req_dir(path)
        except PrivateStorageError:
            events.append({
                "guard": "require_private_directory",
                "role_alias": role_for(path),
                "result": (
                    "ACL_REJECTED"
                    if state["acl_rejected"]
                    else "HANDLE_OR_CONFINEMENT_REFUSED"
                ),
            })
            raise

    def traced_req_file(path: str | Path, *, expected_root: str | Path) -> None:
        state["acl_rejected"] = False
        try:
            orig_req_file(path, expected_root=expected_root)
        except PrivateStorageError:
            events.append({
                "guard": "require_private_file_path",
                "role_alias": role_for(path),
                "result": (
                    "ACL_REJECTED"
                    if state["acl_rejected"]
                    else "HANDLE_OR_CONFINEMENT_REFUSED"
                ),
            })
            raise

    def traced_verify_acl(*args, **kwargs) -> bool:
        admitted = orig_verify_acl(*args, **kwargs)
        if not admitted:
            state["acl_rejected"] = True
        return admitted

    with (
        patch.object(browser_profiles, "_unalias", traced_unalias),
        patch.object(browser_profiles, "require_private_directory", traced_req_dir),
        patch.object(browser_profiles, "require_private_file_path", traced_req_file),
        patch.object(private_storage, "verify_acl_policy", traced_verify_acl),
    ):
        yield events


def _has_cookie_database(profile: Path) -> bool:
    for parts in (("Default", "Network", "Cookies"), ("Default", "Cookies")):
        candidate = profile.joinpath(*parts)
        try:
            if candidate.is_file():
                return True
        except OSError:
            continue
    return False


@unittest.skipUnless(os.name == "nt", "Windows browser profile readmission check")
@unittest.skipUnless(
    os.environ.get("MJOBS_WINDOWS_BROWSER_READMISSION_127") == "1",
    "set MJOBS_WINDOWS_BROWSER_READMISSION_127=1 only in a coordinated Windows Chromium slot",
)
class WindowsBrowserProfileReadmissionTests(unittest.TestCase):
    def test_post_close_default_network_readmission_preserves_isolation(self):
        for label in ("default", "review"):
            with self.subTest(label=label):
                temporary = PrivateTemporaryDirectory(prefix="mjobs-win-readmission-")
                self.addCleanup(temporary.cleanup)
                app_root = Path(temporary.name) / "app"
                create_private_directory(app_root)

                with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": label}):
                    profile = browser_profile_path(app_root, initialize=True)

                expected = (
                    app_root / "browser-profile"
                    if label == "default"
                    else app_root / "browser-profile" / label
                )
                self.assertEqual(profile, expected)

                unexpected_requests = 0
                with _loopback_server() as port, _deny_only_proxy() as (proxy, proxy_port):
                    def allow_owned_loopback(route):
                        nonlocal unexpected_requests
                        request = route.request
                        parsed = urlsplit(request.url)
                        if (
                            request.method == "GET"
                            and parsed.scheme == "http"
                            and parsed.hostname == "127.0.0.1"
                            and parsed.port == port
                        ):
                            route.continue_()
                        else:
                            unexpected_requests += 1
                            route.abort()

                    args = _chromium_launch_args(origin_port=port, proxy_port=proxy_port)
                    # Launch under the owned-session contract: the session attributes
                    # and removes only the capability ACEs this launch added.
                    owned_session = begin_owned_browser_session(profile)
                    try:
                        with _chromium_persistent_context(label, profile, args) as context:
                            context.route("**/*", allow_owned_loopback)
                            page = context.new_page()
                            page.goto(
                                f"http://127.0.0.1:{port}/",
                                wait_until="domcontentloaded",
                            )
                            cookies = context.cookies()
                            self.assertTrue(
                                any(c.get("name") == "synthetic_session" for c in cookies),
                                "SYNTHETIC_COOKIE_NOT_RECORDED",
                            )
                    except BaseException:
                        owned_session.abandon()
                        raise
                    self.assertTrue(owned_session.end(), "OWNED_SESSION_END_FAILED")

                    self.assertEqual(
                        proxy.rejections.count, 0,
                        "UNEXPECTED_PROXY_REJECTION " + json.dumps({
                            "profile_role": label,
                            "rejections": proxy.rejections.count,
                            "limit": proxy.rejections.limit,
                        }, sort_keys=True),
                    )

                self.assertEqual(unexpected_requests, 0, "UNEXPECTED_BROWSER_REQUEST")
                self.assertTrue(
                    _has_cookie_database(profile),
                    "COOKIE_DATABASE_NOT_WRITTEN",
                )

                with _guard_trace(app_root, profile) as trace:
                    try:
                        with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "other-ignored"}):
                            readmitted = browser_profile_path(app_root)
                    except BrowserProfileUnsafe:
                        detail = (
                            trace[-1]
                            if trace
                            else {
                                "guard": "browser_profile_path",
                                "role_alias": "unknown",
                                "result": "BROWSER_PROFILE_UNSAFE",
                            }
                        )
                        self.fail(
                            "POST_CLOSE_READMISSION_REFUSED "
                            + json.dumps({"profile_role": label, **detail}, sort_keys=True)
                        )

                self.assertEqual(readmitted, profile)
                selection = json.loads(
                    (app_root / "browser-profile-selection.json").read_text(encoding="utf-8")
                )
                self.assertEqual(selection, {"schema_version": 1, "name": label})


if __name__ == "__main__":
    unittest.main()
