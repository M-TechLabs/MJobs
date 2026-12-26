"""Real UI/API source enrollment; no provider network calls or personal data."""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source
from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web first")
class SourceEnrollmentBrowserTests(unittest.TestCase):
    def test_aggregator_enrollment_reload_and_toggle_preserve_provider(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-source-enrollment-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external = []
            browser = context = None
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Controlled API startup failed")
                    time.sleep(.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    page.get_by_label("Source provider", exact=True).select_option("remotive")
                    expect(page.get_by_label("Board token", exact=True)).to_be_hidden()
                    with page.expect_response(lambda r: urlsplit(r.url).path == "/sources" and r.request.method == "PUT") as saved:
                        page.locator("#add-source").get_by_role("button", name="Add source", exact=True).click()
                    self.assertEqual(saved.value.status, 200)
                    rows = page.request.get(origin + "/sources").json()["sources"]
                    self.assertEqual([(r["provider"], r["tenant"]) for r in rows], [("remotive", "default")])
                    source_id = rows[0]["id"]
                    self.assertIsNone(rows[0]["collection_snapshot"])
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    page.locator(".sources-health-details > summary").click()
                    table = page.get_by_role("table", name="Global Sources health table")
                    global_row = table.get_by_role("row").filter(has_text=rows[0]["name"])
                    expect(global_row.get_by_role("cell").nth(7)).to_have_text("Not recorded")
                    expect(global_row.get_by_role("cell").nth(8)).to_have_text("Not recorded")
                    expect(global_row.get_by_role("cell").nth(10)).to_have_text("Not recorded")

                    # Run the normal collector against an exact local transport;
                    # the URL remains Remotive's documented endpoint but no
                    # provider connection is made.
                    raw = deepcopy(RAW_REMOTIVE_PAYLOAD["jobs"][0])
                    def fake_remotive(request):
                        self.assertEqual(request.method, "GET")
                        self.assertEqual(str(request.url), "https://remotive.com/api/remote-jobs")
                        return httpx.Response(200, json={"jobs": [raw, deepcopy(raw)]})

                    collect_source(
                        store, source_id, "fixture",
                        transport=httpx.MockTransport(fake_remotive),
                    )
                    from services.discovery.search_profiles import save_search_profile
                    save_search_profile(store, {
                        "id": "source-enrollment-schedule", "profile_id": "fixture",
                        "name": "Source enrollment schedule", "enabled": True,
                        "include_titles": ["Engineer"], "remote": "ANY",
                        "employment_types": [], "source_ids": [source_id],
                    })
                    measured = next(row for row in page.request.get(
                        origin + "/sources").json()["sources"] if row["id"] == source_id)
                    self.assertEqual(measured["source_policy_schedule"]["state"], "ELIGIBLE_AFTER")
                    self.assertIsInstance(measured["source_policy_schedule"]["eligible_after"], str)
                    self.assertEqual((measured["collection_snapshot"]["new_postings"],
                                      measured["collection_snapshot"]["duplicates"]), (1, 1))
                    measured_duration = measured["collection_snapshot"]["duration_ms"]
                    self.assertIs(type(measured_duration), int)
                    self.assertGreaterEqual(measured_duration, 0)
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    page.locator(".sources-health-details > summary").click()
                    table = page.get_by_role("table", name="Global Sources health table")
                    global_row = table.get_by_role("row").filter(has_text=rows[0]["name"])
                    expect(global_row.get_by_role("cell").nth(7)).to_have_text("1")
                    expect(global_row.get_by_role("cell").nth(8)).to_have_text("1")
                    expect(global_row.get_by_role("cell").nth(10)).to_have_text(f"{measured_duration} ms")
                    next_cell = global_row.get_by_role("cell").nth(11)
                    self.assertTrue(next_cell.inner_text().startswith("Eligible after "), next_cell.inner_text())
                    panel = page.locator("section.panel").filter(has=page.get_by_role("heading", name=rows[0]["name"], exact=True))
                    with page.expect_response(lambda r: urlsplit(r.url).path == "/sources" and r.request.method == "PUT"):
                        panel.get_by_role("button", name="Disable", exact=True).click()
                    rows = page.request.get(origin + "/sources").json()["sources"]
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0]["provider"], "remotive")
                    self.assertFalse(rows[0]["enabled"])
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
