"""MJ-REQ-149 rule decision receipts: strict schema, ownership and read bounds."""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import rule_receipts as rr

APP = {"id": "app-1", "profile_id": "p1", "target": "MOCK"}
JOB = {"id": "j1"}
CONTEXT = {"profile_id": "p1", "application_id": "app-1",
           "target": "MOCK", "job_id": "j1"}


def receipt(**overrides):
    base = {
        "profile_version": "v1",
        "source": "PROFILE",
        "decision": rr.DECISION_ALLOWED,
        "outcomes": [{
            "rule_id": "ok", "layer": "PROFILE", "passed": True, "reason": None,
        }],
        "reason_codes": [],
    }
    return {**base, **overrides}


class RuleReceiptSchemaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mjobs-rule-receipts-")
        self.addCleanup(tmp.cleanup)
        self.store = Store(f"sqlite:///{(Path(tmp.name) / 'receipts.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)

    def _seed_application(self, application_id, profile_id="p1", target="MOCK"):
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
            with connection.begin():
                connection.execute(m.applications.insert().values(
                    id=application_id, job_id=f"job-{application_id}",
                    route_id=f"route-{application_id}", profile_id=profile_id,
                    profile_version="a" * 64, state="READY_TO_SUBMIT", target=target,
                    fact_ids=[], trace=[], document_version=1,
                    created_at="2026-12-24T00:00:00Z"))
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()

    def _audit_count(self, application_id="app-1"):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == rr.ACTION)).all())

    def test_receipt_context_skips_synthetic_and_rejects_malformed_contexts(self):
        self.assertIsNone(rr.receipt_context({"profile_id": "p1"}, JOB))
        self.assertEqual(rr.receipt_context(APP, JOB), CONTEXT)
        for application, job in (
            ({**APP, "target": "OTHER"}, JOB),
            ({**APP, "profile_id": ""}, JOB),
            ({**APP, "id": 5}, JOB),
            ({**APP, "id": ""}, JOB),
            (APP, {}),
            (APP, {"id": 1}),
            ("not-a-mapping", JOB),
        ):
            with self.subTest(application=application, job=job), \
                    self.assertRaises(ValueError):
                rr.receipt_context(application, job)

    def test_write_receipt_rejects_inconsistent_or_unknown_shapes(self):
        bad = [
            receipt(extra="x"),
            receipt(source="NOPE"),
            receipt(decision="MAYBE"),
            receipt(outcomes=[]),
            receipt(profile_version=""),
            receipt(profile_version=1),
            receipt(outcomes=[{"rule_id": "ok", "layer": "PROFILE",
                               "passed": True, "reason": "RULE_FAILED"}]),
            receipt(outcomes=[{"rule_id": "ok", "layer": "PROFILE",
                               "passed": False, "reason": None}]),
            receipt(outcomes=[{"rule_id": "bad id", "layer": "PROFILE",
                               "passed": True, "reason": None}]),
            receipt(outcomes=[{"rule_id": "ok", "layer": "OTHER",
                               "passed": True, "reason": None}]),
            receipt(outcomes=[{"rule_id": "ok", "layer": "PROFILE",
                               "passed": 1, "reason": None}]),
            receipt(outcomes=[{"rule_id": "ok", "layer": "PROFILE",
                               "passed": True, "reason": None, "extra": 1}]),
            receipt(decision=rr.DECISION_DENIED),
            receipt(decision=rr.DECISION_UNAVAILABLE),
            receipt(reason_codes=["not-allowed-with-allow"]),
            receipt(reason_codes="x"),
        ]
        with self.store.engine.begin() as connection:
            for value in bad:
                with self.subTest(receipt=repr(value)[:100]), \
                        self.assertRaises(ValueError):
                    rr.write_receipt(connection, CONTEXT, value)
        self.assertEqual(self._audit_count(), 0)

    def test_written_receipt_is_strictly_read_back_and_scoped(self):
        self._seed_application("app-1")
        self._seed_application("app-2", profile_id="p2")
        with self.store.engine.begin() as connection:
            valid_id = rr.write_receipt(connection, CONTEXT, receipt())
            # A malformed row for an owned application must be skipped, not coerced.
            connection.execute(m.audit.insert().values(
                id="malformed", entity_id="app-1", action=rr.ACTION,
                payload={"profile_id": "p1", "decision": "ALLOWED"},
                timestamp="2026-12-24T00:00:00Z"))
            # A valid snapshot pointing at another profile is never exposed here.
            connection.execute(m.audit.insert().values(
                id="foreign", entity_id="app-1", action=rr.ACTION,
                payload=rr._build_payload(
                    {**CONTEXT, "profile_id": "p2"}, receipt()),
                timestamp="2026-12-24T00:00:00Z"))
        with self.store.engine.connect() as connection:
            receipts = rr.list_receipts(connection, "p1")
            self.assertEqual([row["id"] for row in receipts], [valid_id])
            self.assertEqual(set(receipts[0]), {
                "id", "timestamp", "profile_id", "application_id", "job_id",
                "profile_version", "source", "decision", "outcomes",
                "reason_codes", "external_submission_enabled"})
            self.assertEqual(receipts[0]["outcomes"], receipt()["outcomes"])
            self.assertEqual(rr.list_receipts(connection, "p1", application_id="gap"), [])
            self.assertEqual(rr.list_receipts(connection, "p2"), [])
            for value in (0, 101, True, "5"):
                with self.subTest(limit=value), self.assertRaises(ValueError):
                    rr.list_receipts(connection, "p1", limit=value)
            with self.assertRaises(ValueError):
                rr.list_receipts(connection, "")


if __name__ == "__main__":
    unittest.main()
