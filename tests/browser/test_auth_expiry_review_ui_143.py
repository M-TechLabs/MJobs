"""A review-stage fixture login expiry remains visible through the normal UI.

Refs #143. This uses a headless browser and a fictional local ATS only.
"""
import os
import subprocess
import sys
from unittest.mock import patch

from playwright.sync_api import expect
from sqlalchemy import select

from packages.persistence import models as m
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.browser.test_mock_run_controls import MockRunBrowserHarness, ROOT
from tests.integration.verified_company_fixture import verify_discovered_jobs


class AuthExpiryReviewUi143Tests(MockRunBrowserHarness):
    def seed_workflow(self):
        discover(self.store, self.fixture, "fixture")
        verify_discovered_jobs(self.store)
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)
        with self.store.engine.begin() as connection:
            route_id = self.store.application(self.app_id)["route_id"]
            route = connection.execute(select(m.routes).where(m.routes.c.id == route_id)).mappings().one()
            connection.execute(m.routes.update().where(m.routes.c.id == route_id).values(
                url=f"{self.fixture}/ats/apply/{route['requisition']}?auth_expire_at=review"))
        record_mock_slot_reviews(self.store, self.app_id, self.fixture)

    def test_review_expiry_is_durable_and_does_not_resume_or_submit_on_reload(self):
        self.panel.get_by_label("I approve one fictional mock submission").check()
        with self.page.expect_response(lambda response: response.request.method == "POST"
                                       and response.url.endswith("/mock-run")) as admission:
            self.panel.get_by_role("button", name="Submit to local mock", exact=True).click()
        self.assertEqual(admission.value.status, 202)
        operation_id = admission.value.json()["operation_id"]
        self.run_worker(operation_id, expected_status="BLOCKED", refresh_panel=False)

        history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["state"], "AUTH_REQUIRED")
        self.assertIn("UPLOAD_RESUME:COMPLETED", history[0]["steps"])
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})

        self.open_application(run_controls=False)
        expect(self.page.get_by_role("status", name="Application state", exact=True)).to_have_text("AUTH_REQUIRED")
        auth = self.page.get_by_role("region", name="Manual MOCK authentication", exact=True)
        expect(auth).to_be_visible()
        expect(auth).to_contain_text("does not automatically rerun")
        expect(auth.get_by_role("button", name="Open MOCK sign-in", exact=True)).to_be_enabled()
        expect(auth.get_by_role("button", name="Rerun MOCK application", exact=True)).to_be_enabled()
        self.open_application(run_controls=False)
        expect(auth).to_be_visible()
        self.assertEqual(read_attempt_history(self.store, "fixture", self.app_id)["attempts"], history)
        self.assertEqual(len(self.operations()), 1)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertFalse(self.external)

        def headless_fixture_sign_in(*args, **kwargs):
            self.assertEqual(kwargs["application_id"], self.app_id)
            self.assertEqual(kwargs["mock_origin"], self.fixture)
            profile = (self.root / self.app_id / "browser-profile").resolve()
            self.assertTrue(profile.is_relative_to(self.root.resolve()))
            # Replace only the interactive window; preserve the owned profile
            # and use the fixture's ordinary sign-in form in headless Chromium.
            code = '''from pathlib import Path
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from services.applications.browser_profiles import begin_owned_browser_session
profile = Path(sys.argv[1])
session = begin_owned_browser_session(profile)
context = None
try:
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(str(profile), headless=True, args=["--disable-gpu"])
        allowed = urlsplit(sys.argv[2]).netloc
        context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == allowed else route.abort())
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(sys.argv[2])
        page.get_by_label("Fixture username", exact=True).fill("synthetic-fixture-user")
        page.get_by_label("Fixture password", exact=True).fill("synthetic-fixture-only-password")
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.wait_for_url("**/ats/apply/**")
        context.close()
        context = None
    if not session.end():
        raise RuntimeError("OWNED_SESSION_END_FAILED")
except BaseException:
    if context is not None:
        context.close()
    session.abandon()
    raise
'''
            login = f"{self.fixture}/ats/login/{self.job['requisition']}"
            child = subprocess.run(
                [sys.executable, "-c", code, str(profile), login], cwd=ROOT,
                env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True,
                text=True, timeout=60)
            self.assertEqual(child.returncode, 0, child.stderr[-1500:])
            return "MANUAL_AUTH_WINDOW_CLOSED"

        with patch("apps.api.manual_auth.open_mock_authentication", side_effect=headless_fixture_sign_in) as opened:
            with self.page.expect_response(lambda response: response.url.endswith("/manual-auth")) as signed_in:
                auth.get_by_role("button", name="Open MOCK sign-in", exact=True).click()
            self.assertEqual(signed_in.value.status, 200)
            opened.assert_called_once()
        self.assertEqual(self.store.application(self.app_id)["state"], "AUTH_REQUIRED")
        self.assertEqual(len(self.operations()), 1)
        self.assertEqual(read_attempt_history(self.store, "fixture", self.app_id)["attempts"], history)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})

        with self.page.expect_response(lambda response: response.request.method == "POST"
                                       and response.url.endswith("/mock-run")) as resumed:
            auth.get_by_role("button", name="Rerun MOCK application", exact=True).click()
        self.assertEqual(resumed.value.status, 202)
        new_operation = resumed.value.json()["operation_id"]
        self.assertNotEqual(new_operation, operation_id)
        self.assertIs(self.posts[-1]["submit"], False)
        self.run_worker(new_operation, refresh_panel=False)
        self.assertEqual(self.store.application(self.app_id)["state"], "DRY_RUN_COMPLETE")
        final_history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        self.assertEqual(len(final_history), 2)
        self.assertEqual(next(row for row in final_history
                              if row["attempt_id"] == history[0]["attempt_id"]), history[0])
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})
        self.open_application()
        expect(self.panel).to_contain_text("COMPLETED")
        self.assertEqual(len(self.posts), 2)
        self.assertFalse(self.external)
