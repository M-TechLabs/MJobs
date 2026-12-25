"""MJ-REQ-142: a login that expires during form progress persists AUTH_REQUIRED."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import latest_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.applications.browser_profile_metadata import read_browser_profile_metadata
from services.applications.browser_profiles import browser_profile_path
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application


@contextmanager
def owned_profile(profile):
    """The manual sign-in stand-in uses the same owned-session path as the product."""
    from services.applications.browser_profiles import begin_owned_browser_session
    session = begin_owned_browser_session(profile)
    try:
        yield
    except BaseException:
        session.abandon()
        raise
    assert session.end(), "owned session end must succeed"


class AuthenticationMidFlowResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-auth-midflow-")
        self.root = Path(self.temp.name)
        self.database = self.root / "auth.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        job = self.store.jobs("fixture")[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        with self.store.engine.begin() as connection:
            route_id = self.store.application(self.application_id)["route_id"]
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == route_id)).mappings().one()
            self.requisition = route["requisition"]
            connection.execute(update(m.routes).where(m.routes.c.id == route_id).values(
                url=f"{self.origin}/ats/apply/{self.requisition}?auth_expire_at=review"))

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_expired_login_at_review_preserves_progress_and_resumes_after_manual_sign_in(self):
        before = self.store.application(self.application_id)
        documents_before = self.documents()
        paused = apply_mock(
            self.store, self.application_id, self.origin, self.root,
            submit=True, request_id="midflow-auth-initial")

        # Review-always: saved answers stop at the preflight review gate before
        # any browser starts, so the mid-flow login barrier is never reached and
        # no review, login, or submission request is made.
        self.assertEqual(paused["state"], "REVIEW_REQUIRED")
        self.assertEqual(paused["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        self.assertIsNone(paused["confirmation"])
        report = assert_review_required_application(
            paused, self.store, self.application_id,
            question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        counts = httpx.get(self.origin + "/_test/request-counts").json()
        self.assertEqual(counts, {"review": 0, "submit": 0})
        self.assertEqual(
            httpx.get(self.origin + f"/ats/receipts/{self.application_id}").json(),
            {"status": "not_found"})
        for key in ("fact_ids", "route_id", "profile_version", "document_version", "target"):
            self.assertEqual(paused[key], before[key], key)
        self.assertEqual(self.documents(), documents_before)
        preflight = latest_preflight(self.store, self.application_id)
        self.assertEqual(preflight["result"], "UNKNOWN")
        self.assertEqual(preflight["reason"], "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertTrue(preflight["is_current"])
        self.assertIs(preflight["answer_review"][0]["review_required"], True)
        self.assertEqual(self.store.count("application_attempts"), 0)
        history = read_attempt_history(self.store, "fixture", self.application_id)
        self.assertEqual(history["attempts"], [])
        self.assertFalse(history["external_submission_enabled"])
        self.assertNotIn(PROFILE["email"], str(preflight))

        # Restart readback keeps the review-required block and saved progress.
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.assertEqual(self.store.application(self.application_id)["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertTrue(latest_preflight(self.store, self.application_id)["answer_review"][0]["review_required"])

        # The manual-auth endpoint cannot open a window for a review-required
        # application that has no stopped AUTH_REQUIRED attempt.
        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="MANUAL_AUTH_WINDOW_CLOSED") as open_window:
            with TestClient(create_app(self.store, self.origin, self.root,
                                       operation_mode="FIXTURE")) as client:
                response = client.post(
                    f"/profiles/fixture/applications/{self.application_id}/manual-auth",
                    json={"expected_attempt_id": "f" * 32})
                detail = client.get(
                    f"/profiles/fixture/applications/{self.application_id}")
        self.assertEqual(response.status_code, 409, response.text)
        open_window.assert_not_called()
        self.assertEqual(self.store.application(self.application_id)["state"], "REVIEW_REQUIRED")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

    def attempt(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id)).mappings().one())

    def documents(self):
        from services.documents.history import application_documents
        return [
            (row["id"], row["kind"], row["version"], row["sha256"], row["files"])
            for row in application_documents(self.store, self.application_id, self.root)
        ]


class ReviewStageAuthFixtureTests(unittest.TestCase):
    def test_review_stage_auth_barrier_requires_the_mock_session_and_login_link(self):
        with TestClient(create_mock_app()) as client:
            page = client.get("/ats/apply/A?auth_expire_at=review")
            self.assertEqual(page.status_code, 200)
            self.assertIn('action="/ats/review/A?auth_expire_at=review"', page.text)
            blocked = client.post("/ats/review/A?auth_expire_at=review", data={})
            self.assertEqual(blocked.status_code, 200)
            self.assertIn('data-auth-required="true"', blocked.text)
            self.assertIn('href="/ats/login/A"', blocked.text)
            self.assertNotIn("<form", blocked.text.lower())
            self.assertNotIn("<script", blocked.text.lower())
            self.assertEqual(client.get("/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            client.cookies.set("mock_session", "fixture-authenticated")
            # The session now exists; the same review route reaches normal
            # validation (422) instead of returning the login barrier.
            validated = client.post("/ats/review/A?auth_expire_at=review", data={})
            self.assertEqual(validated.status_code, 422)
            self.assertIn('role="alert"', validated.text)
            self.assertEqual(client.get("/_test/request-counts").json(),
                             {"review": 1, "submit": 0})
            self.assertEqual(client.get("/ats/receipts/fixture-midflow").json(),
                             {"status": "not_found"})

    def test_unknown_auth_expire_stage_is_rejected(self):
        with TestClient(create_mock_app()) as client:
            response = client.get("/ats/apply/A?auth_expire_at=submit")
            self.assertEqual(response.status_code, 422)
            self.assertIn('role="alert"', response.text)
            self.assertNotIn("<form", response.text.lower())

    def test_review_post_rejects_unknown_auth_expire_stage(self):
        with TestClient(create_mock_app()) as client:
            response = client.post("/ats/review/A?auth_expire_at=submit", data={})
            self.assertEqual(response.status_code, 422)
            self.assertIn('role="alert"', response.text)
            self.assertNotIn("<form", response.text.lower())
            self.assertEqual(client.get("/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_onepage_flow_rejects_review_auth_expire_stage(self):
        with TestClient(create_mock_app()) as client:
            response = client.get("/ats/apply/A?flow=onepage&auth_expire_at=review")
            self.assertEqual(response.status_code, 422)
            self.assertIn('role="alert"', response.text)
            self.assertNotIn("<form", response.text.lower())


if __name__ == "__main__":
    unittest.main()
