"""Saved Activity failure categories survive discard, retry and restart recovery."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.operations import recover_expired


class ActivityFailureReasonReadbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-activity-reason-300-")
        self.root = Path(self.directory.name)
        self.database = self.root / "reason.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))

    def tearDown(self):
        if self.client is not None:
            self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def enqueue(self, request_id):
        return enqueue_operation(self.store, "DISCOVER", "fixture", {
            "request_id": request_id,
        })

    def persist_dead_letter(self, operation_id, *, error, category):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(
                state="DEAD_LETTERED", error=error, attempt_count=3,
                recovery_metadata={"action": "MANUAL_REVIEW", "error_category": category},
                dead_lettered_at="2026-12-28T00:00:00+00:00",
                completed_at="2026-12-28T00:00:00+00:00",
                lease_expires_at=None))

    def progress(self, operation_id):
        response = self.client.get("/profiles/fixture/operations/progress")
        self.assertEqual(response.status_code, 200, response.text)
        return next(row for row in response.json()["operations"]
                    if row["operation_id"] == operation_id)

    def reopen(self):
        self.client.close()
        self.client = None
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))

    def test_discarded_metadata_only_failure_category_survives_reopen(self):
        operation_id = self.enqueue("discard-reason-300")
        # A real PREPARE failure such as DOCUMENT_NO_APPROVED_FACTS keeps its
        # canonical DOCUMENT_ERROR only in recovery_metadata.
        self.persist_dead_letter(
            operation_id, error="DOCUMENT_NO_APPROVED_FACTS", category="DOCUMENT_ERROR")
        before = self.progress(operation_id)
        self.assertEqual(before["state"], "DEAD_LETTERED")
        self.assertEqual(before["error_category"], "DOCUMENT_ERROR")

        response = self.client.post(f"/operations/{operation_id}/discard")
        self.assertEqual(response.status_code, 200, response.text)
        self.reopen()
        discarded = self.progress(operation_id)
        self.assertEqual(discarded["state"], "DISCARDED")
        self.assertEqual(discarded["error_category"], "DOCUMENT_ERROR")
        self.assertEqual(discarded["recovery_summary"], "MANUAL_REVIEW")
        self.assertEqual(discarded["current_step"], "FINALIZING")

    def test_retried_dead_letter_keeps_saved_failure_category(self):
        operation_id = self.enqueue("retry-reason-300")
        self.persist_dead_letter(
            operation_id, error="DOCUMENT_NO_APPROVED_FACTS", category="DOCUMENT_ERROR")
        response = self.client.post(f"/operations/{operation_id}/retry")
        self.assertEqual(response.status_code, 202, response.text)
        self.reopen()
        retried = self.progress(operation_id)
        self.assertEqual(retried["state"], "QUEUED")
        self.assertEqual(retried["error_category"], "DOCUMENT_ERROR")
        self.assertEqual(retried["recovery_summary"], "RETRY")

    def test_restart_recovery_keeps_saved_failure_category_in_dead_letter(self):
        operation_id = self.enqueue("recovery-reason-300")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(
                state="RUNNING", attempt_count=3, retry_count=2,
                error="DOCUMENT_NO_APPROVED_FACTS",
                recovery_metadata={"action": "RESUME", "error_category": "DOCUMENT_ERROR"},
                current_step="RETRY_WAIT",
                lease_expires_at="2000-01-01T00:00:00+00:00"))
        self.assertEqual(recover_expired(self.store), 1)
        self.reopen()
        recovered = self.progress(operation_id)
        self.assertEqual(recovered["state"], "DEAD_LETTERED")
        self.assertEqual(recovered["error_category"], "DOCUMENT_ERROR")
        self.assertEqual(recovered["current_step"], "RECOVERING")
        self.assertEqual(recovered["recovery_summary"], "MANUAL_REVIEW")
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        self.assertEqual(row["error"], "RETRY_LIMIT")
        self.assertEqual(row["recovery_metadata"].get("error_category"), "DOCUMENT_ERROR")

        response = self.client.post(f"/operations/{operation_id}/discard")
        self.assertEqual(response.status_code, 200, response.text)
        self.reopen()
        discarded = self.progress(operation_id)
        self.assertEqual(discarded["state"], "DISCARDED")
        self.assertEqual(discarded["error_category"], "DOCUMENT_ERROR")

    def test_restart_requeue_keeps_saved_failure_category(self):
        operation_id = self.enqueue("requeue-reason-300")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(
                state="RUNNING", attempt_count=1, retry_count=0,
                error="DOCUMENT_NO_APPROVED_FACTS",
                recovery_metadata={"action": "RESUME", "error_category": "DOCUMENT_ERROR"},
                current_step="RETRY_WAIT",
                lease_expires_at="2000-01-01T00:00:00+00:00"))
        self.assertEqual(recover_expired(self.store), 1)
        self.reopen()
        recovered = self.progress(operation_id)
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error_category"], "DOCUMENT_ERROR")
        self.assertEqual(recovered["current_step"], "RECOVERING")
        self.assertEqual(recovered["recovery_summary"], "RESUME")
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        self.assertEqual(row["error"], "LEASE_EXPIRED")
        self.assertEqual(row["recovery_metadata"].get("error_category"), "DOCUMENT_ERROR")

    def test_invalid_saved_failure_category_is_ignored_not_echoed(self):
        mapped = self.enqueue("invalid-mapped-300")
        self.persist_dead_letter(
            mapped, error="NETWORK_ERROR", category="PRIVATE_SENTINEL")
        response = self.client.post(f"/operations/{mapped}/discard")
        self.assertEqual(response.status_code, 200, response.text)
        self.reopen()
        discarded = self.progress(mapped)
        self.assertEqual(discarded["error_category"], "NETWORK_ERROR")
        self.assertNotIn("PRIVATE_SENTINEL", str(discarded))

        unknown = self.enqueue("invalid-unknown-300")
        self.persist_dead_letter(
            unknown, error="DOCUMENT_NO_APPROVED_FACTS", category="PRIVATE_SENTINEL")
        response = self.client.post(f"/operations/{unknown}/retry")
        self.assertEqual(response.status_code, 202, response.text)
        self.reopen()
        retried = self.progress(unknown)
        self.assertEqual(retried["state"], "QUEUED")
        self.assertIsNone(retried["error_category"])
        self.assertNotIn("PRIVATE_SENTINEL", str(retried))

    def test_durable_status_and_category_keep_profile_attribution_after_reopen(self):
        self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Synthetic Applicant",
            "email": "other@example.invalid",
        })
        fixture_operation = self.enqueue("profile-fixture-300")
        other_operation = enqueue_operation(self.store, "DISCOVER", "other", {
            "request_id": "profile-other-300",
            "query": "PRIVATE_OTHER_SENTINEL",
        })
        self.persist_dead_letter(
            fixture_operation, error="DOCUMENT_NO_APPROVED_FACTS",
            category="DOCUMENT_ERROR")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == other_operation).values(
                state="FAILED", error="NETWORK_ERROR", attempt_count=1,
                recovery_metadata={"action": "MANUAL_REVIEW"},
                completed_at="2026-12-28T00:00:00+00:00",
                lease_expires_at=None))

        self.reopen()
        self.assertEqual(
            [(row["operation_id"], row["state"], row["error_category"])
             for row in self.progress_rows("fixture")],
            [(fixture_operation, "DEAD_LETTERED", "DOCUMENT_ERROR")],
        )
        self.assertEqual(
            [(row["operation_id"], row["state"], row["error_category"])
             for row in self.progress_rows("other")],
            [(other_operation, "FAILED", "NETWORK_ERROR")],
        )
        self.assertEqual(self.client.post(
            f"/operations/{fixture_operation}/discard").status_code, 200)
        self.reopen()
        self.assertEqual(
            [(row["operation_id"], row["state"], row["error_category"])
             for row in self.progress_rows("fixture")],
            [(fixture_operation, "DISCARDED", "DOCUMENT_ERROR")],
        )
        self.assertEqual(
            [(row["operation_id"], row["state"], row["error_category"])
             for row in self.progress_rows("other")],
            [(other_operation, "FAILED", "NETWORK_ERROR")],
        )
        other_text = str(self.progress_rows("other"))
        self.assertNotIn("PRIVATE_OTHER_SENTINEL", other_text)
        self.assertNotIn(fixture_operation, other_text)

    def progress_rows(self, profile_id):
        response = self.client.get(f"/profiles/{profile_id}/operations/progress")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["operations"]


if __name__ == "__main__":
    unittest.main()
