"""A typed private-profile refusal leaves a durable, non-retrying blocked run."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.browser_profiles import BrowserProfileUnsafe
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")
from tests.integration.verified_company_fixture import verify_discovered_jobs


class MockBrowserProfileRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-profile-refusal-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fixture_context = fixture_server()
        self.fixture = self.fixture_context.__enter__()
        self.addCleanup(self.fixture_context.__exit__, None, None, None)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        discover(self.store, self.fixture, "fixture")
        verify_discovered_jobs(self.store)
        job = self.store.jobs("fixture")[0]
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, self.application_id, self.fixture)
        self.environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "PYTHONUTF8": "1",
        }
        app = create_app(
            self.store, self.fixture, self.root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        self.client_context = TestClient(app)
        self.client = self.client_context.__enter__()
        self.addCleanup(self.client_context.__exit__, None, None, None)

    def test_private_profile_refusal_is_blocked_and_preserves_owner_readbacks(self):
        request_id = "profile-refusal-run"
        application_path = f"/profiles/fixture/applications/{self.application_id}"
        queued = self.client.post(application_path + "/mock-run", json={
            "request_id": request_id, "submit": False,
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        before_application = self.store.application(self.application_id)
        self.assertEqual(before_application["state"], "PREPARED")
        before_inputs = tuple(before_application[key] for key in (
            "profile_version", "document_version", "route_id", "confirmation",
        ))

        browser = MagicMock()
        browser.chromium.launch_persistent_context = MagicMock(
            side_effect=AssertionError("unsafe profile refusal reached browser launch"))
        playwright = MagicMock()
        playwright.__enter__.return_value = browser
        playwright.__exit__.return_value = False
        with patch.dict(os.environ, self.environment), \
                patch("services.applications.browser_profiles.browser_profile_path",
                      side_effect=BrowserProfileUnsafe()) as profile_path, \
                patch("services.applications.mock_adapter.sync_playwright",
                      return_value=playwright):
            result = execute_operation(operation_id)

        profile_path.assert_called_once()
        browser.chromium.launch_persistent_context.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_category"], "BROWSER_PROFILE_UNSAFE")

        operation = self.client.get(f"/operations/{operation_id}")
        self.assertEqual(operation.status_code, 200, operation.text)
        operation_view = operation.json()
        self.assertEqual(operation_view["id"], operation_id)
        self.assertEqual(operation_view["state"], "BLOCKED")
        self.assertEqual(operation_view["error"], "BROWSER_PROFILE_UNSAFE")
        self.assertIsNone(operation_view["error_category"])
        self.assertEqual(operation_view["attempt_count"], 1)
        self.assertEqual(operation_view["retry_count"], 0)
        self.assertIsNone(operation_view["lease_expires_at"])
        self.assertIsNone(operation_view["next_attempt_at"])

        receipt = self.client.get(application_path + f"/mock-runs/{request_id}")
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertEqual(receipt.json()["operation_id"], operation_id)
        self.assertEqual(receipt.json()["state"], "BLOCKED")
        self.assertEqual(receipt.json()["error_code"], "BROWSER_PROFILE_UNSAFE")

        history_response = self.client.get(application_path + "/attempt-history")
        self.assertEqual(history_response.status_code, 200, history_response.text)
        history = history_response.json()
        self.assertEqual(history["profile_id"], "fixture")
        self.assertEqual(history["application_id"], self.application_id)
        self.assertEqual(len(history["attempts"]), 1)
        attempt = history["attempts"][0]
        self.assertEqual(attempt["state"], "FAILED")
        self.assertEqual(attempt["error_code"], "BROWSER_PROFILE_UNSAFE")
        self.assertEqual(attempt["steps"], [])

        current_application = self.client.get(application_path)
        self.assertEqual(current_application.status_code, 200, current_application.text)
        self.assertEqual(current_application.json()["state"], "PREPARED")
        self.assertEqual(self.store.application(self.application_id)["state"], "PREPARED")
        counts = httpx.get(self.fixture + "/_test/request-counts", trust_env=False).json()
        self.assertEqual(counts, {"review": 0, "submit": 0})
        replay = self.client.post(application_path + "/mock-run", json={
            "request_id": request_id, "submit": False,
        })
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()["operation_id"], operation_id)
        self.assertTrue(replay.json()["replayed"])
        final_application = self.store.application(self.application_id)
        self.assertEqual(final_application["state"], "PREPARED")
        self.assertEqual(tuple(final_application[key] for key in (
            "profile_version", "document_version", "route_id", "confirmation",
        )), before_inputs)
        with self.store.engine.connect() as connection:
            saved = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        self.assertEqual((saved["state"], saved["error"]),
                         ("BLOCKED", "BROWSER_PROFILE_UNSAFE"))


if __name__ == "__main__":
    unittest.main()
