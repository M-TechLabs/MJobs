"""Headless local browser proof for all eight user-owned legal profile values."""

from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class LegalProfileLifecycleBrowserTests(unittest.TestCase):
    def test_eight_legal_profile_values_save_reload_and_withdraw(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-legal-profile-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'profiles.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = {
                **PROFILE,
                "id": "synthetic-legal-profile",
                "name": "Synthetic legal profile",
            }
            store.save_profile(profile)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, origin, root, "redis://127.0.0.1:1/0",
                             operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external_requests = []
            page_errors = []
            values = {
                "Salary expectations": "Synthetic salary range",
                "Work authorization details": "Synthetic work authorization",
                "Criminal history declaration": "Synthetic criminal-history declaration",
                "Minimum age declaration": "Synthetic minimum-age declaration",
                "Conflicts of interest disclosure": "Synthetic conflict disclosure",
                "Legal certifications": "Synthetic certification declaration",
                "Non-compete obligations": "Synthetic non-compete declaration",
            }
            keys = {
                "Salary expectations": "salary_expectations",
                "Work authorization details": "work_authorization",
                "Criminal history declaration": "criminal_history_attestation",
                "Minimum age declaration": "minimum_age_attestation",
                "Conflicts of interest disclosure": "conflict_of_interest_disclosure",
                "Legal certifications": "legal_certifications",
                "Non-compete obligations": "non_compete_obligations",
            }
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated profile API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    selector = page.get_by_label("Active profile", exact=True)
                    expect(selector.locator("option", has_text=profile["name"])).to_have_count(1)
                    selector.select_option(profile["id"])
                    navigate_to_tab(page, "Profile")

                    for label, value in values.items():
                        field = page.get_by_label(label, exact=True)
                        expect(field).to_have_value("")
                        field.fill(value)
                    page.get_by_label("Sponsorship needs", exact=True).select_option("REQUIRED")

                    # Save through the connected UI/API path, then verify the durable readback.
                    with page.expect_response(lambda response: response.request.method == "PUT"
                                              and response.url == origin + "/profiles") as saved_response:
                        with page.expect_response(lambda response: response.request.method == "GET"
                                                  and response.url == origin + "/profiles/"
                                                  + profile["id"]) as readback_response:
                            page.get_by_role("button", name="Save profile", exact=True).click()
                    self.assertEqual(saved_response.value.status, 200)
                    self.assertEqual(readback_response.value.status, 200)
                    saved = store.profile(profile["id"])["preferences"]
                    for label, value in values.items():
                        self.assertEqual(saved[keys[label]], value)
                    self.assertEqual(saved["sponsorship_needs"], "REQUIRED")

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Profile")
                    for label, value in values.items():
                        expect(page.get_by_label(label, exact=True)).to_have_value(value)
                    expect(page.get_by_label("Sponsorship needs", exact=True)).to_have_value("REQUIRED")

                    for label in values:
                        page.get_by_label(label, exact=True).fill("")
                    page.get_by_label("Sponsorship needs", exact=True).select_option("NOT_SPECIFIED")
                    with page.expect_response(lambda response: response.request.method == "PUT"
                                              and response.url == origin + "/profiles") as withdrawn_response:
                        with page.expect_response(lambda response: response.request.method == "GET"
                                                  and response.url == origin + "/profiles/"
                                                  + profile["id"]) as withdrawn_readback:
                            page.get_by_role("button", name="Save profile", exact=True).click()
                    self.assertEqual(withdrawn_response.value.status, 200)
                    self.assertEqual(withdrawn_readback.value.status, 200)
                    withdrawn = store.profile(profile["id"])["preferences"]
                    for key in keys.values():
                        self.assertEqual(withdrawn[key], "")
                    self.assertEqual(withdrawn["sponsorship_needs"], "NOT_SPECIFIED")

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Profile")
                    for label in values:
                        expect(page.get_by_label(label, exact=True)).to_have_value("")
                    expect(page.get_by_label("Sponsorship needs", exact=True)).to_have_value("NOT_SPECIFIED")
                    self.assertEqual(external_requests, [])
                    self.assertEqual(page_errors, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
