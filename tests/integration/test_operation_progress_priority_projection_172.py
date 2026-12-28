"""Public operation progress validates preparation priority fields before readback."""
from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store


class OperationProgressPriorityProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-operation-priority-projection-172-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'operations.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            "id": "fixture", "name": "Synthetic Priority Readback Owner",
            "email": "synthetic-priority-readback-172@example.test",
            "answers": [], "facts": [],
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)
        self.sentinel = "SYNTHETIC PRIVATE PRIORITY READBACK 172"

    def _params(self):
        sentinel = self.sentinel
        return {
            "job_id": "job-172",
            "request_id": "request-172",
            "preparation_priority": {
                "policy": "fresh-preparation-v1",
                "tier": {"private": sentinel},
                "queue_priority": sentinel,
                "match_score": 88.5,
                "freshness_band": "FRESH",
                "enqueued_at": sentinel,
                "timestamp_source": "attributes.reported_posted_at",
                "timestamp_kind": "POSTED",
                "timestamp_state": "KNOWN",
                "profile_version": sentinel,
                "job_fingerprint": sentinel,
            },
            "resume_result": {"private": sentinel},
        }

    def _insert(self, identifier, params, **overrides):
        values = {
            "id": identifier, "kind": "PREPARE", "entity_id": "fixture",
            "params": params, "state": "QUEUED", "error": self.sentinel,
            "current_step": self.sentinel, "progress": 10,
            "recovery_metadata": {"action": "RETRY", "reason_code": self.sentinel},
            "updated_at": "2026-12-27T00:00:00Z", "attempt_count": 0, "retry_count": 0,
            "cancel_requested": False,
        }
        values.update(overrides)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(**values))

    def _row(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier,
            )).mappings().one())

    def _read(self, identifier, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(self.sentinel, response.text)
        if path.endswith("/operations/progress"):
            return next(row for row in response.json()["operations"]
                        if row["operation_id"] == identifier)
        return response.json()

    def test_malformed_private_priority_values_are_omitted_from_progress_readback(self):
        identifier = "priority-malformed-172"
        self._insert(identifier, self._params())
        before = self._row(identifier)
        for path in (
            "/profiles/fixture/operations/progress",
            f"/profiles/fixture/operations/{identifier}/progress",
        ):
            with self.subTest(path=path):
                row = self._read(identifier, path)
                self.assertEqual(row["operation_id"], identifier)
                self.assertEqual(row["state"], "QUEUED")
                self.assertNotIn("preparation_priority", row)
                self.assertIsNone(row["current_step"])
                self.assertEqual(row["recovery_summary"], "RETRY")
                self.assertIsNone(row["error_category"])
        self.assertEqual(self._row(identifier), before)
        self.assertIn(self.sentinel, json.dumps(before["params"], sort_keys=True))

    def test_each_invalid_priority_field_variant_stays_redacted(self):
        identifier = "priority-variants-172"
        self._insert(identifier, self._params())
        base = self._params()
        base["preparation_priority"].update({
            "tier": 2, "queue_priority": "NORMAL",
            "enqueued_at": "2026-12-27T00:00:00Z",
        })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == identifier).values(params=base))
        for path in ("/profiles/fixture/operations/progress",
                     f"/profiles/fixture/operations/{identifier}/progress"):
            self.assertEqual(self._read(identifier, path)["preparation_priority"]["tier"], 2)
        variants = {
            "policy_invalid": {"policy": self.sentinel},
            "tier_bool": {"tier": True},
            "tier_negative": {"tier": -1},
            "tier_range": {"tier": 6},
            "tier_string": {"tier": self.sentinel},
            "queue_unknown": {"queue_priority": "PRIVATE_QUEUE"},
            "queue_nested": {"queue_priority": {"private": self.sentinel}},
            "enqueued_nested": {"enqueued_at": {"private": self.sentinel}},
            "enqueued_text": {"enqueued_at": self.sentinel},
            "legacy_missing_tier": {"tier": None},
            "legacy_missing_queue": {"queue_priority": None},
            "legacy_missing_enqueued": {"enqueued_at": None},
            "missing_priority": None,
        }
        for label, change in variants.items():
            with self.subTest(variant=label):
                params = json.loads(json.dumps(base))
                if change is None:
                    params.pop("preparation_priority")
                else:
                    params["preparation_priority"].update(change)
                    if label.startswith("legacy_missing_"):
                        params["preparation_priority"].pop(next(iter(change)))
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == identifier,
                    ).values(params=params))
                for path in ("/profiles/fixture/operations/progress",
                             f"/profiles/fixture/operations/{identifier}/progress"):
                    row = self._read(identifier, path)
                    self.assertNotIn("preparation_priority", row)
                    self.assertNotIn(self.sentinel, json.dumps(row, sort_keys=True))
                self.assertEqual(self._row(identifier)["params"], params)
        with self.subTest(variant="params_not_mapping"):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == identifier,
                ).values(params=[self.sentinel]))
            row = self._read(identifier, "/profiles/fixture/operations/progress")
            self.assertNotIn("preparation_priority", row)
            self.assertNotIn(self.sentinel, json.dumps(row, sort_keys=True))

    def test_valid_priority_projection_is_preserved(self):
        identifier = "priority-valid-172"
        enqueued_at = datetime.now(timezone.utc).isoformat()
        priority = {
            "policy": "fresh-preparation-v1",
            "tier": 2,
            "queue_priority": "NORMAL",
            "match_score": 70,
            "freshness_band": "FRESH",
            "enqueued_at": enqueued_at,
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
            "profile_version": self.sentinel,
            "job_fingerprint": self.sentinel,
        }
        self._insert(identifier, {"job_id": "job-172", "request_id": "request-172",
                                  "preparation_priority": priority})
        for path in (
            "/profiles/fixture/operations/progress",
            f"/profiles/fixture/operations/{identifier}/progress",
        ):
            with self.subTest(path=path):
                row = self._read(identifier, path)
                self.assertEqual(row["preparation_priority"], {
                    "tier": 2, "effective_tier": 2, "queue_priority": "NORMAL",
                    "enqueued_at": enqueued_at, "aging_interval_seconds": 3600,
                    "timestamp_source": "attributes.reported_posted_at",
                    "timestamp_kind": "POSTED", "timestamp_state": "KNOWN",
                    "basis": "APPROVED_SKILL_EVIDENCE_AND_POSTING_AGE",
                })

    def test_completed_success_progress_metadata_stays_safe(self):
        identifier = "priority-completed-172"
        started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        priority = {
            "policy": "fresh-preparation-v1",
            "tier": 2,
            "queue_priority": "NORMAL",
            "match_score": 70,
            "freshness_band": "FRESH",
            "enqueued_at": started_at,
            "timestamp_source": "attributes.reported_posted_at",
            "timestamp_kind": "POSTED",
            "timestamp_state": "KNOWN",
            "profile_version": self.sentinel,
            "job_fingerprint": self.sentinel,
        }
        self._insert(
            identifier,
            {"job_id": "job-172", "request_id": "request-172",
             "preparation_priority": priority},
            state="COMPLETED", progress=100, started_at=started_at,
            completed_at=started_at,
            recovery_metadata={
                "action": "RETRY", "reason_code": "NETWORK_ERROR",
                "error_category": "NETWORK_ERROR",
                "retry_after_seconds": "30", "retryable": 1,
                "manual_auth_owner": self.sentinel,
                "private_note": self.sentinel,
            },
        )
        before = self._row(identifier)
        for path in (
            "/profiles/fixture/operations/progress",
            f"/profiles/fixture/operations/{identifier}/progress",
        ):
            with self.subTest(path=path):
                row = self._read(identifier, path)
                self.assertEqual(row["state"], "COMPLETED")
                self.assertEqual(row["progress"], 100)
                self.assertEqual(row["completed_at"], started_at)
                self.assertIsNone(row["current_step"])
                self.assertEqual(row["recovery_summary"], "RETRY: NETWORK_ERROR")
                self.assertIsNone(row["error_category"])
                self.assertEqual(row["preparation_priority"], {
                    "tier": 2, "effective_tier": 2, "queue_priority": "NORMAL",
                    "enqueued_at": started_at, "aging_interval_seconds": 3600,
                    "timestamp_source": "attributes.reported_posted_at",
                    "timestamp_kind": "POSTED", "timestamp_state": "KNOWN",
                    "basis": "APPROVED_SKILL_EVIDENCE_AND_POSTING_AGE",
                })
                self.assertNotIn("params", row)
                self.assertNotIn("error", row)
                self.assertNotIn("recovery_metadata", row)
        self.assertEqual(self._row(identifier), before)

    def test_blocked_progress_metadata_stays_safe_with_invalid_priority(self):
        identifier = "priority-blocked-172"
        started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self._insert(
            identifier, self._params(), state="BLOCKED", progress=40,
            started_at=started_at,
            recovery_metadata={
                "action": "MANUAL_REVIEW", "reason_code": "AUTH_REQUIRED",
                "error_category": "AUTH_REQUIRED",
                "retry_after_seconds": "30", "retryable": 1,
                "manual_auth_owner": self.sentinel,
                "private_note": self.sentinel,
            },
        )
        before = self._row(identifier)
        for path in (
            "/profiles/fixture/operations/progress",
            f"/profiles/fixture/operations/{identifier}/progress",
        ):
            with self.subTest(path=path):
                row = self._read(identifier, path)
                self.assertEqual(row["state"], "BLOCKED")
                self.assertEqual(row["progress"], 40)
                self.assertIsNone(row["current_step"])
                self.assertEqual(row["recovery_summary"], "MANUAL_REVIEW: AUTH_REQUIRED")
                self.assertEqual(row["error_category"], "AUTH_REQUIRED")
                self.assertNotIn("preparation_priority", row)
        self.assertEqual(self._row(identifier), before)

    def test_legacy_progress_rows_keep_safe_metadata(self):
        sentinel = self.sentinel
        legacy_without_priority = "legacy-progress-no-priority-172"
        self._insert(
            legacy_without_priority,
            {"job_id": "job-172", "request_id": "request-172",
             "resume_result": {"private": sentinel}},
            state="BLOCKED", progress=25, started_at="2026-12-27T00:00:00Z",
            recovery_metadata={
                "action": "RETRY", "reason_code": sentinel,
                "retry_after_seconds": "30",
                "manual_auth_owner": sentinel, "private_note": sentinel,
            },
        )
        legacy_v1 = "legacy-progress-v1-priority-172"
        enqueued_at = "2026-12-27T00:00:00Z"
        self._insert(
            legacy_v1,
            {"job_id": "job-172", "request_id": "request-172",
             "preparation_priority": {
                 "policy": "fresh-preparation-v1", "tier": 4,
                 "queue_priority": "STALE", "match_score": None,
                 "freshness_band": "STALE", "enqueued_at": enqueued_at,
                 "profile_version": sentinel, "job_fingerprint": sentinel,
             }},
            state="COMPLETED", progress=100, started_at=enqueued_at,
            completed_at="2026-12-27T00:10:00Z",
            recovery_metadata={"action": "NONE"},
        )
        before = {identifier: self._row(identifier)
                  for identifier in (legacy_without_priority, legacy_v1)}
        for path in (
            "/profiles/fixture/operations/progress",
            f"/profiles/fixture/operations/{legacy_without_priority}/progress",
            f"/profiles/fixture/operations/{legacy_v1}/progress",
        ):
            with self.subTest(path=path):
                if path.endswith("/operations/progress"):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(sentinel, response.text)
                    rows = {row["operation_id"]: row for row in response.json()["operations"]}
                    blocked = rows[legacy_without_priority]
                    completed = rows[legacy_v1]
                else:
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertNotIn(sentinel, response.text)
                    if path.endswith(f"/{legacy_without_priority}/progress"):
                        blocked = response.json()
                        completed = None
                    else:
                        completed = response.json()
                        blocked = None
                if blocked is not None:
                    self.assertEqual(blocked["state"], "BLOCKED")
                    self.assertNotIn("preparation_priority", blocked)
                    self.assertEqual(blocked["recovery_summary"], "RETRY")
                    self.assertIsNone(blocked["error_category"])
                    self.assertIsNone(blocked["current_step"])
                if completed is not None:
                    self.assertEqual(completed["state"], "COMPLETED")
                    self.assertEqual(completed["recovery_summary"], "NONE")
                    self.assertIsNone(completed["error_category"])
                    self.assertIsNone(completed["current_step"])
                    self.assertEqual(completed["preparation_priority"], {
                        "tier": 4, "effective_tier": 4,
                        "queue_priority": "STALE", "enqueued_at": enqueued_at,
                        "aging_interval_seconds": 3600,
                        "timestamp_source": "UNKNOWN", "timestamp_kind": "UNKNOWN",
                        "timestamp_state": "UNKNOWN",
                        "basis": "APPROVED_SKILL_EVIDENCE_AND_UNKNOWN_RECENCY",
                    })
        for identifier, row_before in before.items():
            with self.subTest(stored=identifier):
                self.assertEqual(self._row(identifier), row_before)


if __name__ == "__main__":
    unittest.main()
