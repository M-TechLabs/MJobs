"""Real PostgreSQL proofs for shared AI monetary budget holds (opt-in only).

Set MJOBS_SHARED_ADMISSION_POSTGRES_URL to an explicitly disposable loopback
mjobs_test database to run these tests. Each test creates and drops its own
private schema. No provider transport, credential, or production database is
involved. Without the variable every test is skipped, and the skip is not a pass.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text

from fixtures.postgres_ci_template import disposable_url
from services.ai.shared_admission import (
    AdmissionBudget, AdmissionLimitScope, SharedAdmissionUnavailableError, SharedBudgetRejected,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _budget_holds, _budget_totals,
)


POSTGRES_URL = os.environ.get("MJOBS_SHARED_ADMISSION_POSTGRES_URL")
ROOT = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "20261214ms01"
BUDGET_REVISION = "20261215ai02"
TEN_USD = 10_000_000
SIX_USD = 6_000_000
THREE_USD = 3_000_000
WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))


def _budget(liability=SIX_USD, workspace=TEN_USD, provider=None):
    return AdmissionBudget(liability_micros=liability,
                           workspace_ceiling_micros=workspace,
                           provider_ceiling_micros=provider)


@unittest.skipUnless(
    POSTGRES_URL,
    "Set MJOBS_SHARED_ADMISSION_POSTGRES_URL to a disposable loopback mjobs_test database",
)
class SharedAIBudgetPostgreSQLTests(unittest.TestCase):
    """Independent pooled engines must observe one durable budget ledger."""

    def setUp(self):
        base = disposable_url(POSTGRES_URL)
        self.schema = "mjobs_budget_" + uuid4().hex
        self.schema_created = False
        self.admin = create_engine(base, hide_parameters=True, pool_pre_ping=True)
        self.engines = []
        self.addCleanup(self._cleanup)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.schema_created = True
        self.scoped = base.update_query_dict({
            "options": f"-csearch_path={self.schema} -clock_timeout=5000 -cstatement_timeout=30000",
        }).render_as_string(hide_password=False)
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", self.scoped.replace("%", "%%"))
        self.config = config
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped}):
            command.upgrade(config, BUDGET_REVISION)
        self.engine_a = self._engine()
        self.engine_b = self._engine()
        self.authority_a = SQLAlchemySharedAdmissionAuthority(self.engine_a)
        self.authority_b = SQLAlchemySharedAdmissionAuthority(self.engine_b)

    def _engine(self):
        engine = create_engine(self.scoped, hide_parameters=True, pool_pre_ping=True)
        self.engines.append(engine)
        return engine

    def _cleanup(self):
        for engine in self.engines:
            engine.dispose()
        try:
            if self.schema_created:
                with self.admin.begin() as connection:
                    connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
                self.schema_created = False
        finally:
            self.admin.dispose()

    def acquire(self, authority, token, *, budget, provider="openai-compatible",
                workspace="workspace-a", timeout=0.0):
        return authority.acquire(
            workspace_id=workspace, provider=provider, owner_token=token,
            timeout_seconds=timeout, lease_seconds=30.0, limits=WIDE,
            rate_window_seconds=1_000_000_000.0, cancellation_event=None, budget=budget,
        )

    def _totals(self):
        with self.engine_b.connect() as connection:
            return [tuple(row) for row in connection.execute(select(
                _budget_totals.c.settled_micros, _budget_totals.c.held_micros)).all()]

    def _holds(self):
        with self.engine_b.connect() as connection:
            return sorted(tuple(row) for row in connection.execute(select(
                _budget_holds.c.owner_token, _budget_holds.c.state,
                _budget_holds.c.settled_micros)).all())

    def test_migration_refuses_retained_history_and_allows_empty_rollback(self):
        with self.engine_a.begin() as connection:
            connection.execute(text(
                "INSERT INTO ai_budget_scope_totals (scope_key, settled_micros, held_micros) "
                "VALUES ('k', 0, 0)"))
            connection.execute(text(
                "INSERT INTO ai_budget_holds (owner_token, scope_key, liability_micros, state, "
                "settled_micros) VALUES ('o', 'k', 1, 'settled', 0)"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped}):
            with self.assertRaisesRegex(RuntimeError, "retained shared AI budget"):
                command.downgrade(self.config, PREVIOUS_REVISION)
        self.assertEqual(self._holds(), [("o", "settled", 0)])
        with self.engine_a.begin() as connection:
            connection.execute(text("DELETE FROM ai_budget_holds"))
            connection.execute(text("DELETE FROM ai_budget_scope_totals"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.scoped}):
            command.downgrade(self.config, PREVIOUS_REVISION)
        with self.engine_b.connect() as connection:
            present = connection.execute(text(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_name LIKE 'ai_budget_%'"
            ), {"schema": self.schema}).scalar_one()
        self.assertEqual(present, 0)

    def test_independent_connections_refuse_then_admit_after_pre_dispatch_refund(self):
        lease = self.acquire(self.authority_a, "owner-a", budget=_budget())
        with self.assertRaises(SharedBudgetRejected) as caught:
            self.acquire(self.authority_b, "owner-b", budget=_budget())
        self.assertEqual(caught.exception.committed_micros, SIX_USD)
        lease.release()
        self.assertEqual(self._totals(), [(0, 0)])
        self.acquire(self.authority_b, "owner-c", budget=_budget())
        self.assertEqual(self._totals(), [(0, SIX_USD)])

    def test_concurrent_independent_connections_do_not_oversubscribe_fixture_budget(self):
        actors = 6
        engines = [self._engine() for _ in range(actors)]
        barrier = threading.Barrier(actors)
        admitted, refused, other = [], [], []
        guard = threading.Lock()

        def run(index):
            authority = SQLAlchemySharedAdmissionAuthority(engines[index])
            barrier.wait()
            try:
                self.acquire(authority, f"owner-{index}", budget=_budget(liability=THREE_USD),
                             timeout=10.0)
                with guard:
                    admitted.append(index)
            except SharedBudgetRejected:
                with guard:
                    refused.append(index)
            except Exception as error:  # reported by the assertion below
                with guard:
                    other.append(error)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(actors)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertEqual(other, [])
        self.assertEqual(len(admitted), 3)
        self.assertEqual(len(refused), 3)
        self.assertEqual(self._totals(), [(0, 3 * THREE_USD)])

    def test_durable_dispatch_settlement_and_uncertainty_are_visible_across_connections(self):
        lease = self.acquire(self.authority_a, "owner-a", budget=_budget())
        lease.mark_dispatched()
        lease.settle(2_000_000)
        self.assertEqual(self._totals(), [(2_000_000, 0)])
        self.assertIn(("owner-a", "settled", 2_000_000), self._holds())
        self.acquire(self.authority_b, "owner-b", budget=_budget())
        with self.assertRaises(SharedBudgetRejected):
            self.acquire(self.authority_b, "owner-c", budget=_budget())

        uncertain = self.acquire(self.authority_a, "owner-d", budget=_budget(liability=1_000_000))
        uncertain.mark_dispatched()
        uncertain.release()
        self.assertIn(("owner-d", "uncertain", None), self._holds())
        with self.assertRaises(SharedAdmissionUnavailableError):
            uncertain.settle(1)
        with self.assertRaises(SharedBudgetRejected):
            self.acquire(self.authority_b, "owner-e", budget=_budget(liability=9_000_000))


if __name__ == "__main__":
    unittest.main()
