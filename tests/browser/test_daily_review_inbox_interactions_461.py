"""Mounted browser proof for daily review inbox interaction gaps (#461)."""
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class DailyReviewInboxInteractionBrowserTests(unittest.TestCase):
    def test_invalid_profile_is_fail_closed_and_failed_initial_load_recovers_on_retry(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-inbox-interactions-461-") as directory, \
                ExitStack() as resources:
            root = Path(directory)
            database = root / "daily-review-inbox-interactions.sqlite"
            store = Store(f"sqlite:///{database.as_posix()}")
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            resources.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True,
            )

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "Isolated daily review inbox API did not stop")

            resources.callback(stop_server)
            external_requests = []
            unexpected_writes = []
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated daily review inbox API did not start")
                time.sleep(0.02)

            with sync_playwright() as playwright, ExitStack() as browser_resources:
                browser = playwright.chromium.launch(headless=True)
                browser_resources.callback(browser.close)
                context = browser.new_context(service_workers="block", timezone_id="UTC")
                browser_resources.callback(context.close)

                def local_only(route):
                    request = route.request
                    if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                        external_requests.append((request.method, request.url))
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        unexpected_writes.append((request.method, urlsplit(request.url).path))
                        route.abort()
                        return
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.clock.install(time=datetime.now(timezone.utc))
                page_errors = []
                console_errors = []
                expected_resource_errors = (
                    "Failed to load resource: the server responded with a status of 404",
                    "Failed to load resource: the server responded with a status of 503",
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.on("console", lambda message: console_errors.append(message.text)
                        if message.type == "error" and not message.text.startswith(expected_resource_errors) else None)

                page.goto(origin, wait_until="domcontentloaded")
                inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                for invalid_profile in (" fixture ", ".."):
                    page.evaluate("value => localStorage.setItem('mjobs-profile', value)", invalid_profile)
                    page.reload(wait_until="domcontentloaded")
                    dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                    if dismiss_setup.is_visible():
                        dismiss_setup.click()
                    page.get_by_role("button", name="Review Queue", exact=False).click()
                    invalid_alert = inbox.get_by_role("alert")
                    expect(invalid_alert).to_contain_text("The selected profile is not valid for the daily inbox.")
                    expect(invalid_alert).to_contain_text("Select a valid profile to load its inbox.")
                    expect(inbox.get_by_role("article")).to_have_count(0)

                page.evaluate("() => localStorage.setItem('mjobs-profile', 'fixture')")
                failed_once = {"used": False}
                inbox_pattern = re.compile(r"/profiles/fixture/daily-review-inbox\?")

                def fail_initial_load(route):
                    if not failed_once["used"] and route.request.method == "GET":
                        failed_once["used"] = True
                        route.fulfill(status=503, content_type="application/json",
                                      body='{"detail":"Synthetic initial inbox failure."}')
                    else:
                        route.fallback()

                page.route(inbox_pattern, fail_initial_load)
                page.reload(wait_until="domcontentloaded")
                dismiss_setup = page.get_by_role("button", name="Set up later", exact=True)
                if dismiss_setup.is_visible():
                    dismiss_setup.click()
                page.get_by_role("button", name="Review Queue", exact=False).click()
                failed_inbox = page.get_by_role("region", name="Daily matched jobs inbox", exact=True)
                load_alert = failed_inbox.get_by_role("alert")
                expect(load_alert).to_contain_text("Daily matched jobs could not be loaded. Retry the request.")
                self.assertTrue(failed_once["used"])

                page.unroute(inbox_pattern, fail_initial_load)
                failed_inbox.get_by_role("button", name="Retry", exact=True).click()
                expect(failed_inbox).to_contain_text("No new matched jobs or review items in this daily window.")
                expect(failed_inbox.get_by_role("article")).to_have_count(0)

                self.assertEqual(external_requests, [])
                self.assertEqual(unexpected_writes, [])
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])

            resources.close()
