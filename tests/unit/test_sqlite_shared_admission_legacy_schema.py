"""Unbudgeted shared admission must work on a 20261213ai01 schema.

The optional budget tables arrive with 20261215ai02. Existing storage operations
must not require them unless a budget is actually requested.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, inspect

from services.ai import shared_admission_store
from services.ai.shared_admission import (
    AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _metadata,
)


WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))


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
        clock = [100.0]
        with patch.object(shared_admission_store, "_database_time",
                          side_effect=lambda _connection: clock[0]):
            self.acquire("owner-a", lease_seconds=0.05)
            clock[0] = 101.0
            recovered = self.acquire("owner-b")
            recovered.release()

    def test_expired_dispatched_recovery_does_not_need_budget_tables(self):
        clock = [100.0]
        with patch.object(shared_admission_store, "_database_time",
                          side_effect=lambda _connection: clock[0]):
            lease = self.acquire("owner-a", lease_seconds=0.05)
            lease.mark_dispatched()
            clock[0] = 101.0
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
