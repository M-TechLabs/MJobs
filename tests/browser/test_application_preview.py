"""Browser acceptance for a durable, read-only application review screen."""
from pathlib import Path
import copy
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import delete

from apps.api.main import ApplicationAnswerItem, create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from packages.persistence import models as m
from services.company_discovery.domains import confirm_company_name
from services.discovery.pipeline import discover
from services.documents.answers import export_answers
from services.documents.generate import prepare
from services.applications.preflight import persist_preflight
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationPreviewBrowserTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-application-preview-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'preview.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        with fixture_server() as fixture:
            discover(self.store, fixture, "fixture")
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        confirm_company_name(
            self.store, self.job["company_id"], self.job["company"],
            profile_id="fixture", job_id=self.job["id"],
        )
        self.application_id = prepare(self.store, self.job["id"], "fixture", self.root)
        export_answers(self.store, self.application_id, self.root, [ApplicationAnswerItem(**{
            "question": "Describe a fictional project.",
            "text": "I built a small synthetic Python project.",
            "reviewed": True,
        })])

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _open(self):
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         operation_mode="FIXTURE")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Isolated application preview API did not start")
            time.sleep(0.02)
        return origin, sock, server, thread

    def _open_review_page(self, browser, origin, methods, outside, errors):
        """Open the review screen through one owned-loopback, read-only guard.

        Both preview scenarios share this context policy: every request is
        recorded, anything outside the isolated local origin is aborted, and
        page errors are collected so a readback cannot silently reach the
        network or script an automation step.
        """
        context = browser.new_context()
        context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

        def local_only(route):
            methods.append((route.request.method, route.request.url))
            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                outside.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        page.get_by_role("navigation", name="Main navigation").get_by_role(
            "button", name="Applications", exact=False).click()
        page.get_by_role("region", name="Not tracked").get_by_role(
            "button", name=self.job["title"], exact=False).click()
        return page

    def test_selected_application_preview_survives_reload_without_starting_automation(self):
        stored_application = self.store.application(self.application_id)
        persist_preflight(self.store, self.application_id, {
            "result": "PASS", "reason": None, "observed_at": "2026-10-08T10:30:00Z",
            "profile_version": stored_application["profile_version"],
            "document_version": stored_application["document_version"],
            "route_id": stored_application["route_id"], "provider": "mock-ats",
            "tenant": "example", "requisition": "B", "metadata_fingerprint": "b" * 64,
            "mappings": [], "missing": [],
        })
        before = self.store.application(self.application_id)
        before_documents = self.store.count("documents")
        before_attempts = self.store.count("application_attempts")
        origin, sock, server, thread = self._open()
        methods, outside, errors = [], [], []
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = self._open_review_page(browser, origin, methods, outside, errors)

                review = page.get_by_role("region", name="Application review", exact=True)
                expect(review).to_contain_text(self.job["title"])
                expect(review).to_contain_text("Example Systems Inc.")
                expect(review).to_contain_text("Route")
                expect(review).to_contain_text("mock-ats · example · DEFAULT · PLANNED")
                expect(review).to_contain_text("Resume")
                expect(review).to_contain_text("Saved version 1 · 2 source facts · files docx, pdf, txt")
                expect(review).to_contain_text("Cover letter")
                expect(review).to_contain_text("Validated saved preview · version 1")
                expect(review).to_contain_text("Application for Data Engineer at Example Systems Inc.")
                expect(review).to_contain_text("Reviewed export version 1")
                expect(review).to_contain_text("I built a small synthetic Python project.")
                expect(review).to_contain_text("Outstanding issues")
                expect(review).to_contain_text("Automation confidence")
                # Current, agreeing, validated review inputs read as reviewed-input
                # evidence; no calibrated score is produced and submission stays OFF.
                expect(review).to_contain_text("COMPLETE — reviewed-input evidence, not a calibrated score.")
                expect(review).to_contain_text("Question preflight: PASS (current)")
                expect(review).to_contain_text(
                    "No calibrated automation-confidence score is produced or saved; "
                    "this is reviewed-input evidence only. External submission remains OFF.")
                expect(page.get_by_role("region", name="ATS question preflight")).to_contain_text("PASS")
                issues = review.get_by_role("list", name="Outstanding application issues")
                expect(issues).to_contain_text(
                    "No blockers were returned by the saved application and document records.")
                expect(issues).not_to_contain_text("Required employer questions")
                expect(issues).not_to_contain_text("supported preflight evidence")

                page.reload(wait_until="domcontentloaded")
                review = page.get_by_role("region", name="Application review", exact=True)
                expect(review).to_contain_text(self.job["title"])
                expect(review).to_contain_text("Example Systems Inc.")
                expect(review).to_contain_text("mock-ats · example · DEFAULT · PLANNED")
                expect(review).to_contain_text("Saved version 1 · 2 source facts · files docx, pdf, txt")
                expect(review).to_contain_text("Application for Data Engineer at Example Systems Inc.")
                expect(review).to_contain_text("Reviewed export version 1")
                expect(review).to_contain_text("I built a small synthetic Python project.")
                expect(review).to_contain_text("Automation confidence")
                expect(review).to_contain_text("COMPLETE — reviewed-input evidence, not a calibrated score.")
                expect(review).to_contain_text("Question preflight: PASS (current)")
                expect(review).to_contain_text(
                    "No calibrated automation-confidence score is produced or saved; "
                    "this is reviewed-input evidence only. External submission remains OFF.")
                expect(page.get_by_role("region", name="ATS question preflight")).to_contain_text("PASS")
                expect(review.get_by_role("list", name="Outstanding application issues")).not_to_contain_text("supported preflight evidence")
                expect(page.get_by_role("button", name="Run dry-run")).to_have_count(1)
                self.assertTrue(methods, "the request guard observed no traffic")
                self.assertTrue(all(method == "GET" for method, _ in methods), methods)
                self.assertEqual(outside, [])
                self.assertEqual(errors, [])
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
        self.assertTrue(thread.is_alive() is False)
        self.assertEqual(self.store.application(self.application_id), before)
        self.assertEqual(self.store.count("documents"), before_documents)
        self.assertEqual(self.store.count("application_attempts"), before_attempts)

    def test_missing_cover_letter_stays_unknown_and_is_shown_as_a_blocker(self):
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.documents).where(
                m.documents.c.application_id == self.application_id,
                m.documents.c.kind == "cover-letter"))
            connection.execute(delete(m.application_route_choices).where(
                m.application_route_choices.c.application_id == self.application_id))
        before = self.store.application(self.application_id)
        before_documents = self.store.count("documents")
        before_attempts = self.store.count("application_attempts")
        before_choices = self.store.count("application_route_choices")
        origin, sock, server, thread = self._open()
        methods, outside, errors = [], [], []
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = self._open_review_page(browser, origin, methods, outside, errors)
                review = page.get_by_role("region", name="Application review", exact=True)
                expect(review).to_contain_text("UNKNOWN — no validated cover-letter preview is available.")
                expect(review).to_contain_text("UNKNOWN — no saved route choice is available.")
                expect(review).to_contain_text("Cover letter is missing")
                expect(review).to_contain_text("Selected application route: UNKNOWN.")
                # Missing letter and route are absent evidence, so confidence stays
                # UNKNOWN rather than a confirmed failure, and preflight is absent.
                expect(review).to_contain_text("UNKNOWN — reviewed-input evidence, not a calibrated score.")
                expect(review).to_contain_text("Question preflight: NOT RECORDED")
                expect(review).to_contain_text("COVER_LETTER_ABSENT")
                expect(review).to_contain_text("ROUTE_CHOICE_ABSENT")
                expect(review).to_contain_text("External submission remains OFF.")
                # Saved resume and reviewed answers remain readable and are not
                # reported as blockers just because the letter and route are unknown.
                expect(review).to_contain_text("Saved version 1 · 2 source facts · files docx, pdf, txt")
                expect(review).to_contain_text("Reviewed export version 1")
                expect(review).to_contain_text("I built a small synthetic Python project.")
                issues = review.get_by_role("list", name="Outstanding application issues")
                expect(issues).not_to_contain_text("Resume is missing from this application.")
                expect(issues).not_to_contain_text(
                    "No blockers were returned by the saved application and document records.")
                self.assertTrue(methods, "the request guard observed no traffic")
                self.assertTrue(all(method == "GET" for method, _ in methods), methods)
                self.assertEqual(outside, [])
                self.assertEqual(errors, [])
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.store.application(self.application_id), before)
        self.assertEqual(self.store.count("documents"), before_documents)
        self.assertEqual(self.store.count("application_attempts"), before_attempts)
        self.assertEqual(self.store.count("application_route_choices"), before_choices)


if __name__ == "__main__":
    unittest.main()
