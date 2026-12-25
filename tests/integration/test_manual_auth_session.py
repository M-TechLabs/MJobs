"""Review-required mock applications never open a manual sign-in window."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class ManualAuthSessionApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-manual-auth-api-")
        self.root = Path(self.directory.name)
        self.database = self.root / "manual-auth.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile"})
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
            connection.execute(update(m.routes).where(m.routes.c.id == route_id).values(
                url=f"{self.origin}/ats/apply/{route['requisition']}?auth_expired=true"))
        self.paused = apply_mock(self.store, self.application_id, self.origin, self.root,
                                 submit=True)
        assert_review_required_application(
            self.paused, self.store, self.application_id,
            question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.client = TestClient(create_app(self.store, self.origin, self.root,
                                            operation_mode="FIXTURE"))
        self.url = (f"/profiles/fixture/applications/{self.application_id}"
                    "/manual-auth")

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def bound_manual_auth_body(self):
        return {"expected_attempt_id": "0" * 32}

    def test_manual_auth_request_must_bind_stopped_attempt_before_opening_window(self):
        before = self.store.application(self.application_id)
        before_attempts = self.store.count("application_attempts")
        before_operations = self.store.count(m.operations.name)
        with patch("apps.api.manual_auth.open_mock_authentication") as open_window:
            missing = self.client.post(self.url, json={})
            mismatched = self.client.post(self.url, json={"expected_attempt_id": "0" * 32})
        self.assertEqual(missing.status_code, 422, missing.text)
        self.assertEqual(mismatched.status_code, 409, mismatched.text)
        open_window.assert_not_called()
        self.assertEqual(self.store.count(m.operations.name), before_operations)
        self.assertEqual(self.store.count("application_attempts"), before_attempts)
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "REVIEW_REQUIRED")
        self.assertEqual(self.store.application(self.application_id)["trace"], before["trace"])

    def test_user_started_sign_in_opens_same_attempt_profile_without_retry_or_submission(self):
        before = self.store.application(self.application_id)
        before_attempts = self.store.count("application_attempts")
        with patch("apps.api.manual_auth.open_mock_authentication") as open_window:
            response = self.client.post(self.url, json=self.bound_manual_auth_body())

        # Review-always: no AUTH_REQUIRED attempt exists because preflight stops
        # the run first, so manual auth is refused without opening any window.
        self.assertEqual(response.status_code, 409, response.text)
        open_window.assert_not_called()
        self.assertEqual(self.store.count("application_attempts"), before_attempts)
        after = self.store.application(self.application_id)
        self.assertEqual(after["state"], "REVIEW_REQUIRED")
        self.assertEqual(after["trace"], before["trace"])
        self.assertIsNone(after["confirmation"])
        self.assertNotIn("mock_session", json.dumps(response.json()))
        self.assertNotIn("fixture-password", response.text)
        self.assertNotIn("set-cookie", {key.lower() for key in response.headers})
        counts = __import__("httpx").get(self.origin + "/_test/request-counts").json()
        self.assertEqual(counts, {"review": 0, "submit": 0})

    def test_unsupported_runtime_and_other_profile_fail_closed_without_opening_session(self):
        personal_store = Store(f"sqlite:///{(self.root / 'personal.db').as_posix()}")
        personal_store.migrate()
        personal_store.bind_workspace_mode("PERSONAL")
        personal = TestClient(create_app(personal_store, self.origin, self.root,
                                         operation_mode="PERSONAL"))
        try:
            with patch("apps.api.manual_auth.open_mock_authentication") as open_window:
                unsupported = personal.post(self.url, json=self.bound_manual_auth_body())
                foreign = self.client.post(
                    f"/profiles/other/applications/{self.application_id}/manual-auth", json=self.bound_manual_auth_body())
            self.assertEqual(unsupported.status_code, 409, unsupported.text)
            self.assertEqual(foreign.status_code, 404, foreign.text)
            open_window.assert_not_called()
        finally:
            personal.close()
            personal_store.engine.dispose()

    def test_unsupported_headed_browser_runtime_fails_closed_without_attempt_or_submission(self):
        before_attempts = self.store.count("application_attempts")
        with patch("apps.api.manual_auth.open_mock_authentication",
                   return_value="OPEN_UNAVAILABLE") as open_window:
            response = self.client.post(self.url, json=self.bound_manual_auth_body())

        self.assertEqual(response.status_code, 409, response.text)
        open_window.assert_not_called()
        self.assertEqual(self.store.application(self.application_id)["state"],
                         "REVIEW_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), before_attempts)
        self.assertNotIn("mock_session", response.text)
        counts = __import__("httpx").get(self.origin + "/_test/request-counts").json()
        self.assertEqual(counts, {"review": 0, "submit": 0})

    def test_browser_callback_exposes_original_api_deadline(self):
        observed = []
        def open_window(**kwargs):
            observed.append(kwargs)
            return 'MANUAL_AUTH_WINDOW_CLOSED'
        with patch('apps.api.manual_auth.open_mock_authentication', side_effect=open_window):
            response = self.client.post(self.url, json=self.bound_manual_auth_body())
        self.assertEqual(observed, [])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.store.application(self.application_id)['state'], 'REVIEW_REQUIRED')

    def test_cancellation_query_time_is_subtracted_from_browser_budget(self):
        observed = []
        def open_window(**kwargs):
            observed.append(kwargs)
            return 'MANUAL_AUTH_WINDOW_CLOSED'
        with patch('apps.api.manual_auth.open_mock_authentication', side_effect=open_window):
            response = self.client.post(self.url, json=self.bound_manual_auth_body())
        self.assertEqual(observed, [])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.store.application(self.application_id)['state'], 'REVIEW_REQUIRED')
