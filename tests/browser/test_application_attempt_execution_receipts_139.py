"""Normal two-run browser acceptance for MJ-REQ-138 execution receipts."""
from contextlib import ExitStack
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
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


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
            verify_discovered_jobs(store)
            job = store.jobs("fixture")[0]
            app_id = prepare(store, job["id"], "fixture", root)
            record_mock_slot_reviews(store, app_id, fixture)

            dry_request = "receipt-dry-run"
            dry_session = FixtureMockBrowserSession(
                operation_id=dry_request, application_id=app_id, profile_id="fixture",
                origin=fixture, expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            dry_result = apply_mock(store, app_id, fixture, root, request_id=dry_request,
                                    fixture_browser_session=dry_session)
            self.assertEqual(dry_result["state"], "DRY_RUN_COMPLETE")
            dry_history = read_attempt_history(store, "fixture", app_id)["attempts"]
            self.assertEqual(len(dry_history), 1)
            dry = dry_history[0]
            self.assertRegex(dry["execution_context_ref"], r"^[0-9a-f]{32}$")
            self.assertEqual(dry["browser_session"], identity("mock-browser-profile", app_id))


            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Exact replay must not open a context")):
                self.assertEqual(apply_mock(
                    store, app_id, fixture, root, request_id=dry_request,
                    fixture_browser_session=dry_session)["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(len(read_attempt_history(
                store, "fixture", app_id)["attempts"]), 1)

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
            self.assertEqual(accepted["state"], "CONFIRMED")

            persisted = read_attempt_history(reopened, "fixture", app_id)["attempts"]
            self.assertEqual(len(persisted), 2)

            # Attempt rows retain their original browser-session profile binding.
            dry_after = next(row for row in persisted if row["attempt_id"] == dry["attempt_id"])
            submit_attempt_id = attempt_id_for_request(app_id, submit_request)
            synthetic = next(row for row in persisted
                             if row["attempt_id"] == submit_attempt_id)
            self.assertEqual(dry_after["browser_session"], dry["browser_session"])
            self.assertEqual(dry_after["execution_context_ref"], dry["execution_context_ref"])
            self.assertEqual(synthetic["attempt_id"], submit_attempt_id)
            self.assertEqual(synthetic["browser_session"], identity("mock-browser-profile", app_id))
            self.assertEqual(synthetic["state"], "CONFIRMED")
            self.assertNotEqual(synthetic["execution_context_ref"], dry["execution_context_ref"])
            synthetic_ref = synthetic["execution_context_ref"]
            for attempt in persisted:
                self.assertRegex(attempt["execution_context_ref"], r"^[0-9a-f]{32}$")

            reopened.engine.dispose()
            after_second_reopen = Store(url)
            cleanup.callback(after_second_reopen.engine.dispose)
            persisted_again = read_attempt_history(
                after_second_reopen, "fixture", app_id)["attempts"]
            exact_refs = {row["attempt_id"]: row["execution_context_ref"]
                          for row in persisted_again}
            self.assertEqual(exact_refs[dry["attempt_id"]], dry["execution_context_ref"])
            self.assertEqual(exact_refs[submit_attempt_id], synthetic_ref)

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
                reopened, "fixture", app_id)["attempts"]), 2)
