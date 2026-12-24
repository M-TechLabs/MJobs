"""Unbudgeted shared admission must work on a 20261213ai01 schema.

The optional budget tables arrive with 20261215ai02. Existing storage operations
must not require them unless a budget is actually requested.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine, inspect

import services.ai.shared_admission_store as store_module
from services.ai.shared_admission import (
    AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _metadata,
)


WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))


class _ControlledDatabaseClock:
    """Real database time plus an explicit offset that tests advance deterministically."""

    def __init__(self, real_database_time):
        self._real = real_database_time
        self.offset = 0.0

    def __call__(self, connection):
        return self._real(connection) + self.offset

    def advance(self, seconds):
        self.offset += seconds


class LegacySchemaSharedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "legacy.sqlite3"
        self.engine = self._engine()
        # Exactly the 20261213ai01 table set: no ai_budget_* tables.
        _metadata.create_all(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.directory.cleanup()

    def _engine(self):
        return create_engine("sqlite:///" + self.path.as_posix(), connect_args={"timeout": 5})

    def _controlled_database_clock(self):
        clock = _ControlledDatabaseClock(store_module._database_time)
        patcher = mock.patch.object(store_module, "_database_time", new=clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    def acquire(self, token, *, lease_seconds=30, budget=None):
        return self.authority.acquire(
            workspace_id="workspace-fixture", provider="openai", owner_token=token,
            timeout_seconds=0, lease_seconds=lease_seconds, limits=WIDE,
            rate_window_seconds=60, cancellation_event=None, budget=budget,
        )

    def test_unbudgeted_acquire_dispatch_and_release_do_not_need_budget_tables(self):
        lease = self.acquire("owner-a")
        lease.mark_dispatched()
        lease.release()
        self.assertNotIn("ai_budget_holds", inspect(self.engine).get_table_names())

    def test_expired_pre_dispatch_recovery_does_not_need_budget_tables(self):
        self.acquire("owner-a", lease_seconds=0.05)
        time.sleep(0.1)
        recovered = self.acquire("owner-b")
        recovered.release()

    def test_expired_dispatched_recovery_does_not_need_budget_tables(self):
        # A real 0.05 s lease can lapse before mark_dispatched() on a slow runner.
        # Use a safe lease and advance the database clock to force expiry instead.
        clock = self._controlled_database_clock()
        lease = self.acquire("owner-a", lease_seconds=30)
        lease.mark_dispatched()
        clock.advance(60)
        one_slot = (AdmissionLimitScope("workspace", 1, None), AdmissionLimitScope("provider", 1, None))
        with self.assertRaises(SharedAdmissionRejected) as caught:
            self.authority.acquire(workspace_id="workspace-fixture", provider="openai",
                owner_token="owner-b", timeout_seconds=0, lease_seconds=30, limits=one_slot,
                rate_window_seconds=60, cancellation_event=None)
        # A dispatched owner keeps its slot until it finalizes; this is a real
        # concurrency refusal, not a missing-table error.
        self.assertEqual(caught.exception.kind, "concurrency")
        lease.release()
        self.acquire("owner-c").release()

    def test_requested_budget_on_legacy_schema_fails_closed_without_partial_state(self):
        from services.ai.shared_admission import AdmissionBudget
        with self.assertRaises(SharedAdmissionUnavailableError):
            self.acquire("owner-a", budget=AdmissionBudget(
                liability_micros=1_000_000, workspace_ceiling_micros=10_000_000))
        with self.engine.connect() as connection:
            count = connection.exec_driver_sql("SELECT count(*) FROM ai_admission_leases").scalar_one()
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
