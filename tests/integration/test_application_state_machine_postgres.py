"""Gated PostgreSQL oracle for MJ-REQ-137 durable state transitions.

Never runs against a shared database. The supplied MJOBS_TEST_POSTGRES_URL
must pass the repository disposable-URL validator (PostgreSQL on localhost,
127.0.0.1 or ::1, database mjobs_test or mjobs_test_*, and no query
overrides) before any engine connection or schema action. Each case creates
and drops its own schema. Without that variable every fixture case is
skipped, and the offline validator cases still run without a server.
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from uuid import uuid4

from sqlalchemy import create_engine, select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services import audit_history  # noqa: F401 - register the audit table
from services.applications.attempt_history import (
    AttemptConflict,
    finish_attempt,
    start_attempt,
)
from services.applications.run_requests import queue_mock_run
from services.applications.state_machine import TERMINAL_STATES
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from workers.operations import recover_expired


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


class ApplicationExpiryRecoveryPostgresFixtureSafetyTests(unittest.TestCase):
    """Offline validator cases; none of these open an engine connection."""

    def test_rejects_non_disposable_targets_before_connecting(self):
        for value in (
            "sqlite:///test.db",
            "mysql://localhost/mjobs_test",
            "postgresql://localhost/mjobs",
            "postgresql://remote.example/mjobs_test",
            "postgresql://localhost/mjobs_test?host=remote.example",
            "postgresql://localhost/mjobs_test?service=production",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _disposable_postgres_url(value)

    def test_accepts_only_loopback_mjobs_test_forms(self):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            for database in ("mjobs_test", "mjobs_test_application_state"):
                with self.subTest(host=host, database=database):
                    url = _disposable_postgres_url(
                        f"postgresql://{host}/{database}")
                    self.assertEqual(url.get_backend_name(), "postgresql")
                    self.assertEqual(url.host, host.strip("[]"))
                    self.assertEqual(url.database, database)
                    self.assertFalse(url.query)

    def test_unset_url_skips_the_fixture_cases(self):
        fixture_tests = [
            name for name in dir(ApplicationExpiryRecoveryPostgresTests)
            if name.startswith("test_")
        ]
        self.assertEqual(len(fixture_tests), 6)
        self.assertEqual(
            bool(getattr(
                ApplicationExpiryRecoveryPostgresTests, "__unittest_skip__", False,
            )),
            not bool(POSTGRES_URL),
        )


@unittest.skipUnless(POSTGRES_URL, "Requires isolated disposable PostgreSQL")
class ApplicationExpiryRecoveryPostgresTests(unittest.TestCase):
    """Private-schema atomic-transition, replay and recovery acceptance."""

    def setUp(self):
        # Validate the supplied URL before any engine connection or schema action.
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "app_state_" + uuid4().hex
        self.admin = create_engine(url)
        with self.admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{self.schema}"')
        self.database_url = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -clock_timeout=5000 -cstatement_timeout=20000",
        }).render_as_string(hide_password=False)
        self.store = Store(self.database_url)
        m.metadata.create_all(self.store.engine)
        self.store.bind_workspace_mode("FIXTURE")
        self.application_id = "pg-expiry-application"
        with self.store.engine.begin() as connection:
            connection.execute(m.profiles.insert().values(
                id="pg-profile", name="Synthetic User",
                email="synthetic@example.test", version="pg-profile-v1",
            ))
            connection.execute(m.companies.insert().values(
                id="pg-company", name="Synthetic Employer",
                domain="pg-state.example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id="pg-job", company_id="pg-company", requisition="PG-1",
                title="Synthetic Role", description="Synthetic fixture",
                skills=[], location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id="pg-route", job_id="pg-job", company_id="pg-company",
                provider="mock-ats", tenant="pg-fixed", requisition="PG-1",
                url="https://mock.invalid/apply/PG-1",
            ))
            connection.execute(m.applications.insert().values(
                id=self.application_id, job_id="pg-job", route_id="pg-route",
                profile_id="pg-profile", profile_version="pg-profile-v1",
                state="FILLING", target="MOCK", fact_ids=[], trace=[],
                document_version=1, confirmation=None,
                created_at="2026-12-14T00:00:00Z", submitted_at=None,
            ))

    def tearDown(self):
        try:
            with self.admin.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{self.schema}" CASCADE')
        finally:
            self.store.engine.dispose()
            self.admin.dispose()

    def set_state(self, state):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(state=state, trace=[], confirmation=None, submitted_at=None))

    def application(self):
        return self.store.application(self.application_id)

    def route(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.routes).where(
                m.routes.c.id == "pg-route")).mappings().one())

    def audit_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.application_id,
            )).all())

    def attempt_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.attempts.c.id).where(
                m.attempts.c.application_id == self.application_id,
            )).all())

    def expire_apply_operation(self, identifier):
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=identifier, kind="APPLY_MOCK", entity_id=self.application_id,
                params={"submit": False, "run_contract_version": 1},
                state="RUNNING", error=None,
                updated_at="2000-01-01T00:00:00+00:00",
                attempt_count=1, current_step="PREPARING", progress=1,
                started_at="2000-01-01T00:00:00+00:00", completed_at=None,
                retry_count=0, recovery_metadata={}, cancel_requested=False,
                lease_expires_at="2000-01-01T00:00:00+00:00",
            ))

    def operation(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier)).mappings().one())

    def test_terminal_states_are_preserved_by_expiry_recovery(self):
        for terminal in sorted(TERMINAL_STATES):
            with self.subTest(terminal=terminal):
                self.set_state(terminal)
                identifier = f"pg-expired-{terminal.lower()}"
                self.expire_apply_operation(identifier)
                before = self.application()

                recover_expired(self.store)

                self.assertEqual(self.application(), before)
                operation = self.operation(identifier)
                if terminal == "CONFIRMED":
                    self.assertEqual(operation["state"], "COMPLETED")
                else:
                    self.assertEqual((operation["state"], operation["error"]),
                                     ("BLOCKED", "PRE_SUBMIT_REVIEW_REQUIRED"))

    def test_nonterminal_fill_recovers_to_review(self):
        self.set_state("FILLING")
        self.expire_apply_operation("pg-expired-filling")

        recover_expired(self.store)

        self.assertEqual(self.application()["state"], "REVIEW_REQUIRED")
        operation = self.operation("pg-expired-filling")
        self.assertEqual((operation["state"], operation["error"]),
                         ("BLOCKED", "PRE_SUBMIT_REVIEW_REQUIRED"))

    def test_deferred_terminal_writer_wins_over_expiry_recovery(self):
        """A terminal writer holding the row lock must not be clobbered by recovery."""
        self.set_state("FILLING")
        self.expire_apply_operation("pg-deferred-terminal")
        locked = threading.Event()

        def terminal_writer():
            with self.store.engine.connect() as connection:
                transaction = connection.begin()
                connection.execute(select(m.applications.c.id).where(
                    m.applications.c.id == self.application_id,
                ).with_for_update()).one()
                connection.execute(update(m.applications).where(
                    m.applications.c.id == self.application_id,
                ).values(state="FAILED", trace=["DEFERRED_TERMINAL_WRITER"]))
                locked.set()
                time.sleep(0.2)
                transaction.commit()

        writer = threading.Thread(target=terminal_writer, daemon=True)
        writer.start()
        self.assertTrue(locked.wait(5), "deferred writer never acquired the row lock")
        recover_expired(self.store)
        writer.join(5)
        self.assertFalse(writer.is_alive())
        self.assertEqual(self.application()["state"], "FAILED")

    def test_concurrent_transition_serializes_and_rejects_stale_writer(self):
        """Two engines racing commit one edge even when both targets stay legal."""
        self.set_state("PREPARED")
        start = threading.Barrier(2)
        outcomes = []
        outcomes_lock = threading.Lock()

        def writer(target, step):
            store = Store(self.database_url)
            try:
                start.wait(5)
                store.transition(
                    self.application_id, ["PREPARED"], target, step=step,
                )
                result = ("committed", target, "")
            except ValueError as error:
                result = ("rejected", target, str(error))
            except Exception as error:  # surfaced through the outcome assertion
                result = ("error", target, repr(error))
            finally:
                store.engine.dispose()
            with outcomes_lock:
                outcomes.append(result)

        threads = [
            threading.Thread(target=writer, args=("FILLING", "NAVIGATE")),
            threading.Thread(
                target=writer, args=("REVIEW_REQUIRED", "REVIEW_STOP"),
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(outcomes), 2)
        committed = [item for item in outcomes if item[0] == "committed"]
        rejected = [item for item in outcomes if item[0] == "rejected"]
        self.assertEqual(len(committed), 1, outcomes)
        self.assertEqual(len(rejected), 1, outcomes)
        self.assertIn("Unsafe application transition", rejected[0][2])
        winner = committed[0][1]
        row = self.application()
        self.assertEqual(row["state"], winner)
        self.assertEqual(
            row["trace"],
            ["NAVIGATE" if winner == "FILLING" else "REVIEW_STOP"],
        )
        self.assertEqual(self.audit_count(), 1)

    def test_stale_expected_state_is_rejected_without_durable_change(self):
        """A stale expected-state writer cannot clobber a committed transition."""
        self.set_state("PREPARED")
        self.store.transition(
            self.application_id, ["PREPARED"], "FILLING", step="NAVIGATE",
        )
        before = self.application()
        audits = self.audit_count()
        with self.assertRaisesRegex(
                ValueError, "Unsafe application transition"):
            self.store.transition(
                self.application_id, ["PREPARED"], "CANCELLED", step="CANCEL",
            )
        self.assertEqual(self.application(), before)
        self.assertEqual(self.audit_count(), audits)

    def test_restart_readback_and_replay_idempotence(self):
        """Reopen preserves state; duplicate mock SUBMIT requests never add a run."""
        self.set_state("PREPARED")
        receipt = {
            "receipt": "PG-SYNTHETIC-RECEIPT-137",
            "reference_number": "PG-SYNTHETIC-RECEIPT-137",
            "timestamp": "2026-12-24T00:00:00Z",
        }
        route = self.route()
        submit_reservation = start_attempt(
            self.store, self.application(), route, [], submit=True,
            request_id="pg-submit-replay-1",
        )
        self.assertEqual(
            submit_reservation["replayed"], False, submit_reservation,
        )
        self.assertEqual(self.attempt_count(), 1)
        self.store.transition(
            self.application_id, ["PREPARED"], "FILLING", step="NAVIGATE",
        )
        filling = self.application()
        audits = self.audit_count()
        # Exact same-state replay on a graph self-edge appends nothing.
        self.store.transition(
            self.application_id, ["FILLING"], "FILLING", step="NAVIGATE",
        )
        self.assertEqual(self.application(), filling)
        self.assertEqual(self.audit_count(), audits)
        self.store.transition(
            self.application_id, ["FILLING"], "READY_TO_SUBMIT",
            step="VALIDATE",
        )
        self.store.transition(
            self.application_id, ["READY_TO_SUBMIT"], "SUBMITTING",
            step="SUBMIT",
        )
        submitting = self.application()
        submit_audits = self.audit_count()
        # A stale duplicate SUBMIT request must be rejected, not replayed.
        with self.assertRaisesRegex(
                ValueError, "Unsafe application transition"):
            self.store.transition(
                self.application_id, ["READY_TO_SUBMIT"], "SUBMITTING",
                step="SUBMIT",
            )
        self.assertEqual(self.application(), submitting)
        self.assertEqual(self.audit_count(), submit_audits)
        self.store.transition(
            self.application_id, ["SUBMITTING"], "SUBMITTING", step="SUBMIT",
        )
        self.assertEqual(self.application(), submitting)
        self.assertEqual(self.audit_count(), submit_audits)
        self.store.transition(
            self.application_id, ["SUBMITTING"], "CONFIRMED",
            step="VERIFY_CONFIRMATION", confirmation=receipt,
        )
        finish_attempt(
            self.store, submit_reservation["id"], self.application(),
        )
        confirmed = self.application()
        confirmed_audits = self.audit_count()
        self.assertEqual(confirmed["state"], "CONFIRMED")
        self.assertEqual(confirmed["confirmation"], receipt)
        self.assertEqual(
            confirmed["trace"],
            ["NAVIGATE", "VALIDATE", "SUBMIT", "VERIFY_CONFIRMATION"],
        )
        # Replaying the original mock SUBMIT request creates no second attempt.
        submit_replay = start_attempt(
            self.store, self.application(), route, [], submit=True,
            request_id="pg-submit-replay-1",
        )
        self.assertEqual(
            submit_replay,
            {"id": submit_reservation["id"], "replayed": True},
        )
        self.assertEqual(self.attempt_count(), 1)
        self.assertEqual(self.audit_count(), confirmed_audits)
        # A fresh duplicate mock SUBMIT request is refused after CONFIRMED.
        with self.assertRaisesRegex(
                AttemptConflict, "APPLICATION_ALREADY_CONFIRMED"):
            queue_mock_run(
                self.store, "pg-profile", self.application_id,
                submit=True, request_id="pg-submit-replay-2",
            )
        self.assertEqual(self.attempt_count(), 1)
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(self.audit_count(), confirmed_audits)
        # A direct second SUBMIT transition is rejected without durable change.
        with self.assertRaisesRegex(
                ValueError, "Unsafe application transition"):
            self.store.transition(
                self.application_id, ["CONFIRMED"], "SUBMITTING",
                step="SUBMIT",
            )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)
        # Exact confirmed replay is a no-op; conflicting replay fails closed.
        self.store.transition(
            self.application_id, ["CONFIRMED"], "CONFIRMED",
            step="VERIFY_CONFIRMATION", confirmation=dict(receipt),
        )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)
        with self.assertRaisesRegex(
                ValueError, "Unsafe application transition"):
            self.store.transition(
                self.application_id, ["CONFIRMED"], "CONFIRMED",
                confirmation={"receipt": "PG-OTHER-RECEIPT"},
            )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)
        # A fresh engine reads back the committed state, receipt and audit.
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)
        self.store.transition(
            self.application_id, ["CONFIRMED"], "CONFIRMED",
            confirmation=dict(receipt),
        )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)
        with self.assertRaisesRegex(
                ValueError, "Unsafe application transition"):
            self.store.transition(
                self.application_id, ["CONFIRMED"], "PREPARED", step="REOPEN",
            )
        self.assertEqual(self.application(), confirmed)
        self.assertEqual(self.audit_count(), confirmed_audits)


if __name__ == "__main__":
    unittest.main()
