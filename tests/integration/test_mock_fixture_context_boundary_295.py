"""The test-only ephemeral mock context rejects stale and foreign capabilities early."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from packages.domain.operation_mode import WorkspaceModeError
from services.applications import browser_profile_metadata
from services.applications.mock_adapter import (
    FixtureMockBrowserSession,
    apply_mock,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.applications.preflight import latest_preflight
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class MockFixtureContextBoundary295Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-mock-context-295-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fixture_context = fixture_server()
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(self.fixture_context.__exit__, None, None, None)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        discover(self.store, self.origin, "fixture")
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)

    def session(self, **overrides):
        values = {
            "operation_id": "fixture-operation",
            "application_id": self.application_id,
            "profile_id": "fixture",
            "origin": self.origin,
            "expires_at": datetime.now(timezone.utc) + timedelta(seconds=30),
        }
        values.update(overrides)
        return FixtureMockBrowserSession(**values)

    def assert_rejected_before_browser(self, session, message, request_id=None):
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            with self.assertRaisesRegex(ValueError, message):
                apply_mock(self.store, self.application_id, self.origin, self.root,
                           fixture_browser_session=session, request_id=request_id)
        browser.assert_not_called()
        self.assertEqual(self.store.application(self.application_id)["state"], "PREPARED")
        with self.store.engine.connect() as connection:
            attempts = connection.execute(m.attempts.select()).mappings().all()
        self.assertEqual(attempts, [])

    def test_wrong_application_profile_and_origin_are_refused_before_browser(self):
        cases = (
            (self.session(application_id="foreign-application"),
             "FIXTURE_MOCK_SESSION_SCOPE_MISMATCH"),
            (self.session(profile_id="foreign-profile"),
             "FIXTURE_MOCK_SESSION_SCOPE_MISMATCH"),
            (self.session(origin="http://127.0.0.1:1"),
             "FIXTURE_MOCK_SESSION_SCOPE_MISMATCH"),
        )
        for capability, message in cases:
            with self.subTest(message=message, session=capability):
                self.assert_rejected_before_browser(capability, message)

    def test_expired_and_unbounded_capabilities_are_refused_before_browser(self):
        expired = self.session(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        unbounded = self.session(expires_at=datetime.now(timezone.utc) + timedelta(minutes=3))
        for capability in (expired, unbounded):
            with self.subTest(expires_at=capability.expires_at):
                self.assert_rejected_before_browser(
                    capability, "FIXTURE_MOCK_SESSION_EXPIRED_OR_UNBOUNDED")

    def test_capability_must_match_exact_adapter_run_id_before_browser(self):
        self.assert_rejected_before_browser(
            self.session(operation_id="held-operation"),
            "FIXTURE_MOCK_SESSION_SCOPE_MISMATCH", request_id="different-operation")

    def test_valid_capability_uses_fresh_ephemeral_context_without_profile_metadata(self):
        browser = MagicMock()
        context = browser.new_context.return_value
        page = context.new_page.return_value
        page.goto.side_effect = RuntimeError("SYNTHETIC_NAVIGATION_STOP")
        page.locator.return_value.count.return_value = 0
        playwright = MagicMock()
        playwright.chromium.launch.return_value = browser
        playwright.__enter__.return_value = playwright
        playwright.__exit__.return_value = False
        operation_id = "fixture-operation"
        with patch("services.applications.mock_adapter.sync_playwright",
                   return_value=playwright), \
                patch("services.applications.browser_profiles.browser_profile_path",
                      side_effect=AssertionError("private profile path must stay unused")) as profile_path, \
                patch.object(browser_profile_metadata, "record_browser_profile_use") as profile_use, \
                patch.object(browser_profile_metadata, "record_browser_profile_auth_required") as profile_auth:
            result = apply_mock(self.store, self.application_id, self.origin, self.root,
                                submit=False, request_id=operation_id,
                                fixture_browser_session=self.session(operation_id=operation_id))

        # Review-always: the preflight review gate stops the run before any
        # browser context is created, while keeping private profile paths unused.
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        report = latest_preflight(self.store, self.application_id)
        self.assertEqual(report["result"], "UNKNOWN")
        self.assertEqual(report["reason"], "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertTrue(report["answer_review"][0]["review_required"])
        playwright.chromium.launch.assert_not_called()
        browser.new_context.assert_not_called()
        context.close.assert_not_called()
        browser.close.assert_not_called()
        profile_path.assert_not_called()
        profile_use.assert_not_called()
        profile_auth.assert_not_called()
        self.assertEqual(self.store.count("application_attempts"), 0)

    def test_non_fixture_workspace_is_refused_before_browser(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.workspace_identity).where(
                m.workspace_identity.c.id == "workspace").values(operation_mode="NORMAL"))
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            with self.assertRaisesRegex(WorkspaceModeError, "WORKSPACE_MODE_MISMATCH"):
                apply_mock(self.store, self.application_id, self.origin, self.root,
                           fixture_browser_session=self.session())
        browser.assert_not_called()
        self.assertEqual(self.store.application(self.application_id)["state"], "PREPARED")
        with self.store.engine.connect() as connection:
            attempts = connection.execute(m.attempts.select()).mappings().all()
        self.assertEqual(attempts, [])

    def test_worker_rejects_capability_for_non_mock_operation_before_claim(self):
        operation_id = "fixture-session-non-mock-operation"
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="PREPARE", entity_id="fixture",
                params={"job_id": "synthetic-job"}, state="QUEUED",
                updated_at=datetime.now(timezone.utc).isoformat()))
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url,
                                     "MJOBS_OPERATION_MODE": "FIXTURE"}):
            with self.assertRaisesRegex(ValueError, "FIXTURE_MOCK_SESSION_APPLY_MOCK_ONLY"):
                execute_operation(operation_id, fixture_browser_session=self.session())
        with self.store.engine.connect() as connection:
            state = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
        self.assertEqual(state, "QUEUED")

    def test_worker_rejects_capability_outside_fixture_mode_before_claim(self):
        personal_store = Store(f"sqlite:///{(self.root / 'personal.db').as_posix()}")
        self.addCleanup(personal_store.engine.dispose)
        personal_store.migrate()
        personal_store.bind_workspace_mode("PERSONAL")
        operation_id = "personal-apply-operation"
        with personal_store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="APPLY_MOCK", entity_id="fixture",
                params={}, state="QUEUED", updated_at=datetime.now(timezone.utc).isoformat()))
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": personal_store.url,
                                     "MJOBS_OPERATION_MODE": "PERSONAL"}):
            with self.assertRaisesRegex(ValueError, "FIXTURE_MOCK_SESSION_REQUIRES_FIXTURE_MODE"):
                execute_operation(operation_id, fixture_browser_session=self.session())
        with personal_store.engine.connect() as connection:
            state = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
        self.assertEqual(state, "QUEUED")

    def test_worker_cannot_use_same_app_capability_for_another_operation_id(self):
        operation_id = "fixture-session-requested-operation"
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id, kind="APPLY_MOCK", entity_id=self.application_id,
                params={"submit": False}, state="QUEUED",
                updated_at=datetime.now(timezone.utc).isoformat()))
        from workers.tasks import execute_operation
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.store.url,
                                     "MJOBS_OPERATION_MODE": "FIXTURE"}):
            with self.assertRaisesRegex(ValueError, "FIXTURE_MOCK_SESSION_OPERATION_MISMATCH"):
                execute_operation(
                    operation_id,
                    fixture_browser_session=self.session(operation_id="held-capability-operation"))
        with self.store.engine.connect() as connection:
            state = connection.execute(select(m.operations.c.state).where(
                m.operations.c.id == operation_id)).scalar_one()
        self.assertEqual(state, "QUEUED")


if __name__ == "__main__":
    unittest.main()
