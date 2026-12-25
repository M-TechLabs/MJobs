"""Normal two-run browser acceptance for MJ-REQ-138 execution receipts."""
from contextlib import ExitStack

import httpx
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services.applications.attempt_history import (
    AttemptConflict, attempt_id_for_request, read_attempt_history,
)
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from packages.persistence.store import Store, identity
from fixtures.mock_server import fixture_server
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class ApplicationAttemptReceiptBrowserTests(unittest.TestCase):
    def test_two_bound_contexts_create_distinct_durable_opaque_receipts(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-attempt-receipt-") as directory, \
                ExitStack() as cleanup, fixture_server() as fixture:
            root = Path(directory)
            url = f"sqlite:///{(root / 'attempts.db').as_posix()}"
            store = Store(url)
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            discover(store, fixture, "fixture")
            job = store.jobs("fixture")[0]
            app_id = prepare(store, job["id"], "fixture", root)

            dry_request = "receipt-dry-run"
            dry_session = FixtureMockBrowserSession(
                operation_id=dry_request, application_id=app_id, profile_id="fixture",
                origin=fixture, expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            dry_result = apply_mock(store, app_id, fixture, root, request_id=dry_request,
                                    fixture_browser_session=dry_session)
            report = assert_review_required_application(
                dry_result, store, app_id, question_id="country",
                reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
            self.assertIs(report["answer_review"][0]["review_required"], True)
            self.assertEqual(dry_result["state"], "REVIEW_REQUIRED")
            self.assertEqual(store.count("application_attempts"), 0)
            self.assertEqual(read_attempt_history(store, "fixture", app_id)["attempts"], [])

            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Exact replay must not open a context")):
                replayed = apply_mock(
                    store, app_id, fixture, root, request_id=dry_request,
                    fixture_browser_session=dry_session)
            self.assertEqual(replayed["state"], "REVIEW_REQUIRED")
            self.assertEqual(len(read_attempt_history(
                store, "fixture", app_id)["attempts"]), 0)

            store.engine.dispose()
            reopened = Store(url)
            cleanup.callback(reopened.engine.dispose)
            submit_request = "receipt-synthetic-accepted"
            submit_session = FixtureMockBrowserSession(
                operation_id=submit_request, application_id=app_id, profile_id="fixture",
                origin=fixture, expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            accepted = apply_mock(reopened, app_id, fixture, root, submit=True,
                                  request_id=submit_request,
                                  fixture_browser_session=submit_session)
            submit_report = assert_review_required_application(
                accepted, reopened, app_id, question_id="country",
                reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
            self.assertIs(submit_report["answer_review"][0]["review_required"], True)
            self.assertEqual(accepted["state"], "REVIEW_REQUIRED")
            self.assertIsNone(accepted["confirmation"])
            persisted = read_attempt_history(reopened, "fixture", app_id)["attempts"]
            self.assertEqual(persisted, [])
            self.assertEqual(reopened.count("application_attempts"), 0)

            reopened.engine.dispose()
            after_second_reopen = Store(url)
            cleanup.callback(after_second_reopen.engine.dispose)
            persisted_again = read_attempt_history(
                after_second_reopen, "fixture", app_id)["attempts"]
            self.assertEqual(persisted_again, [])
            self.assertEqual(
                httpx.get(fixture + "/ats/receipts/" + app_id).json(),
                {"status": "not_found"})
            serialized = repr(persisted)
            for private in (fixture, str(root), "cookies", "storage_state"):
                self.assertNotIn(private, serialized)
            with self.assertRaisesRegex(Exception, "APPLICATION_NOT_FOUND"):
                read_attempt_history(after_second_reopen, "another-profile", app_id)
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Refused scope must not open a context")):
                with self.assertRaises((AttemptConflict, ValueError)):
                    apply_mock(reopened, app_id, fixture, root, submit=True,
                               request_id="receipt-refused",
                               fixture_browser_session=FixtureMockBrowserSession(
                                   operation_id="receipt-refused", application_id="foreign-app",
                                   profile_id="fixture", origin=fixture,
                                   expires_at=datetime.now(timezone.utc) + timedelta(seconds=30)))
            self.assertEqual(len(read_attempt_history(
                reopened, "fixture", app_id)["attempts"]), 0)


if __name__ == "__main__":
    unittest.main()
