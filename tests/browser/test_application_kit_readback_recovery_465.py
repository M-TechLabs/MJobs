"""Headless ordinary application view: saved-kit readback failure and retry."""
import json
import re
import threading
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from tests.browser import test_application_kit_prepare_recovery_465 as fixture


class KitReadbackRecovery465BrowserTests(fixture.ApplicationKitPrepareRecovery465BrowserTests):
    test_prepare_failures_show_fixed_alert_preserve_review_only_and_retry = None

    def test_saved_kit_readback_failure_retry_recovers_existing_version(self):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(target=run_owned_browser_server, args=(server,),
                                  kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated API did not start")
                time.sleep(0.02)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(accept_downloads=True)
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture');")
                    failed = {"next": False, "count": 0}
                    external = []
                    latest = (f"/profiles/{fixture.PROFILE_ID}/applications/"
                              f"{fixture.APPLICATION_ID}/application-kit-manifests/latest")
                    def route_request(route):
                        parsed = urlsplit(route.request.url)
                        if parsed.scheme in {"blob", "data"}:
                            route.continue_()
                        elif parsed.netloc != urlsplit(origin).netloc:
                            external.append(parsed.netloc)
                            route.abort()
                        elif parsed.path == latest and failed["next"]:
                            failed["next"] = False
                            failed["count"] += 1
                            route.fulfill(status=503, content_type="application/json",
                                          body=json.dumps({"detail": "PRIVATE_SYNTHETIC_ERROR"}))
                        else:
                            route.continue_()
                    context.route("**/*", route_request)
                    page = context.new_page()
                    region = self._open_application(page, origin)
                    region.get_by_role("button", name="Prepare kit for review").click()
                    expect(region.get_by_role("status")).to_contain_text("Saved kit version 1")
                    self.assertEqual(len(self._kit_rows()), 1)
                    failed["next"] = True
                    region = self._open_application(page, origin)
                    expect(region.get_by_role("alert")).to_have_text(
                        "The saved application kit could not be loaded. Try again.")
                    self.assertNotIn("PRIVATE_SYNTHETIC_ERROR", page.content())
                    expect(region.get_by_role("button", name="Download kit manifest")).to_have_count(0)
                    region.get_by_role("button", name="Retry loading saved kit").click()
                    expect(region.get_by_role("status")).to_contain_text("Saved kit version 1")
                    expect(region.get_by_role("alert")).to_have_count(0)
                    self.assertEqual(json.loads(self._download_manifest(page, region))["application_id"], fixture.APPLICATION_ID)
                    self.assertEqual(len(self._kit_rows()), 1)
                    self.assertEqual(failed["count"], 1)
                    self.assertEqual(external, [])
                    self.assertEqual(region.get_by_role("button", name=re.compile("submit|send|apply", re.I)).count(), 0)
                    context.close()
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
