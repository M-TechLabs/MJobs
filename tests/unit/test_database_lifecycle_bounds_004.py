"""MJ-REQ-004 database connect/DNS/pre-ping/network/reset/recovery/finalization bounds."""
import sqlite3
from sqlite3 import dbapi2 as sqlite_dbapi
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import text

from packages.persistence import bounds as bounds_module
from packages.persistence.bounds import DatabaseOperationTimeout
from packages.persistence.store import Store
from services.applications.attempt_history import failure_code
from workers.operations import OperationControlUnavailable, check_cancelled


class _Control:
    """Owned sqlite3 connection subclass with explicit stall gates."""

    def __init__(self):
        self.stalls = {}
        self.close_count = 0
        self.close_event = threading.Event()
        self.lock = threading.Lock()

    def stall(self, name):
        entered = threading.Event()
        release = threading.Event()
        self.stalls[name] = (entered, release)
        return entered, release

    def unstall(self, name):
        entry = self.stalls.pop(name, None)
        if entry is not None:
            entry[1].set()

    def wait(self, name):
        entry = self.stalls.get(name)
        if entry is None:
            return
        entered, release = entry
        entered.set()
        release.wait(10)

    def connection_class(self):
        control = self

        class ControlledConnection(sqlite3.Connection):
            def cursor(self, *args, **kwargs):
                control.wait("cursor")
                return super().cursor(*args, **kwargs)

            def rollback(self):
                control.wait("rollback")
                return super().rollback()

            def commit(self):
                control.wait("commit")
                return super().commit()

            def close(self):
                try:
                    control.wait("close")
                    return super().close()
                finally:
                    with control.lock:
                        control.close_count += 1
                    control.close_event.set()

        return ControlledConnection


class DatabaseLifecycleBoundsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-db-bounds-")
        self.addCleanup(self.directory.cleanup)
        self.control = _Control()
        self.url = f"sqlite:///{(Path(self.directory.name) / 'bounds.db').as_posix()}"
        self.real_connect = sqlite_dbapi.connect

        def controlled_connect(*args, **kwargs):
            self.control.wait("connect")
            kwargs["factory"] = self.control.connection_class()
            return self.real_connect(*args, **kwargs)

        self.connect_patch = mock.patch.object(
            sqlite_dbapi, "connect", side_effect=controlled_connect,
        )
        self.connect_patch.start()
        self.store = Store(self.url)
        # LIFO cleanup: release stalls, dispose bounded engine, restore driver,
        # then remove the temporary database directory.
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.connect_patch.stop)
        self.addCleanup(self.store.engine.dispose)
        self.addCleanup(self._release_all_stalls)

    def _release_all_stalls(self):
        for entry in list(self.control.stalls.values()):
            entry[1].set()

    def _timeout_patch(self, name, value):
        patcher = mock.patch.object(bounds_module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_bounded(self, started, limit=1.5):
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, limit, f"operation blocked for {elapsed:.3f}s")

    def test_connect_and_dns_stall_is_bounded_and_late_connection_is_closed(self):
        self._timeout_patch("DATABASE_CONNECT_TIMEOUT_SECONDS", 0.3)
        entered, release = self.control.stall("connect")
        self.addCleanup(release.set)
        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            with self.store.engine.connect():
                self.fail("stalled connect must not yield a connection")
        self._assert_bounded(started)
        self.assertTrue(entered.wait(2), "connect stall was not entered")
        self.assertEqual(caught.exception.code, "DATABASE_CONNECT_TIMEOUT")
        self.assertIsNone(caught.exception.__cause__)

        # The stall is still active when the caller returns: a fresh recovery
        # attempt must not be able to reuse the blocked connection.
        release.set()
        self.assertTrue(self.control.close_event.wait(2),
                        "late-created connection was not closed")
        self.control.unstall("connect")
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(text("select 1")).scalar_one(), 1)

    def test_pre_ping_stall_is_bounded_and_pool_recovers_without_waiting(self):
        self.store.migrate()
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(text("select 1")).scalar_one(), 1)
        ping_entered, ping_release = self.control.stall("cursor")
        self.addCleanup(ping_release.set)
        self._timeout_patch("DATABASE_PING_TIMEOUT_SECONDS", 0.3)
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", 0.3)

        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            with self.store.engine.connect():
                self.fail("stalled pre-ping must not yield a connection")
        self._assert_bounded(started)
        self.assertTrue(ping_entered.wait(2), "pre-ping stall was not entered")
        self.assertEqual(caught.exception.code, "DATABASE_PING_TIMEOUT")
        self.assertEqual(self.control.close_count, 0,
                         "the blocked connection must not be closed concurrently")

        # Recovery: a new bounded connection works while the timed-out ping
        # worker is still blocked; the old connection is closed only later.
        self.control.stalls.pop("cursor", None)
        with self.store.engine.connect() as fresh:
            self.assertEqual(fresh.execute(text("select 1")).scalar_one(), 1)
        ping_release.set()
        self.assertTrue(self.control.close_event.wait(3),
                        "abandoned pre-ping connection was not closed")
        self.assertGreaterEqual(self.control.close_count, 1)

    def test_network_commit_stall_is_bounded_and_connection_is_condemned(self):
        self.store.migrate()
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", 0.3)
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", 0.3)
        entered, release = self.control.stall("commit")
        self.addCleanup(release.set)
        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            with self.store.engine.begin() as connection:
                connection.execute(text("select 1"))
        self._assert_bounded(started)
        self.assertTrue(entered.wait(2), "commit stall was not entered")
        self.assertEqual(caught.exception.code, "DATABASE_NETWORK_TIMEOUT")
        release.set()
        self.assertTrue(self.control.close_event.wait(2),
                        "timed-out commit connection was not closed late")
        self.control.unstall("commit")
        with self.store.engine.begin() as connection:
            connection.execute(text("select 1"))

    def test_explicit_rollback_stall_is_bounded_and_marks_connection_abandoned(self):
        self.store.migrate()
        self._timeout_patch("DATABASE_RESET_TIMEOUT_SECONDS", 0.3)
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", 0.3)
        connection = self.store.engine.connect()
        connection.execute(text("select 1"))
        entered, release = self.control.stall("rollback")
        self.addCleanup(release.set)
        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            connection.rollback()
        self._assert_bounded(started)
        self.assertTrue(entered.wait(2), "rollback stall was not entered")
        self.assertEqual(caught.exception.code, "DATABASE_RESET_TIMEOUT")
        # Closing a connection with an abandoned rollback cannot block again.
        closing = time.monotonic()
        connection.close()
        self._assert_bounded(closing, 0.8)
        release.set()
        self.assertTrue(self.control.close_event.wait(2),
                        "timed-out rollback connection was not closed late")
        self.control.unstall("rollback")
        with self.store.engine.connect() as recovered:
            self.assertEqual(recovered.execute(text("select 1")).scalar_one(), 1)

    def test_pool_reset_stall_does_not_block_connection_close(self):
        self.store.migrate()
        self._timeout_patch("DATABASE_RESET_TIMEOUT_SECONDS", 0.3)
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", 0.3)
        connection = self.store.engine.connect()
        entered, release = self.control.stall("rollback")
        self.addCleanup(release.set)
        started = time.monotonic()
        connection.close()
        self._assert_bounded(started)
        self.assertTrue(entered.wait(2), "pool reset stall was not entered")
        release.set()
        self.assertTrue(self.control.close_event.wait(2))
        self.control.unstall("rollback")
        with self.store.engine.connect() as recovered:
            self.assertEqual(recovered.execute(text("select 1")).scalar_one(), 1)

    def test_finalization_close_stall_is_bounded_and_dispose_recreates_bounded_pool(self):
        self.store.migrate()
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(text("select 1")).scalar_one(), 1)
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", 0.3)
        entered, release = self.control.stall("close")
        self.addCleanup(release.set)
        started = time.monotonic()
        self.store.engine.dispose()
        self._assert_bounded(started, 1.2)
        self.assertTrue(entered.wait(2), "close stall was not entered")
        self.assertIsNotNone(getattr(self.store.engine.pool, "_mjobs_database_bounds", None),
                             "dispose lost lifecycle bounds on the recreated pool")
        release.set()
        self.assertTrue(self.control.close_event.wait(2),
                        "late close after dispose did not finish")
        self.control.unstall("close")
        with self.store.engine.connect() as recovered:
            self.assertEqual(recovered.execute(text("select 1")).scalar_one(), 1)

    def test_control_read_connect_timeout_fails_closed_as_unavailable(self):
        self._timeout_patch("DATABASE_CONNECT_TIMEOUT_SECONDS", 0.3)
        entered, release = self.control.stall("connect")
        self.addCleanup(release.set)
        started = time.monotonic()
        with self.assertRaises(OperationControlUnavailable):
            check_cancelled(self.store, "missing-operation", 1)
        self._assert_bounded(started)
        self.assertTrue(entered.wait(2))
        self.control.unstall("connect")

    def test_database_timeout_has_fixed_safe_classification(self):
        error = DatabaseOperationTimeout("DATABASE_CONNECT_TIMEOUT")
        self.assertEqual(failure_code(error), "DATABASE_TIMEOUT")
        self.assertEqual(str(error), "DATABASE_CONNECT_TIMEOUT")
        self.assertNotIn("PRIVATE", failure_code(type("TimeoutError", (Exception,), {})()) or "")

    def test_postgres_session_timeouts_are_finite_and_configured_on_connect(self):
        statements = []

        class Cursor:
            def execute(self, statement):
                statements.append(statement)

            def close(self):
                pass

        class Connection:
            def cursor(self):
                return Cursor()

        postgres_store = Store("postgresql+psycopg://user:pass@example.invalid/db")
        self.addCleanup(postgres_store.engine.dispose)
        self.assertEqual(postgres_store.engine.pool._timeout, 1)
        self.assertEqual(postgres_store.database_bounds.backend, "postgresql")
        original_backend = postgres_store.database_bounds.backend
        postgres_store.database_bounds.backend = "postgresql"
        try:
            postgres_store.database_bounds._configure_new_connection(Connection())
        finally:
            postgres_store.database_bounds.backend = original_backend
        self.assertEqual(len(statements), 3)
        self.assertTrue(all(value >= 0 for value in (
            bounds_module.DATABASE_STATEMENT_TIMEOUT_MS,
            bounds_module.DATABASE_LOCK_TIMEOUT_MS,
            bounds_module.DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS,
        )))
        self.assertIn(str(bounds_module.DATABASE_STATEMENT_TIMEOUT_MS), statements[0])
        self.assertIn(str(bounds_module.DATABASE_LOCK_TIMEOUT_MS), statements[1])


if __name__ == "__main__":
    unittest.main()
