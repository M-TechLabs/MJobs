"""Ordinary fixture upload eligibility when a reviewed selection changes (#135).

Uses only local synthetic uploads and the ordinary public APIs. Covers
revoked/archived and superseded selections, stale rehearsal review receipts,
legacy and request-id mock-run admission, and queued-operation validation.
"""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.applications.attempt_history import AttemptConflict
from services.applications.run_requests import validate_run_operation
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


class OrdinaryUploadEligibilityReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-upload-eligibility-receipt-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'eligibility.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = dict(PROFILE)
        profile["answers"] = [
            *PROFILE["answers"],
            {"id": "weekends", "question": "Can you work weekends?",
             "text": "Yes, weekends are available.",
             "source": "fictional-test-profile", "verified": True,
             "user_approved": True, "confidence": 100},
        ]
        self.store.save_profile(profile)
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            verify_discovered_jobs(self.store)
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.application_id = prepare(self.store, self.job_id, "fixture", self.root)
        application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
            )).mappings().one()
        self.assertEqual(route["provider"], "mock-ats")
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=identity("synthetic-eligibility-form-review", self.application_id),
                entity_id=self.application_id,
                action="APPLICATION_FORM_REVIEW",
                payload={
                    "operation_id": "synthetic-eligibility-form-review-operation",
                    "request_id": "synthetic-eligibility-form-review-request",
                    "input_fingerprint": "a" * 64,
                    "profile_id": "fixture",
                    "route_id": application["route_id"],
                    "provider": route["provider"],
                    "analysis": {
                        "status": "ANALYZED", "reason": None,
                        "fields": [{
                            "id": "email", "name": "email", "type": "email",
                            "required": True, "review_reason": None,
                        }],
                    },
                },
                timestamp=now(),
            ))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        ))
        self.selection_url = (
            f"/profiles/fixture/applications/{self.application_id}/supporting-documents"
        )
        self.rehearsal_url = (
            f"/profiles/fixture/applications/{self.application_id}/rehearsal"
        )
        self.mock_run_url = (
            f"/profiles/fixture/applications/{self.application_id}/mock-run"
        )

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _upload(self, filename, content):
        response = self.client.post(
            "/profiles/fixture/document-library",
            content=content,
            headers={
                "Content-Type": "text/plain",
                "X-Filename": filename,
                "X-Document-Kind": "SUPPORTING_DOCUMENT",
                "X-Document-Label": f"Synthetic {filename}",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _select(self, revision_id, request_id):
        response = self.client.put(self.selection_url, json={
            "revision_ids": [revision_id], "request_id": request_id,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _preview(self):
        response = self.client.get(self.rehearsal_url)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _record_review(self, fingerprint, request_id="eligibility-review"):
        return self.client.post(self.rehearsal_url + "/reviews", json={
            "request_id": request_id,
            "fingerprint": fingerprint,
            "acknowledged": True,
        })

    def _operations(self, kind="APPLY_MOCK"):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.operations).where(
                m.operations.c.kind == kind,
                m.operations.c.entity_id == self.application_id,
            )).mappings())

    def test_revoked_selection_invalidates_older_receipt_and_blocks_mock_request(self):
        uploaded = self._upload("eligibility-revoke.txt", b"Synthetic revoked evidence.")
        self._select(uploaded["revision_id"], "eligibility-revoke-selection")
        preview = self._preview()
        self.assertTrue(preview["ready"], preview.get("blockers"))
        reviewed = self._record_review(preview["fingerprint"], "eligibility-revoke-review")
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(
            self._preview()["latest_review"]["fingerprint"],
            preview["fingerprint"],
        )

        archived = self.client.post(
            f"/profiles/fixture/document-library/{uploaded['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-archive-before-run"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)

        revoked_preview = self._preview()
        self.assertFalse(revoked_preview["ready"])
        self.assertIn("SUPPORTING_DOCUMENT_UNAVAILABLE", revoked_preview["blockers"])
        self.assertIsNone(revoked_preview["latest_review"])
        stale_review = self._record_review(
            preview["fingerprint"], "eligibility-revoke-review-again",
        )
        self.assertEqual(stale_review.status_code, 409, stale_review.text)
        self.assertEqual(
            stale_review.json()["detail"]["code"], "APPLICATION_REHEARSAL_STALE",
        )

        modern = self.client.post(self.mock_run_url, json={
            "submit": False, "request_id": "eligibility-revoked-modern-run",
        })
        self.assertEqual(modern.status_code, 409, modern.text)
        self.assertEqual(
            modern.json()["detail"]["code"], "APPLICATION_RUN_SUPPORTING_UNAVAILABLE",
        )
        legacy = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(legacy.status_code, 409, legacy.text)
        self.assertEqual(
            legacy.json()["detail"]["code"], "APPLICATION_RUN_SUPPORTING_UNAVAILABLE",
        )
        self.assertEqual(self._operations(), [])

    def test_superseded_selection_invalidates_older_receipt_and_uses_current_only(self):
        first = self._upload("eligibility-first.txt", b"Synthetic first review bytes.")
        second = self._upload("eligibility-second.txt", b"Synthetic current bytes.")
        self._select(first["revision_id"], "eligibility-first-selection")
        preview = self._preview()
        reviewed = self._record_review(preview["fingerprint"], "eligibility-first-review")
        self.assertEqual(reviewed.status_code, 200, reviewed.text)

        self._select(second["revision_id"], "eligibility-second-selection")
        superseded = self._preview()
        self.assertNotEqual(superseded["fingerprint"], preview["fingerprint"])
        self.assertIsNone(superseded["latest_review"])
        stale_review = self._record_review(
            preview["fingerprint"], "eligibility-second-stale-review",
        )
        self.assertEqual(stale_review.status_code, 409, stale_review.text)
        self.assertEqual(
            stale_review.json()["detail"]["code"], "APPLICATION_REHEARSAL_STALE",
        )

        queued = self.client.post(self.mock_run_url, json={
            "submit": False, "request_id": "eligibility-superseded-run",
        })
        self.assertEqual(queued.status_code, 202, queued.text)
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        params = operations[0]["params"]
        self.assertEqual(params["input_snapshot"]["supporting_documents"], [{
            "revision_id": second["revision_id"],
            "sha256": second["sha256"],
            "job_id": self.job_id,
        }])
        self.assertNotIn(first["revision_id"], str(params["input_snapshot"]))
        replay = self.client.post(self.mock_run_url, json={
            "submit": False, "request_id": "eligibility-superseded-run",
        })
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["operation_id"], queued.json()["operation_id"])

    def test_queued_runs_fail_closed_when_selection_is_later_revoked_or_superseded(self):
        first = self._upload("eligibility-queued-first.txt", b"Synthetic queued bytes.")
        second = self._upload("eligibility-queued-second.txt", b"Synthetic replacement.")
        self._select(first["revision_id"], "eligibility-queued-selection")
        legacy = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(legacy.status_code, 202, legacy.text)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == legacy.json()["operation_id"],
            ).values(state="CANCELLED"))
        modern = self.client.post(self.mock_run_url, json={
            "submit": False, "request_id": "eligibility-queued-modern",
        })
        self.assertEqual(modern.status_code, 202, modern.text)

        with self.store.engine.connect() as connection:
            legacy_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == legacy.json()["operation_id"],
            )).mappings().one())
            modern_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == modern.json()["operation_id"],
            )).mappings().one())

        archived = self.client.post(
            f"/profiles/fixture/document-library/{first['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-archive-queued"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_RUN_SUPPORTING_UNAVAILABLE"):
            validate_run_operation(self.store, legacy_operation)
        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_RUN_SUPPORTING_UNAVAILABLE"):
            validate_run_operation(self.store, modern_operation)

        restored = self.client.post(
            f"/profiles/fixture/document-library/{first['revision_id']}/restore",
            headers={"Idempotency-Key": "eligibility-restore-queued"},
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self._select(second["revision_id"], "eligibility-supersede-queued")
        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_RUN_INPUT_CHANGED"):
            validate_run_operation(self.store, modern_operation)

    def test_legacy_ambiguous_submission_recovery_ignores_archived_upload(self):
        document = self._upload(
            "eligibility-recovery.txt", b"Synthetic receipt-only recovery fixture.",
        )
        self._select(document["revision_id"], "eligibility-recovery-selection")
        queued = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation = self._operations()[0]

        archived = self.client.post(
            f"/profiles/fixture/document-library/{document['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-recovery-archive"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(state="SUBMISSION_UNCONFIRMED"))

        validate_run_operation(self.store, operation)

    def test_legacy_mock_run_replay_returns_saved_receipt_after_document_archive(self):
        document = self._upload(
            "eligibility-replay.txt", b"Synthetic deterministic replay fixture.",
        )
        self._select(document["revision_id"], "eligibility-replay-selection")
        first = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(first.status_code, 202, first.text)

        archived = self.client.post(
            f"/profiles/fixture/document-library/{document['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-replay-archive"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        replay = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json(), first.json())

    def test_confirmed_legacy_operation_ignores_archived_selection(self):
        document = self._upload(
            "eligibility-confirmed.txt", b"Synthetic durable confirmation fixture.",
        )
        self._select(document["revision_id"], "eligibility-confirmed-selection")
        queued = self.client.post(self.mock_run_url, json={"submit": False})
        self.assertEqual(queued.status_code, 202, queued.text)
        operation = self._operations()[0]

        archived = self.client.post(
            f"/profiles/fixture/document-library/{document['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-confirmed-archive"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(state="CONFIRMED"))

        validate_run_operation(self.store, operation)

    def test_rehearsal_uses_highest_sequence_selection_and_its_availability(self):
        first = self._upload("eligibility-order-first.txt", b"Synthetic first ordering bytes.")
        second = self._upload("eligibility-order-second.txt", b"Synthetic second ordering bytes.")
        self._select(first["revision_id"], "eligibility-order-first")
        first_preview = self._preview()
        self._select(second["revision_id"], "eligibility-order-second")
        second_preview = self._preview()
        self.assertNotEqual(second_preview["fingerprint"], first_preview["fingerprint"])

        with self.store.engine.begin() as connection:
            rows = list(connection.execute(select(
                m.audit.c.id, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_SUPPORTING_DOCUMENTS_SELECTED",
            )).mappings())
            by_request = {row["payload"]["request_id"]: row["id"] for row in rows}
            connection.execute(m.audit.update().where(
                m.audit.c.id == by_request["eligibility-order-first"],
            ).values(timestamp="9999-12-31T23:59:59+00:00"))
            connection.execute(m.audit.update().where(
                m.audit.c.id == by_request["eligibility-order-second"],
            ).values(timestamp="2000-01-01T00:00:00+00:00"))

        ordered_preview = self._preview()
        self.assertEqual(ordered_preview["fingerprint"], second_preview["fingerprint"])
        archived = self.client.post(
            f"/profiles/fixture/document-library/{second['revision_id']}/archive",
            headers={"Idempotency-Key": "eligibility-order-archive"},
        )
        self.assertEqual(archived.status_code, 200, archived.text)
        unavailable_preview = self._preview()
        self.assertFalse(unavailable_preview["ready"])
        self.assertIn("SUPPORTING_DOCUMENT_UNAVAILABLE", unavailable_preview["blockers"])


if __name__ == "__main__":
    unittest.main()
