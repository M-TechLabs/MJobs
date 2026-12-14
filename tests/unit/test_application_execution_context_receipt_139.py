"""SQLite acceptance for opaque mock execution-context receipts (MJ-REQ-138)."""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services import audit_history  # noqa: F401 - register durable audit table
from services.applications.attempt_history import (
    AttemptConflict, finish_attempt, read_attempt_history,
    record_execution_context_opened, start_attempt,
)


class ExecutionContextReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.url = f"sqlite:///{(Path(self.temp.name) / 'receipts.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        with self.store.engine.begin() as connection:
            upsert(connection, m.profiles, {
                "id": "profile", "name": "Synthetic User", "email": "user@example.test",
                "version": "profile-v1",
            })
            upsert(connection, m.companies, {"id": "company", "name": "Synthetic", "domain": "example.test"})
            upsert(connection, m.jobs, {
                "id": "job", "company_id": "company", "requisition": "REQ-1",
                "title": "Synthetic Role", "description": "Fixture", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route", "job_id": "job", "company_id": "company",
                "provider": "mock-ats", "tenant": "synthetic", "requisition": "REQ-1",
                "url": "https://mock.invalid/apply/REQ-1",
            })
            upsert(connection, m.applications, {
                "id": "application", "job_id": "job", "route_id": "route",
                "profile_id": "profile", "profile_version": "profile-v1",
                "state": "PREPARED", "target": "MOCK", "fact_ids": [], "trace": [],
                "created_at": "2026-10-25T00:00:00Z", "submitted_at": None,
                "confirmation": None,
            })

    def application(self):
        return self.store.application("application")

    def start(self, request_id):
        with self.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == "route")).mappings().one())
        return start_attempt(self.store, self.application(), route, [],
                             request_id=request_id, submit=False)

    def test_two_attempt_receipts_are_immutable_opaque_and_profile_scoped(self):
        first = self.start("context-first")
        self.assertIsNone(read_attempt_history(
            self.store, "profile", "application")["attempts"][0]["execution_context_ref"])
        first_ref = record_execution_context_opened(self.store, first["id"], "application")
        with self.store.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "APPLICATION_EXECUTION_CONTEXT_OPENED_V1")).scalar_one()
        self.assertEqual(set(payload), {"schema_version", "attempt_id", "execution_context_ref"})
        finish_attempt(self.store, first["id"], self.application())
        second = self.start("context-second")
        self.assertEqual(record_execution_context_opened(
            self.store, first["id"], "application"), first_ref)
        second_ref = record_execution_context_opened(self.store, second["id"], "application")
        self.assertNotEqual(first_ref, second_ref)
        self.assertRegex(first_ref, r"^[0-9a-f]{32}$")
        self.assertEqual(self.store.count("audit_events"), 5)

        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        history = read_attempt_history(reopened, "profile", "application")["attempts"]
        refs = {row["attempt_id"]: row["execution_context_ref"] for row in history}
        self.assertEqual(refs, {first["id"]: first_ref, second["id"]: second_ref})
        with self.assertRaisesRegex(Exception, "APPLICATION_NOT_FOUND"):
            read_attempt_history(reopened, "other-profile", "application")

    def test_refused_attempt_has_no_execution_context_receipt(self):
        self.start("reserved")
        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ATTEMPT_IN_PROGRESS"):
            self.start("refused")
        history = read_attempt_history(self.store, "profile", "application")["attempts"]
        self.assertIsNone(history[0]["execution_context_ref"])
        self.assertEqual(len(history), 1)

    def test_terminal_attempt_without_receipt_cannot_insert_one(self):
        attempt = self.start("terminal-without-context")
        finish_attempt(self.store, attempt["id"], self.application())
        before = read_attempt_history(self.store, "profile", "application")["attempts"]
        audit_count = self.store.count("audit_events")

        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ATTEMPT_NOT_RUNNING"):
            record_execution_context_opened(self.store, attempt["id"], "application")

        self.assertEqual(self.store.count("audit_events"), audit_count)
        self.assertEqual(
            read_attempt_history(self.store, "profile", "application")["attempts"], before)
        self.assertIsNone(before[0]["execution_context_ref"])
