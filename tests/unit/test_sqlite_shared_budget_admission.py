"""Synthetic SQLite checks for shared AI monetary budget holds.

Everything here runs in ephemeral SQLite files inside temporary directories.
No provider, network, credential, or service process is involved.
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text

from services.ai.shared_admission import (
    AdmissionBudget, AdmissionLimitScope, SharedAdmissionRejected,
    SharedAdmissionUnavailableError, SharedBudgetRejected,
)
from services.ai import shared_admission_store
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _budget_holds, _budget_metadata, _budget_totals, _leases,
)


ROOT = Path(__file__).resolve().parents[2]
WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))
TEN_USD = 10_000_000
SIX_USD = 6_000_000
THREE_USD = 3_000_000


def _budget(liability=SIX_USD, workspace=TEN_USD, provider=None):
    return AdmissionBudget(liability_micros=liability,
                           workspace_ceiling_micros=workspace,
                           provider_ceiling_micros=provider)


class SharedBudgetAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "budget.sqlite3"
        self.engine = self._engine()
        SQLAlchemySharedAdmissionAuthority.create_test_schema(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.directory.cleanup()

    def _engine(self):
        return create_engine("sqlite:///" + self.path.as_posix(), connect_args={"timeout": 5})

    def acquire(self, token, *, budget=None, limits=WIDE, provider="openai",
                lease_seconds=30, timeout=0, authority=None):
        authority = authority or self.authority
        return authority.acquire(
            workspace_id="workspace-fixture", provider=provider, owner_token=token,
            timeout_seconds=timeout, lease_seconds=lease_seconds, limits=limits,
            rate_window_seconds=60, cancellation_event=None, budget=budget,
        )

    def totals(self, engine=None):
        engine = engine or self.engine
        with engine.connect() as connection:
            rows = connection.execute(select(_budget_totals)).mappings().all()
        return {row["scope_key"]: (row["settled_micros"], row["held_micros"]) for row in rows}

    def holds(self, engine=None):
        engine = engine or self.engine
        with engine.connect() as connection:
            rows = connection.execute(select(_budget_holds)).mappings().all()
        return sorted((row["owner_token"], row["state"], row["settled_micros"]) for row in rows)

    def _single_workspace_held(self, engine=None):
        held = [held for _settled, held in self.totals(engine).values()]
        self.assertEqual(len(held), 1)
        return held[0]

    def test_second_actor_is_denied_before_any_provider_lease_when_budget_would_oversubscribe(self):
        self.acquire("owner-a", budget=_budget())
        with self.assertRaises(SharedBudgetRejected) as caught:
            self.acquire("owner-b", budget=_budget())
        self.assertEqual(caught.exception.scope, "workspace")
        self.assertEqual(caught.exception.ceiling_micros, TEN_USD)
        self.assertEqual(caught.exception.committed_micros, SIX_USD)
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        self.assertEqual(self.holds(), [("owner-a", "held", None)])

    def test_pre_dispatch_release_refunds_liability_for_the_next_actor(self):
        lease = self.acquire("owner-a", budget=_budget())
        lease.release()
        self.assertEqual(self._single_workspace_held(), 0)
        self.assertEqual(self.holds(), [("owner-a", "refunded", None)])
        self.acquire("owner-b", budget=_budget())
        self.assertEqual(self._single_workspace_held(), SIX_USD)

    def test_dispatched_release_without_settlement_keeps_liability_uncertain(self):
        lease = self.acquire("owner-a", budget=_budget())
        lease.mark_dispatched()
        lease.release()
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        self.assertEqual(self.holds(), [("owner-a", "uncertain", None)])
        with self.assertRaises(SharedBudgetRejected):
            self.acquire("owner-b", budget=_budget())

    def test_verified_settlement_charges_actual_cost_and_frees_the_difference(self):
        lease = self.acquire("owner-a", budget=_budget())
        lease.mark_dispatched()
        lease.settle(2_000_000)
        self.assertEqual(list(self.totals().values()), [(2_000_000, 0)])
        self.assertEqual(self.holds(), [("owner-a", "settled", 2_000_000)])
        self.acquire("owner-b", budget=_budget())
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        with self.assertRaises(SharedBudgetRejected) as caught:
            self.acquire("owner-c", budget=_budget())
        self.assertEqual(caught.exception.committed_micros, 8_000_000)

    def test_settlement_requires_dispatch_and_verified_integer_micros(self):
        lease = self.acquire("owner-a", budget=_budget())
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.settle(1)
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        lease.mark_dispatched()
        for invalid in (True, 1.5, -1, "1", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                lease.settle(invalid)
        self.assertEqual(self.holds(), [("owner-a", "held", None)])

    def test_overage_settlement_records_full_cost_and_blocks_the_scope(self):
        lease = self.acquire("owner-a", budget=_budget())
        lease.mark_dispatched()
        lease.settle(9_000_000)
        self.assertEqual(self.totals() and next(iter(self.totals().values())),
                         (9_000_000, 0))
        self.assertEqual(self.holds(), [("owner-a", "over_liability", 9_000_000)])
        with self.assertRaises(SharedBudgetRejected):
            self.acquire("owner-b", budget=_budget())
        # Even a small liability that would fit the remaining ceiling is
        # refused while an over-liability hold blocks the scope.
        with self.assertRaises(SharedBudgetRejected):
            self.acquire("owner-c", budget=_budget(liability=1_000_000))
        self.assertEqual(holds := self.holds(), [("owner-a", "over_liability", 9_000_000)])
        self.assertEqual(next(iter(self.totals().values())), (9_000_000, 0))

    def test_provider_ceiling_is_independent_of_other_provider_scopes(self):
        budget = _budget(liability=SIX_USD, workspace=100 * TEN_USD, provider=TEN_USD)
        self.acquire("owner-a", budget=budget, provider="openai")
        with self.assertRaises(SharedBudgetRejected) as caught:
            self.acquire("owner-b", budget=budget, provider="openai")
        self.assertEqual(caught.exception.scope, "provider")
        self.acquire("owner-c", budget=budget, provider="anthropic")

    def test_budget_rejection_and_rate_rejection_leave_no_partial_hold(self):
        # The budget is admitted, then the workspace rate token refuses. The
        # committed hold written earlier in that transaction must roll back.
        rate_limited = (AdmissionLimitScope("workspace", 8, 1), AdmissionLimitScope("provider", 8, None))
        big = _budget(liability=SIX_USD, workspace=100 * TEN_USD)
        # Keep both admissions in one known window. Without a controlled clock,
        # a worker scheduling pause across a minute boundary admits owner-b.
        with patch.object(shared_admission_store, "_database_time", return_value=120.0):
            self.acquire("owner-a", budget=big, limits=rate_limited)
            with self.assertRaises(SharedAdmissionRejected) as caught:
                self.acquire("owner-b", budget=big, limits=rate_limited)
        self.assertEqual(caught.exception.kind, "rate")
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        self.assertEqual(self.holds(), [("owner-a", "held", None)])

    def test_duplicate_attempt_identity_does_not_double_hold_budget(self):
        self.acquire("owner-a", budget=_budget())
        with self.assertRaises(SharedAdmissionUnavailableError):
            self.acquire("owner-a", budget=_budget())
        self.assertEqual(self._single_workspace_held(), SIX_USD)
        self.assertEqual(self.holds(), [("owner-a", "held", None)])

    def _lease_phase(self, token):
        with self.engine.connect() as connection:
            return tuple(connection.execute(select(_leases.c.state, _leases.c.expires_at).where(
                _leases.c.owner_token == token)).one())

    def _assert_lease_phase(self, token, expected, phase):
        actual = self._lease_phase(token)
        self.assertEqual(actual, expected,
                         f"Unexpected lease phase after {phase}: "
                         f"owner={token} state={actual[0]} expires_at={actual[1]}")

    def test_expired_pre_dispatch_attempt_is_refunded_and_stale_owner_cannot_settle(self):
        with patch.object(shared_admission_store, "_database_time", return_value=100.0) as clock:
            stale = self.acquire("owner-a", budget=_budget(), lease_seconds=0.05)
            self._assert_lease_phase("owner-a", ("active", 100.05), "acquire")
            # Equality is already too late, even before another owner recovers it.
            clock.return_value = 100.05
            with self.assertRaises(SharedAdmissionUnavailableError):
                stale.mark_dispatched()
            self.acquire("owner-b", budget=_budget())
            self.assertEqual(self._single_workspace_held(), SIX_USD)
            with self.assertRaises(SharedAdmissionUnavailableError):
                stale.mark_dispatched()
            with self.assertRaises(SharedAdmissionUnavailableError):
                stale.settle(1)
            self.assertIn(("owner-a", "refunded", None), self.holds())

    def test_expired_dispatched_attempt_keeps_budget_held_until_owner_finalizes(self):
        # Control the store's database clock so dispatch is definitely before
        # expiry and recovery is definitely after it, without wall-clock sleep.
        with patch.object(shared_admission_store, "_database_time", return_value=100.0) as clock:
            lease = self.acquire("owner-a", budget=_budget(), lease_seconds=0.05)
            self._assert_lease_phase("owner-a", ("active", 100.05), "acquire")
            clock.return_value = 100.049
            lease.mark_dispatched()
            self._assert_lease_phase("owner-a", ("dispatched", 100.05),
                                     "dispatch 1ms before expiry")
            clock.return_value = 101.0
            with self.assertRaises(SharedBudgetRejected):
                self.acquire("owner-b", budget=_budget())
            self.assertEqual(self._single_workspace_held(), SIX_USD)
            self.assertEqual(self.holds(), [("owner-a", "held", None)])
            lease.settle(4_000_000)
            self.assertEqual(list(self.totals().values()), [(4_000_000, 0)])
            self.acquire("owner-b", budget=_budget())
            self.assertEqual(list(self.totals().values()), [(4_000_000, SIX_USD)])

    def test_committed_budget_survives_reopen_of_the_same_database_file(self):
        lease = self.acquire("owner-a", budget=_budget())
        lease.mark_dispatched()
        lease.settle(4_000_000)
        self.engine.dispose()
        self.engine = self._engine()
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)
        self.assertEqual(list(self.totals().values()), [(4_000_000, 0)])
        self.acquire("owner-b", budget=_budget())
        with self.assertRaises(SharedBudgetRejected):
            self.acquire("owner-c", budget=_budget())

    def test_concurrent_actors_cannot_oversubscribe_a_fixed_fixture_budget(self):
        # Eight independent engines model eight actors sharing one file. Each
        # attempt needs 3 USD against a 10 USD workspace ceiling, so exactly
        # three may hold budget; the rest must be refused before any provider lease.
        actors = 8
        engines = [self._engine() for _ in range(actors)]
        barrier = threading.Barrier(actors)
        admitted, refused, other = [], [], []
        guard = threading.Lock()

        def run(index):
            authority = SQLAlchemySharedAdmissionAuthority(engines[index])
            barrier.wait()
            try:
                lease = self.acquire(f"owner-{index}", budget=_budget(liability=THREE_USD),
                                     timeout=5, authority=authority)
                with guard:
                    admitted.append(lease)
            except SharedBudgetRejected:
                with guard:
                    refused.append(index)
            except Exception as error:  # pragma: no cover - reported by assertion below
                with guard:
                    other.append(error)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(actors)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        try:
            self.assertEqual(other, [])
            self.assertEqual(len(admitted), 3)
            self.assertEqual(len(refused), 5)
            self.assertEqual(self._single_workspace_held(), 3 * THREE_USD)
        finally:
            for engine in engines:
                engine.dispose()


class SharedBudgetMigrationTests(unittest.TestCase):
    PREVIOUS = "20261214ms01"
    HEAD = "20261215ai02"

    def _snapshot(self, engine):
        with engine.connect() as connection:
            holds = connection.execute(text(
                "SELECT owner_token, scope_key, liability_micros, state, settled_micros "
                "FROM ai_budget_holds ORDER BY owner_token, scope_key")).all()
            totals = connection.execute(text(
                "SELECT scope_key, settled_micros, held_micros "
                "FROM ai_budget_scope_totals ORDER BY scope_key")).all()
        return [tuple(row) for row in holds], [tuple(row) for row in totals]

    def test_downgrade_refuses_any_retained_budget_row_and_allows_only_empty_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            url = "sqlite:///" + (Path(directory) / "migrated.db").as_posix()
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "migrations"))
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, self.HEAD)
                    names = set(inspect(engine).get_table_names())
                    self.assertTrue({"ai_budget_scope_totals", "ai_budget_holds"} <= names)
                    for table in ("ai_budget_scope_totals", "ai_budget_holds"):
                        expected = {c.name for c in _budget_metadata.tables[table].columns}
                        actual = {c["name"] for c in inspect(engine).get_columns(table)}
                        self.assertEqual(actual, expected, table)

                    retained_cases = {
                        "held liability": (
                            [("o1", "k1", 5, "held", None)], [("k1", 0, 5)]),
                        "uncertain liability": (
                            [("o2", "k1", 5, "uncertain", None)], [("k1", 0, 5)]),
                        "refunded history": (
                            [("o3", "k1", 5, "refunded", None)], [("k1", 0, 0)]),
                        "zero-cost settled audit row": (
                            [("o4", "k1", 5, "settled", 0)], [("k1", 0, 0)]),
                        "settled spend": (
                            [("o5", "k1", 5, "settled", 7)], [("k1", 7, 0)]),
                        "totals-only row": ([], [("k1", 0, 0)]),
                    }
                    for label, (holds, totals) in retained_cases.items():
                        with self.subTest(case=label):
                            with engine.begin() as connection:
                                for row in totals:
                                    connection.execute(text(
                                        "INSERT INTO ai_budget_scope_totals "
                                        "(scope_key, settled_micros, held_micros) "
                                        "VALUES (:k, :s, :h)"),
                                        {"k": row[0], "s": row[1], "h": row[2]})
                                for row in holds:
                                    connection.execute(text(
                                        "INSERT INTO ai_budget_holds (owner_token, scope_key, "
                                        "liability_micros, state, settled_micros) "
                                        "VALUES (:o, :k, :l, :s, :v)"),
                                        {"o": row[0], "k": row[1], "l": row[2],
                                         "s": row[3], "v": row[4]})
                            before = self._snapshot(engine)
                            with self.assertRaisesRegex(RuntimeError, "retained shared AI budget"):
                                command.downgrade(config, self.PREVIOUS)
                            self.assertEqual(self._snapshot(engine), before)
                            self.assertTrue({"ai_budget_holds", "ai_budget_scope_totals"}
                                            <= set(inspect(engine).get_table_names()))
                            with engine.begin() as connection:
                                connection.execute(text("DELETE FROM ai_budget_holds"))
                                connection.execute(text("DELETE FROM ai_budget_scope_totals"))

                    command.downgrade(config, self.PREVIOUS)
                    remaining = set(inspect(engine).get_table_names())
                    self.assertFalse({"ai_budget_holds", "ai_budget_scope_totals"} & remaining)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
