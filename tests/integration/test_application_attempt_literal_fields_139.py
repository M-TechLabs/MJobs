"""Literal application-attempt history fields survive SQLite reopen (MJ-REQ-138)."""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services import audit_history  # noqa: F401 - register durable audit table
from services.applications.attempt_history import (
    AttemptConflict, EXECUTION_CONTEXT_OPENED, FINISHED, STARTED,
    finish_attempt, read_attempt_history, record_execution_context_opened,
    start_attempt,
)


class ApplicationAttemptLiteralFields139Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-attempt-literals-139-")
        self.addCleanup(self.temp.cleanup)
        self.url = f"sqlite:///{(Path(self.temp.name) / 'attempts.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        with self.store.engine.begin() as connection:
            upsert(connection, m.profiles, {
                "id": "profile", "name": "Synthetic User", "email": "user@example.test",
                "version": "profile-v1",
            })
            upsert(connection, m.companies, {
                "id": "company", "name": "Synthetic", "domain": "example.test",
            })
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

    def test_finished_attempt_preserves_all_eleven_literal_fields_after_reopen(self):
        attempt = self.start("literal-fields-normal")
        context_ref = record_execution_context_opened(
            self.store, attempt["id"], "application")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == attempt["id"]).values(
                    steps=["NAVIGATE:COMPLETED", "VALIDATE:COMPLETED"]))
        self.store.transition("application", ["PREPARED"], "FILLING")
        self.store.transition("application", ["FILLING"], "READY_TO_SUBMIT")
        self.store.transition("application", ["READY_TO_SUBMIT"], "DRY_RUN_COMPLETE")
        finish_attempt(self.store, attempt["id"], self.application())

        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        row = read_attempt_history(
            reopened, "profile", "application")["attempts"][0]
        with reopened.engine.connect() as connection:
            stored_attempt = connection.execute(select(m.attempts).where(
                m.attempts.c.id == attempt["id"])).mappings().one()
            events = connection.execute(select(
                m.audit.c.id, m.audit.c.action, m.audit.c.entity_id, m.audit.c.payload,
            ).where(m.audit.c.id.in_([
                identity("application-attempt-event-v1", STARTED, attempt["id"]),
                identity("application-attempt-event-v1", FINISHED, attempt["id"]),
                identity("application-attempt-event-v1", EXECUTION_CONTEXT_OPENED, attempt["id"]),
            ]))).mappings().all()
        by_action = {event["action"]: event for event in events}
        started = by_action[STARTED]["payload"]
        finished = by_action[FINISHED]["payload"]
        self.assertEqual(by_action[STARTED]["entity_id"], "application")
        self.assertEqual(by_action[FINISHED]["entity_id"], "application")

        stored_fields = {
            "attempt_id": stored_attempt["id"],
            "application_id": stored_attempt["application_id"],
            "route_id": started["snapshot"]["route_id"],
            "started_at": stored_attempt["started_at"],
            "finished_at": finished["finished_at"],
            "state": stored_attempt["state"],
            "browser_session": started["browser_session"],
            "adapter": started["adapter"],
            "current_step": finished["current_step"],
            "error_code": finished["error_code"],
            "confirmation": finished["confirmation"],
        }
        projected_fields = {key: row[key] for key in stored_fields}
        self.assertEqual(projected_fields, stored_fields)
        self.assertEqual(row["application_id"], "application")
        self.assertEqual(row["started_at"], stored_attempt["started_at"])
        self.assertEqual(row["state"], "DRY_RUN_COMPLETE")
        self.assertEqual(row["current_step"], "VALIDATE")
        self.assertIsNone(row["confirmation"])
        self.assertEqual(row["execution_context_ref"], context_ref)
        self.assertRegex(row["execution_context_ref"], r"^[0-9a-f]{32}$")

    def test_legacy_attempt_keeps_opaque_context_unknown(self):
        legacy_started_at = "2000-01-02T03:04:05Z"
        with self.store.engine.begin() as connection:
            connection.execute(m.attempts.insert().values(
                id="legacy-without-start-receipt", application_id="application",
                state="DRY_RUN_COMPLETE", steps=[], started_at=legacy_started_at,
            ))

        row = read_attempt_history(
            self.store, "profile", "application")["attempts"][0]
        self.assertEqual(row["attempt_id"], "legacy-without-start-receipt")
        self.assertEqual(row["application_id"], "application")
        self.assertEqual(row["started_at"], legacy_started_at)
        self.assertTrue(row["legacy_metadata"])
        self.assertIsNone(row["execution_context_ref"])

    def test_mismatched_application_receipt_refusal_is_read_only(self):
        attempt = self.start("literal-fields-wrong-application")
        before = read_attempt_history(
            self.store, "profile", "application")["attempts"]
        audit_count = self.store.count("audit_events")
        attempt_count = self.store.count("application_attempts")

        with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ATTEMPT_SCOPE_MISMATCH"):
            record_execution_context_opened(self.store, attempt["id"], "another-application")

        self.assertEqual(self.store.count("audit_events"), audit_count)
        self.assertEqual(self.store.count("application_attempts"), attempt_count)
        after = read_attempt_history(
            self.store, "profile", "application")["attempts"]
        self.assertEqual(after, before)
        self.assertIsNone(after[0]["execution_context_ref"])
