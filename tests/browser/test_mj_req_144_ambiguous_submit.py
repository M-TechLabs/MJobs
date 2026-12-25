"""MJ-REQ-144: a lost mock Submit acknowledgement never authorizes retry."""
from pathlib import Path
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.confirmation_recovery import reconcile_confirmation
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application


class AmbiguousSubmitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mjreq-144-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.route_id = self.store.application(self.application_id)["route_id"]

    def tearDown(self):
        self.store.engine.dispose()
        self.fixture.__exit__(None, None, None)
        self.temp.cleanup()

    def _attempts(self, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id)).mappings())

    def test_submit_acknowledgement_loss_is_durable_and_recovered_read_only(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app
        request_id = "mjreq144-fixture-run"
        browser_session = FixtureMockBrowserSession(
            operation_id=request_id,
            application_id=self.application_id,
            profile_id="fixture",
            origin=self.origin,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("Review-blocked submit opened a browser")):
            result = apply_mock(
                self.store, self.application_id, self.origin, self.root,
                submit=True, request_id=request_id,
                fixture_browser_session=browser_session)
        report = assert_review_required_application(
            result, self.store, self.application_id, question_id="country",
            reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(result["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        self.assertIsNone(result["confirmation"])
        self.assertEqual(httpx.get(
            self.origin + "/_test/request-counts", trust_env=False).json(),
            {"review": 0, "submit": 0})
        self.assertEqual(httpx.get(
            self.origin + "/ats/receipts/" + self.application_id,
            trust_env=False).json(), {"status": "not_found"})

        reopened = Store(self.store.url)
        try:
            saved = reopened.application(self.application_id)
            self.assertEqual(saved["state"], "REVIEW_REQUIRED")
            self.assertEqual(saved["route_id"], self.route_id)
            self.assertIsNone(saved["confirmation"])
            self.assertEqual(self._attempts(reopened), [])
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("blind retry started browser")):
                repeated = apply_mock(reopened, self.application_id, self.origin,
                                      self.root, submit=True)
            self.assertEqual(repeated["state"], "REVIEW_REQUIRED")
            self.assertIsNone(repeated["confirmation"])
            self.assertEqual(self._attempts(reopened), [])
            self.assertEqual(httpx.get(
                self.origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 0, "submit": 0})
            app = create_app(reopened, self.origin, self.root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            with TestClient(app) as client, patch(
                    "services.applications.mock_adapter.sync_playwright",
                    side_effect=AssertionError("recovery started browser")):
                endpoint = f"/profiles/fixture/applications/{self.application_id}"
                check = client.post(endpoint + "/confirmation-check",
                                    json={"request_id": "mjreq144-recovery"})
                self.assertEqual(check.status_code, 409, check.text)
                self.assertEqual(check.json()["detail"]["code"],
                                 "CONFIRMATION_STATE_NOT_ELIGIBLE")
            self.assertEqual(reopened.application(self.application_id)["state"],
                             "REVIEW_REQUIRED")
            self.assertIsNone(reopened.application(self.application_id)["confirmation"])
            self.assertEqual(self._attempts(reopened), [])
            self.assertEqual(httpx.get(
                self.origin + "/_test/request-counts", trust_env=False).json(),
                {"review": 0, "submit": 0})
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
