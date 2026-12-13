"""Focused SQLite durability checks for the shared admission authority."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select

from services.ai.shared_admission import AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _lease_scopes, _leases, _rates,
)
import services.ai.shared_admission_store as admission_store


LIMITS = (AdmissionLimitScope("workspace", 1, 2), AdmissionLimitScope("provider", 1, 1))


class SQLiteSharedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.engine = create_engine(
            "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
            connect_args={"timeout": 5},
        )
        SQLAlchemySharedAdmissionAuthority.create_test_schema(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.directory.cleanup()

    def acquire(self, token, provider="openai"):
        return self.authority.acquire(workspace_id="workspace-fixture", provider=provider,
            owner_token=token, timeout_seconds=0, lease_seconds=5, limits=LIMITS,
            rate_window_seconds=60, cancellation_event=None)

    def test_reserved_rate_token_blocks_then_cancellation_releases(self):
        lease = self.acquire("owner-a")
        with self.assertRaises(SharedAdmissionRejected) as caught:
            self.acquire("owner-b")
        self.assertEqual(caught.exception.kind, "concurrency")
        lease.release()
        lease2 = self.acquire("owner-b")
        lease2.mark_dispatched()
        lease2.release()
        with self.assertRaises(SharedAdmissionRejected) as rate:
            self.acquire("owner-c")
        self.assertEqual(rate.exception.kind, "rate")

    def test_dispatched_lease_keeps_slot_until_release_and_rate_after_release(self):
        lease = self.acquire("owner-a")
        lease.mark_dispatched()
        with self.assertRaises(SharedAdmissionRejected) as caught:
            self.acquire("owner-b")
        self.assertEqual(caught.exception.kind, "concurrency")
        lease.release()
        with self.assertRaises(SharedAdmissionRejected) as rate:
            self.acquire("owner-c")
        self.assertEqual(rate.exception.kind, "rate")

    def test_expired_owner_recovers_capacity_and_stale_token_cannot_dispatch(self):
        lease = self.authority.acquire(workspace_id="workspace-fixture", provider="openai",
            owner_token="stale-owner", timeout_seconds=0, lease_seconds=0.05, limits=LIMITS,
            rate_window_seconds=60, cancellation_event=None)
        time.sleep(0.08)
        recovered = self.acquire("new-owner")
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.mark_dispatched()
        recovered.release()
        with self.assertRaises(SharedAdmissionUnavailableError):
            lease.release()

    def test_expired_dispatched_owner_stays_admitted_until_owner_finalizes(self):
        # Two independent engines model separate processes sharing one ledger.
        other_engine = create_engine(
            "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
            connect_args={"timeout": 5},
        )
        other_authority = SQLAlchemySharedAdmissionAuthority(other_engine)
        now = [120.0]
        try:
            with patch.object(admission_store, "_database_time", side_effect=lambda _c: now[0]):
                owner = self.authority.acquire(workspace_id="workspace-fixture", provider="openai",
                    owner_token="dispatched-owner", timeout_seconds=0, lease_seconds=5,
                    limits=LIMITS, rate_window_seconds=5, cancellation_event=None)
                owner.mark_dispatched()

                # An expired pre-dispatch reservation is recoverable and refunds
                # its reserved rate token.
                pre_dispatch = self.authority.acquire(workspace_id="pre-dispatch-workspace", provider="ollama",
                    owner_token="pre-dispatch-owner", timeout_seconds=0, lease_seconds=5,
                    limits=LIMITS, rate_window_seconds=5, cancellation_event=None)
                now[0] = 126.0
                replacement = other_authority.acquire(workspace_id="pre-dispatch-workspace", provider="ollama",
                    owner_token="replacement-owner", timeout_seconds=0, lease_seconds=5,
                    limits=LIMITS, rate_window_seconds=5, cancellation_event=None)
                replacement.release()

                # The rotated rate window does not prove that remote work ended.
                with self.assertRaises(SharedAdmissionRejected) as caught:
                    other_authority.acquire(workspace_id="workspace-fixture", provider="openai",
                        owner_token="blocked-owner", timeout_seconds=0, lease_seconds=5,
                        limits=LIMITS, rate_window_seconds=5, cancellation_event=None)
                self.assertEqual(caught.exception.kind, "concurrency")

                # Only the exact dispatched owner can finalize after expiry;
                # the consumed rate count remains consumed in its original window.
                stale = type(owner)(other_engine, "wrong-owner")
                with self.assertRaises(SharedAdmissionUnavailableError):
                    stale.release()
                owner.release()
                with self.assertRaises(SharedAdmissionUnavailableError):
                    stale.release()
                after_finalize = other_authority.acquire(workspace_id="workspace-fixture", provider="openai",
                    owner_token="after-finalize-owner", timeout_seconds=0, lease_seconds=5,
                    limits=LIMITS, rate_window_seconds=5, cancellation_event=None)
                after_finalize.release()

                with self.engine.connect() as connection:
                    dispatched_scopes = connection.execute(select(_lease_scopes.c.scope_key).where(
                        _lease_scopes.c.owner_token == "dispatched-owner")).scalars().all()
                    old_rate = connection.execute(select(_rates).where(
                        _rates.c.scope_key.in_(dispatched_scopes), _rates.c.window_id == 24
                    )).mappings().all()
                self.assertEqual(len(old_rate), 2)
                self.assertTrue(all(row["reserved"] == 0 for row in old_rate))
                self.assertTrue(all(row["dispatched"] == 1 for row in old_rate))
                with self.assertRaises(SharedAdmissionUnavailableError):
                    pre_dispatch.release()
        finally:
            other_engine.dispose()

    def test_owner_tokens_are_never_reusable(self):
        lease = self.acquire("unique-owner")
        lease.release()
        with self.assertRaises(SharedAdmissionUnavailableError):
            self.acquire("unique-owner")

    def test_held_write_lock_is_bounded_cancellable_and_recovers_without_reservations(self):
        other_engine = create_engine(
            "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
            connect_args={"timeout": 5},
        )
        other = SQLAlchemySharedAdmissionAuthority(other_engine)
        blocker = other_engine.connect()
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            with self.assertRaises(SharedAdmissionUnavailableError):
                other.acquire(workspace_id="workspace-fixture", provider="openai",
                    owner_token="deadline-owner", timeout_seconds=0.15, lease_seconds=5,
                    limits=LIMITS, rate_window_seconds=60)
            self.assertLess(time.monotonic() - started, 0.7)

            cancelled = threading.Event()
            outcomes = []
            thread = threading.Thread(target=lambda: self._capture_unavailable(
                other, cancelled, outcomes))
            thread.start()
            time.sleep(0.06)
            cancelled.set()
            thread.join(timeout=0.5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(outcomes, ["unavailable"])
            with other_engine.connect() as connection:
                self.assertEqual(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one(), 5000)
            with self.engine.connect() as connection:
                self.assertEqual(connection.execute(select(_leases.c.owner_token).where(
                    _leases.c.owner_token.in_(("deadline-owner", "cancelled-owner"))
                )).scalars().all(), [])
                self.assertEqual(connection.execute(select(_rates.c.reserved).where(
                    _rates.c.reserved != 0
                )).scalars().all(), [])
        finally:
            blocker.rollback()
            blocker.close()
        try:
            recovered = other.acquire(workspace_id="workspace-fixture", provider="openai",
                owner_token="recovered-owner", timeout_seconds=0.2, lease_seconds=5,
                limits=LIMITS, rate_window_seconds=60)
            recovered.release()
        finally:
            other_engine.dispose()

    @staticmethod
    def _capture_unavailable(authority, cancellation_event, outcomes):
        try:
            authority.acquire(workspace_id="workspace-fixture", provider="openai",
                owner_token="cancelled-owner", timeout_seconds=2, lease_seconds=5,
                limits=LIMITS, rate_window_seconds=60, cancellation_event=cancellation_event)
        except SharedAdmissionUnavailableError:
            outcomes.append("unavailable")

    def test_concurrent_connections_serialize_workspace_and_provider_limits(self):
        barrier = threading.Barrier(3)
        outcomes = []
        leases = []
        lock = threading.Lock()

        def claim(provider, owner):
            barrier.wait(timeout=3)
            try:
                lease = self.authority.acquire(workspace_id="workspace-fixture", provider=provider,
                    owner_token=owner, timeout_seconds=0, lease_seconds=5, limits=LIMITS,
                    rate_window_seconds=60, cancellation_event=None)
                result = "accepted"
                with lock:
                    leases.append(lease)
            except SharedAdmissionRejected:
                result = "rejected"
            except SharedAdmissionUnavailableError:
                # A zero-timeout loser may fail closed while the winner holds
                # SQLite's write lock before a concurrency count is readable.
                result = "rejected"
            with lock:
                outcomes.append(result)

        workers = [threading.Thread(target=claim, args=(provider, owner))
                   for provider, owner in (("openai", "thread-a"), ("ollama", "thread-b"))]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=3)
        for worker in workers:
            worker.join(timeout=5)
        self.assertEqual(sorted(outcomes), ["accepted", "rejected"])
        for lease in leases:
            lease.release()

    def test_ledger_contains_only_hashes_tokens_and_rate_state(self):
        lease = self.acquire("opaque-token")
        lease.release()
        with self.engine.connect() as connection:
            scopes = connection.execute(select(_lease_scopes.c.scope_key)).scalars().all()
            row = connection.execute(select(_leases)).mappings().one()
            rate = connection.execute(select(_rates)).mappings().all()
        self.assertTrue(all(len(scope) == 64 for scope in scopes))
        self.assertNotIn("workspace-fixture", repr(row))
        self.assertEqual(row["owner_token"], "opaque-token")
        self.assertEqual(len(rate), 2)


if __name__ == "__main__":
    unittest.main()
