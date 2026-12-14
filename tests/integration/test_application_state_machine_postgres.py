"""Gated PostgreSQL oracle for MJ-REQ-137 expiry-recovery terminal preservation.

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

    def test_unset_url_skips_the_three_fixture_cases(self):
        fixture_tests = [
            name for name in dir(ApplicationExpiryRecoveryPostgresTests)
            if name.startswith("test_")
        ]
        self.assertEqual(len(fixture_tests), 3)
        self.assertEqual(
            bool(getattr(
                ApplicationExpiryRecoveryPostgresTests, "__unittest_skip__", False,
            )),
            not bool(POSTGRES_URL),
        )


@unittest.skipUnless(POSTGRES_URL, "Requires isolated disposable PostgreSQL")
class ApplicationExpiryRecoveryPostgresTests(unittest.TestCase):
    """Private-schema deferred-writer and terminal-preservation acceptance."""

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


if __name__ == "__main__":
    unittest.main()
