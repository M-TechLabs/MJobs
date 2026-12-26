"""Focused headless regression for the Jobs initial loading treatment.

A held initial /jobs request must show the bounded accessible loading state
without false empty results, then enter the existing loaded or empty state only
after the request resolves. Refetches keep previously loaded results visible,
and 503 failures retain the existing ErrorState retry path.
"""
from pathlib import Path
import asyncio
import json
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.browser.test_pipeline_layout_67 import _seed

ROOT = Path(__file__).resolve().parents[2]


class JobsGate:
    """Wrap the local app so one /jobs GET can be held, emptied, or failed."""

    def __init__(self, app):
        self.app = app
        self.release = threading.Event()
        self.release.set()
        self.reached = threading.Event()
        self.hold_jobs = False
        self.response = None

    async def _json(self, send, status, payload):
        body = json.dumps(payload).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http" and scope.get("method") == "GET"
                and scope.get("path") == "/jobs"):
            response = self.response
            if response is not None:
                self.response = None
            if self.hold_jobs and not self.release.is_set():
                self.reached.set()
                while not self.release.is_set():
                    await asyncio.sleep(0.02)
            if response == "empty":
                await self._json(send, 200, {
                    "jobs": [], "next_cursor": None, "has_more": False})
                return
            if response == "error":
                await self._json(send, 503, {"detail": "Synthetic local load failure"})
                return
        await self.app(scope, receive, send)


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class JobsInitialLoadingBrowserTests(unittest.TestCase):
    def test_hold_release_empty_503_retry_and_refetch_at_three_viewports(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-jobs-loading-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'loading.db').as_posix()}")
            _seed(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            gate = JobsGate(create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE"))
            server = uvicorn.Server(uvicorn.Config(
                gate, log_level="error", access_log=False,
                timeout_graceful_shutdown=2))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Jobs initial-loading API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height, theme in (
                            (320, 800, "light"), (390, 844, "dark"), (1440, 900, "light")):
                            with self.subTest(viewport=f"{width}x{height}", theme=theme):
                                self._run_viewport(
                                    browser, gate, origin, width, height, theme,
                                    external, page_errors)
                    finally:
                        browser.close()
            finally:
                gate.release.set()
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

            self.assertFalse(thread.is_alive(), "Isolated Jobs initial-loading API did not stop")
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])

    def _open_page(self, browser, origin: str, width: int, height: int, theme: str,
                   external: list[str], page_errors: list[str]):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            reduced_motion="reduce", service_workers="block")
        context.add_init_script(
            "localStorage.setItem('mjobs-profile','fixture');"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
            f"localStorage.setItem('mjobs-theme','{theme}');")

        def guard(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                return route.abort()
            route.continue_()

        context.route("**/*", guard)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        return context, page

    def _load_jobs(self, page, origin: str, width: int):
        page.goto(origin, wait_until="domcontentloaded")
        page.wait_for_selector("main")
        if width <= 780:
            page.locator(
                'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
            ).first.click()
        else:
            navigate_to_tab(page, "Jobs")

    def _assert_loading(self, page):
        wrapper = page.locator(".jobs-initial-loading")
        expect(wrapper).to_be_visible()
        expect(page.locator(".jobs-screen")).to_have_attribute("aria-busy", "true")
        self.assertEqual(page.locator(".jobs-initial-loading .skeleton-row").count(), 3)
        self.assertEqual(
            page.locator(
                '.jobs-initial-loading .skeleton-rows[role="status"][aria-label="Loading records"]'
            ).count(), 1)
        self.assertIn("Loading jobs…", wrapper.text_content() or "")
        self.assertEqual(
            wrapper.locator("h1, h2, h3, button, a").count(), 0)
        self.assertEqual(page.locator(".jobs-screen .job-card").count(), 0)
        self.assertEqual(
            page.get_by_text("No matching jobs yet.", exact=True).count(), 0)
        self.assertEqual(page.locator(".jobs-screen .error-state").count(), 0)

    def _run_viewport(self, browser, gate: JobsGate, origin: str, width: int,
                      height: int, theme: str, external: list[str],
                      page_errors: list[str]) -> None:
        # Held initial /jobs request shows bounded loading, then loaded results.
        context, page = self._open_page(
            browser, origin, width, height, theme, external, page_errors)
        try:
            gate.response = None
            gate.hold_jobs = True
            gate.release.clear()
            gate.reached.clear()
            self._load_jobs(page, origin, width)
            page.wait_for_timeout(350)
            self.assertTrue(gate.reached.wait(timeout=5))
            page.wait_for_timeout(100)
            self._assert_loading(page)
            gate.release.set()
            gate.hold_jobs = False
            expect(page.locator(".jobs-screen .job-card")).to_have_count(6)
            expect(page.locator(".jobs-initial-loading")).to_have_count(0)
            expect(page.locator(".jobs-screen")).not_to_have_attribute("aria-busy", "true")
            expect(page.locator(".jobs-screen .page-header p")).to_contain_text(
                "Showing 6 jobs on page 1")

            # A refetch keeps previously loaded results visible until it resolves.
            gate.hold_jobs = True
            gate.release.clear()
            gate.reached.clear()
            page.get_by_role("searchbox", name="Search jobs").fill("Engineer")
            page.wait_for_timeout(350)
            self.assertTrue(gate.reached.wait(timeout=5))
            page.wait_for_timeout(100)
            self.assertEqual(page.locator(".jobs-initial-loading").count(), 0)
            expect(page.locator(".jobs-screen .job-card")).to_have_count(6)
            gate.release.set()
            gate.hold_jobs = False
            expect(page.locator(".jobs-screen .job-card")).to_have_count(2)
            expect(page.locator(".jobs-screen .page-header p")).to_contain_text(
                "Showing 2 jobs on page 1")
        finally:
            gate.release.set()
            gate.hold_jobs = False
            context.close()

        # Held genuine empty response enters the existing empty state only on release.
        context, page = self._open_page(
            browser, origin, width, height, theme, external, page_errors)
        try:
            gate.response = "empty"
            gate.hold_jobs = True
            gate.release.clear()
            gate.reached.clear()
            self._load_jobs(page, origin, width)
            page.wait_for_timeout(350)
            self.assertTrue(gate.reached.wait(timeout=5))
            page.wait_for_timeout(100)
            self._assert_loading(page)
            gate.release.set()
            gate.hold_jobs = False
            expect(page.get_by_text("No matching jobs yet.", exact=True)).to_be_visible()
            expect(page.locator(".jobs-initial-loading")).to_have_count(0)
            expect(page.locator(".jobs-screen .job-card")).to_have_count(0)
            expect(page.locator(".jobs-screen .error-state")).to_have_count(0)
            expect(page.locator(".jobs-screen")).not_to_have_attribute("aria-busy", "true")
        finally:
            gate.release.set()
            gate.hold_jobs = False
            context.close()

        # Initial 503 shows existing ErrorState; Retry shows loading then results.
        context, page = self._open_page(
            browser, origin, width, height, theme, external, page_errors)
        try:
            gate.response = "error"
            gate.hold_jobs = True
            gate.release.clear()
            gate.reached.clear()
            self._load_jobs(page, origin, width)
            page.wait_for_timeout(350)
            self.assertTrue(gate.reached.wait(timeout=5))
            page.wait_for_timeout(100)
            self._assert_loading(page)
            gate.release.set()
            gate.hold_jobs = False
            error_state = page.locator(".jobs-screen .error-state")
            expect(error_state).to_be_visible()
            expect(error_state).to_contain_text("Could not load jobs")
            expect(error_state).to_contain_text("Synthetic local load failure")
            expect(page.locator(".jobs-initial-loading")).to_have_count(0)
            gate.response = None
            gate.hold_jobs = True
            gate.release.clear()
            gate.reached.clear()
            error_state.get_by_role("button", name="Retry jobs").click()
            page.wait_for_timeout(150)
            self.assertTrue(gate.reached.wait(timeout=5))
            page.wait_for_timeout(100)
            self._assert_loading(page)
            expect(page.locator(".jobs-screen .error-state")).to_have_count(0)
            gate.release.set()
            gate.hold_jobs = False
            expect(page.locator(".jobs-screen .job-card")).to_have_count(6)
            expect(page.locator(".jobs-screen .error-state")).to_have_count(0)
            expect(page.locator(".jobs-initial-loading")).to_have_count(0)
        finally:
            gate.release.set()
            gate.hold_jobs = False
            context.close()


if __name__ == "__main__":
    unittest.main()
