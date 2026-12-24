"""Focused SQLite durability checks for the shared admission authority."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event, select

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

    def test_rollover_dispatch_contention_charges_only_current_window_cap(self):
        limits = (AdmissionLimitScope("workspace", 10, 3),
                  AdmissionLimitScope("provider", 10, 2))
        now = [120.0]
        leases = []
        # This contention test asserts the rollover/refund outcome, not the
        # 0.25s production deadline. Give starved SQLite writers extra bounded
        # retry headroom on loaded runners without weakening the ledger checks.
        with patch.object(admission_store, "_database_time", side_effect=lambda _c: now[0]), \
                patch.object(admission_store, "_FINALIZATION_LOCK_TIMEOUT_SECONDS", 5.0):
            for index, provider in enumerate(("openai", "ollama", "local")):
                leases.append(self.authority.acquire(
                    workspace_id="rollover-workspace", provider=provider,
                    owner_token=f"rollover-owner-{index}", timeout_seconds=0,
                    lease_seconds=30, limits=limits, rate_window_seconds=5,
                    cancellation_event=None))

            # All three hold valid reservations from window 24. In window 25,
            # two are already charged, so only one may be charged even when
            # their finalization races.
            now[0] = 126.0
            for index, provider in enumerate(("current-a", "current-b")):
                current = self.authority.acquire(
                    workspace_id="rollover-workspace", provider=provider,
                    owner_token=f"rollover-current-{index}", timeout_seconds=0,
                    lease_seconds=30, limits=limits, rate_window_seconds=5,
                    cancellation_event=None)
                current.mark_dispatched()
            barrier = threading.Barrier(4)
            outcomes = []
            outcome_lock = threading.Lock()

            def dispatch(lease):
                barrier.wait(timeout=3)
                try:
                    lease.mark_dispatched()
                    outcome = "dispatched"
                except SharedAdmissionUnavailableError:
                    outcome = "refused"
                with outcome_lock:
                    outcomes.append(outcome)

            workers = [threading.Thread(target=dispatch, args=(lease,)) for lease in leases]
            for worker in workers:
                worker.start()
            barrier.wait(timeout=3)
            for worker in workers:
                worker.join(timeout=10)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(sorted(outcomes), ["dispatched", "refused", "refused"])

        with self.engine.connect() as connection:
            workspace_scope = admission_store._scope(
                admission_store._digest("workspace:rollover-workspace"), limits[0],
                admission_store._digest("provider:unused"))
            rates = connection.execute(select(_rates).where(
                _rates.c.scope_key == workspace_scope
            )).mappings().all()
            owner_states = connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token.like("rollover-owner-%")
            )).scalars().all()
        by_window = {row["window_id"]: row for row in rates}
        self.assertEqual(by_window[24]["reserved"], 0)
        self.assertEqual(by_window[24]["dispatched"], 0)
        self.assertEqual(by_window[25]["reserved"], 0)
        self.assertEqual(by_window[25]["dispatched"], 3)
        self.assertEqual(sorted(owner_states), ["dispatched", "released", "released"])

    def test_rollover_refusal_refunds_old_reservation_and_fails_closed(self):
        limits = (AdmissionLimitScope("workspace", 10, 2),
                  AdmissionLimitScope("provider", 10, 2))
        now = [120.0]
        with patch.object(admission_store, "_database_time", side_effect=lambda _c: now[0]):
            stale = self.authority.acquire(workspace_id="refund-workspace", provider="openai",
                owner_token="refund-old-owner", timeout_seconds=0, lease_seconds=30,
                limits=limits, rate_window_seconds=5, cancellation_event=None)
            now[0] = 126.0
            for index, provider in enumerate(("ollama", "local")):
                current = self.authority.acquire(workspace_id="refund-workspace", provider=provider,
                    owner_token=f"refund-current-{index}", timeout_seconds=0, lease_seconds=30,
                    limits=limits, rate_window_seconds=5, cancellation_event=None)
                current.mark_dispatched()
            with self.assertRaises(SharedAdmissionUnavailableError):
                stale.mark_dispatched()

        with self.engine.connect() as connection:
            stale_state = connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == "refund-old-owner")).scalar_one()
            stale_scopes = connection.execute(select(_lease_scopes.c.scope_key).where(
                _lease_scopes.c.owner_token == "refund-old-owner")).scalars().all()
            old_rows = connection.execute(select(_rates).where(
                _rates.c.scope_key.in_(stale_scopes), _rates.c.window_id == 24
            )).mappings().all()
            workspace_scope = admission_store._scope(
                admission_store._digest("workspace:refund-workspace"), limits[0],
                admission_store._digest("provider:unused"))
            current_workspace = connection.execute(select(_rates).where(
                _rates.c.scope_key == workspace_scope, _rates.c.window_id == 25
            )).mappings().first()
        self.assertEqual(stale_state, "released")
        self.assertTrue(all(row["reserved"] == 0 and row["dispatched"] == 0 for row in old_rows))
        # Finalization refused before transport and left the new window's
        # already consumed counters intact.
        self.assertIsNotNone(current_workspace)
        self.assertEqual(current_workspace["reserved"], 0)
        self.assertEqual(current_workspace["dispatched"], 2)
        with self.assertRaises(SharedAdmissionUnavailableError):
            stale.release()  # A committed refusal cannot be finalized twice.

    def test_rollover_refusal_retries_transient_lock_wait_and_refunds_reservation(self):
        limits = (AdmissionLimitScope("workspace", 10, 2),
                  AdmissionLimitScope("provider", 10, 2))
        now = [120.0]
        with patch.object(admission_store, "_database_time", side_effect=lambda _c: now[0]):
            stale = self.authority.acquire(workspace_id="retry-workspace", provider="openai",
                owner_token="retry-old-owner", timeout_seconds=0, lease_seconds=30,
                limits=limits, rate_window_seconds=5, cancellation_event=None)
            now[0] = 126.0
            for index, provider in enumerate(("ollama", "local")):
                current = self.authority.acquire(workspace_id="retry-workspace", provider=provider,
                    owner_token=f"retry-current-{index}", timeout_seconds=0, lease_seconds=30,
                    limits=limits, rate_window_seconds=5, cancellation_event=None)
                current.mark_dispatched()

            other_engine = create_engine(
                "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
                connect_args={"timeout": 5},
            )
            lock_ready = threading.Event()
            release_lock = threading.Event()
            attempts = []

            def hold_lock():
                connection = other_engine.connect()
                try:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                    lock_ready.set()
                    release_lock.wait(timeout=2)
                finally:
                    connection.rollback()
                    connection.close()

            def observe_begin(_connection, _cursor, statement, _parameters, _context, _many):
                if statement.strip().upper() == "BEGIN IMMEDIATE":
                    attempts.append(statement)
                    if len(attempts) >= 2:
                        # The first attempt timed out on the real write lock;
                        # release it so the retried attempt can commit the refund.
                        release_lock.set()

            blocker = threading.Thread(target=hold_lock)
            blocker.start()
            try:
                self.assertTrue(lock_ready.wait(timeout=2))
                event.listen(self.engine, "before_cursor_execute", observe_begin)
                try:
                    with self.assertRaises(SharedAdmissionUnavailableError):
                        stale.mark_dispatched()
                finally:
                    event.remove(self.engine, "before_cursor_execute", observe_begin)
                    release_lock.set()
            finally:
                blocker.join(timeout=5)
                other_engine.dispose()
            self.assertFalse(blocker.is_alive())
            self.assertGreaterEqual(len(attempts), 2)

        with self.engine.connect() as connection:
            stale_state = connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == "retry-old-owner")).scalar_one()
            stale_scopes = connection.execute(select(_lease_scopes.c.scope_key).where(
                _lease_scopes.c.owner_token == "retry-old-owner")).scalars().all()
            old_rows = connection.execute(select(_rates).where(
                _rates.c.scope_key.in_(stale_scopes), _rates.c.window_id == 24
            )).mappings().all()
        self.assertEqual(stale_state, "released")
        self.assertEqual(len(old_rows), 2)
        self.assertTrue(all(row["reserved"] == 0 and row["dispatched"] == 0 for row in old_rows))
        with self.assertRaises(SharedAdmissionUnavailableError):
            stale.release()

    def test_authority_clock_is_sampled_after_scope_fence(self):
        statements = []

        def record_statement(_connection, _cursor, statement, _parameters, _context, _many):
            statements.append(statement.casefold())

        original_clock = admission_store._database_time

        def assert_fenced_clock(connection):
            self.assertTrue(any("from ai_admission_scope_locks" in statement
                                for statement in statements))
            return original_clock(connection)

        event.listen(self.engine, "before_cursor_execute", record_statement)
        try:
            with patch.object(admission_store, "_database_time", side_effect=assert_fenced_clock):
                lease = self.acquire("clock-fence-owner")
                statements.clear()
                lease.mark_dispatched()
        finally:
            event.remove(self.engine, "before_cursor_execute", record_statement)

    def test_finalization_lock_wait_is_bounded_and_retryable(self):
        other_engine = create_engine(
            "sqlite:///" + str(Path(self.directory.name) / "admission.sqlite3"),
            connect_args={"timeout": 5},
        )
        lease = self.acquire("bounded-finalization-owner")
        blocker = other_engine.connect()
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            with self.assertRaises(SharedAdmissionUnavailableError):
                lease.mark_dispatched()
            self.assertLess(time.monotonic() - started, 4)  # below the 5 s busy timeout
            with self.engine.connect() as connection:
                self.assertEqual(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one(), 5000)
            with self.engine.connect() as connection:
                self.assertEqual(connection.execute(select(_leases.c.state).where(
                    _leases.c.owner_token == "bounded-finalization-owner")).scalar_one(), "active")
        finally:
            blocker.rollback()
            blocker.close()

        # A timed-out dispatch leaves its active reservation intact and can be
        # retried; a timed-out release preserves dispatched fail-closed state
        # until the exact owner retries completion.
        lease.mark_dispatched()
        blocker = other_engine.connect()
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(SharedAdmissionUnavailableError):
                lease.release()
            with self.engine.connect() as connection:
                self.assertEqual(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one(), 5000)
                self.assertEqual(connection.execute(select(_leases.c.state).where(
                    _leases.c.owner_token == "bounded-finalization-owner")).scalar_one(), "dispatched")
        finally:
            blocker.rollback()
            blocker.close()
        lease.release()
        with other_engine.connect() as connection:
            self.assertEqual(connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == "bounded-finalization-owner")).scalar_one(), "released")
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
            self.assertLess(time.monotonic() - started, 4)  # below the 5 s busy timeout

            cancelled = threading.Event()
            outcomes = []
            thread = threading.Thread(target=lambda: self._capture_unavailable(
                other, cancelled, outcomes))
            thread.start()
            time.sleep(0.06)
            cancelled.set()
            thread.join(timeout=10)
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
                owner_token="cancelled-owner", timeout_seconds=30, lease_seconds=5,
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
