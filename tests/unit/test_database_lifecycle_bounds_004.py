"""MJ-REQ-004 database connect/DNS/pre-ping/network/reset/recovery/finalization bounds."""
import gc
import sqlite3
from sqlite3 import dbapi2 as sqlite_dbapi
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import weakref

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import NoResultFound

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

        class ControlledCursor(sqlite3.Cursor):
            def execute(self, *args, **kwargs):
                if "worker_operations.cancel_requested" in args[0].lower():
                    control.wait("control_read")
                control.wait("execute")
                return super().execute(*args, **kwargs)

            def executemany(self, *args, **kwargs):
                control.wait("executemany")
                return super().executemany(*args, **kwargs)

            def fetchone(self):
                control.wait("fetchone")
                return super().fetchone()

            def fetchmany(self, *args):
                control.wait("fetchmany")
                return super().fetchmany(*args)

            def fetchall(self):
                control.wait("fetchall")
                return super().fetchall()

        class ControlledConnection(sqlite3.Connection):
            def execute(self, statement, *args, **kwargs):
                if statement == "PRAGMA foreign_keys=ON":
                    control.wait("foreign_keys")
                return super().execute(statement, *args, **kwargs)

            def cursor(self, *args, **kwargs):
                control.wait("cursor")
                kwargs.setdefault("factory", ControlledCursor)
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


class _OwnedLatch:
    """Deterministic test-owned gate for one coordinated lifecycle step."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def wait(self, timeout=5):
        self.entered.set()
        return self.release.wait(timeout)


class _ResultMarker:
    pass


def _return_result_marker():
    return _ResultMarker()


class _SqliteResource:
    def __init__(self, path):
        self.connection = sqlite3.connect(path)
        self.cursor = self.connection.execute("select 1")
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            self.cursor.close()
            self.connection.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class _SyntheticFailure(RuntimeError):
    pass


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
        # then remove the temporary database directory (registered above so it
        # also runs when Store setup fails).
        self.addCleanup(self.connect_patch.stop)
        self.addCleanup(self._dispose_store_engine)
        self.addCleanup(self._release_all_stalls)

    def _wait_for_bounded_pool_quiescent(self, pool, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with pool._condition:
                if not pool._jobs and pool._idle == pool._workers:
                    return True
            time.sleep(.01)
        return False

    def _release_all_stalls(self):
        for entry in list(self.control.stalls.values()):
            entry[1].set()
        # Released bounded workers may still be completing a late connection
        # close (for example after an ordinary control-read connect timeout).
        # Drain them before engine disposal and TemporaryDirectory cleanup so
        # pending work cannot recreate bounds.db during rmtree.
        bounds = getattr(self.store, "database_bounds", None)
        pool = getattr(bounds, "_pool_worker", None)
        if pool is not None and not self._wait_for_bounded_pool_quiescent(pool):
            self.fail("bounded database workers did not drain before fixture cleanup")

    def _dispose_store_engine(self):
        self.store.engine.dispose()
        bounds = getattr(self.store, "database_bounds", None)
        pool = getattr(bounds, "_pool_worker", None)
        if pool is not None and not self._wait_for_bounded_pool_quiescent(pool):
            self.fail("bounded database workers did not drain after engine disposal")

    def _timeout_patch(self, name, value):
        patcher = mock.patch.object(bounds_module, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_bounded(self, started, limit=1.5):
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, limit, f"operation blocked for {elapsed:.3f}s")

    def _wait_for_bounded_pool_idle(self, pool):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with pool._condition:
                if pool._idle == 1:
                    break
            time.sleep(.01)
        self.assertEqual(pool._idle, 1, "bounded pool worker did not become idle")

    def _count_bounded_dispatches(self):
        pool = self.store.database_bounds._pool_worker
        original_run = pool.run
        calls = []

        def counted(fn, timeout, **kwargs):
            calls.append(timeout)
            return original_run(fn, timeout, **kwargs)

        patcher = mock.patch.object(pool, "run", side_effect=counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_scope_expiry_before_first_statement_discards_raw_on_checkin(self):
        engine = self.store.engine
        bounds = self.store.database_bounds
        release = threading.Event()
        checked_out = []

        def work():
            with engine.connect() as connection:
                checked_out.append(connection.connection.dbapi_connection)
                release.wait(5)

        try:
            with self.assertRaises(DatabaseOperationTimeout):
                self.store.run_bounded(work, timeout=.3)
            self.assertEqual(len(checked_out), 1)
        finally:
            release.set()
        self.assertTrue(self._wait_for_bounded_pool_quiescent(bounds._pool_worker))
        self.assertEqual(self.control.close_count, 1)
        with engine.connect() as peer:
            self.assertIsNot(peer.connection.dbapi_connection, checked_out[0])
            self.assertEqual(peer.execute(text("select 1")).scalar_one(), 1)

    def test_first_checkout_in_scope_supports_sqlalchemy_default_queue_pool(self):
        engine = create_engine(self.url)
        self.addCleanup(engine.dispose)
        bounds = bounds_module.install_database_bounds(engine)

        def read():
            with engine.connect() as connection:
                return connection.exec_driver_sql("select 1").scalar_one()

        self.assertEqual(bounds.run_bounded(read), 1)

    def test_expiry_between_scope_return_and_publication_discards_result_checkout(self):
        engine = self.store.engine
        bounds = self.store.database_bounds
        pool = bounds._pool_worker
        run = pool.run
        publication = _OwnedLatch()
        result = []

        def delayed_publication(fn, timeout, **kwargs):
            if not isinstance(kwargs.get("completion"), bounds_module._DatabaseScope):
                return run(fn, timeout, **kwargs)

            def delayed():
                connection = fn()
                result.append(connection)
                publication.wait()
                return connection

            return run(delayed, timeout, **kwargs)

        with mock.patch.object(pool, "run", side_effect=delayed_publication):
            try:
                with self.assertRaises(DatabaseOperationTimeout):
                    self.store.run_bounded(engine.connect, timeout=.3)
                self.assertTrue(publication.entered.is_set())
                connection = result[0]
                self.addCleanup(connection.close)
                raw = connection.connection.dbapi_connection
                self.assertTrue(bounds._is_abandoned(raw))
            finally:
                publication.release.set()
            self.assertTrue(self._wait_for_bounded_pool_quiescent(pool))
        self.assertEqual(self.control.close_count, 1)
        with engine.connect() as peer:
            self.assertIsNot(peer.connection.dbapi_connection, raw)

    def test_late_unscoped_invalidation_retires_raw_epoch(self):
        self._timeout_patch("DATABASE_FINALIZE_TIMEOUT_SECONDS", .1)
        pool = self.store.database_bounds._pool_worker
        connection = self.store.engine.connect()
        self.addCleanup(connection.close)
        raw = connection.connection.dbapi_connection
        raw_id = id(raw)
        weak_raw = weakref.ref(raw)
        entered, release = self.control.stall("close")
        try:
            connection.invalidate()
            self.assertTrue(entered.is_set())
        finally:
            release.set()
        self.assertTrue(self._wait_for_bounded_pool_quiescent(pool))
        self.assertNotIn(raw_id, self.store.database_bounds._raw_epochs)
        del raw
        gc.collect()
        self.assertIsNone(weak_raw())

    def test_scope_expiry_does_not_wait_for_invalidation_listener(self):
        engine = self.store.engine
        work_release = threading.Event()
        listener = _OwnedLatch()
        caller_done = threading.Event()
        outcome = []

        def on_invalidate(*_args):
            listener.wait()

        def work():
            connection = engine.connect()
            self.addCleanup(connection.close)
            connection.exec_driver_sql("select 1").scalar_one()
            work_release.wait(5)
            return connection

        def caller():
            try:
                self.store.run_bounded(work, timeout=.15)
            except DatabaseOperationTimeout as error:
                outcome.append(error.code)
            finally:
                caller_done.set()

        event.listen(engine, "invalidate", on_invalidate)
        thread = threading.Thread(target=caller, daemon=True)
        thread.start()
        try:
            self.assertTrue(caller_done.wait(1), "invalidation listener delayed the caller")
            self.assertEqual(len(outcome), 1)
            work_release.set()
            self.assertTrue(listener.entered.wait(2))
            self.assertFalse(listener.release.is_set())
        finally:
            work_release.set()
            listener.release.set()
            thread.join(5)
            self.assertTrue(self._wait_for_bounded_pool_quiescent(
                self.store.database_bounds._pool_worker,
            ))
            event.remove(engine, "invalidate", on_invalidate)

    def test_nested_explicit_timeout_is_rejected_before_inner_work(self):
        inner = mock.Mock()
        with self.assertRaisesRegex(ValueError, "Explicit timeout is unsupported"):
            self.store.run_bounded(lambda: self.store.run_bounded(inner, timeout=.05))
        inner.assert_not_called()

    def test_idle_scope_expiry_after_ping_reports_scope_timeout(self):
        engine = self.store.engine
        with engine.connect():
            pass
        release = threading.Event()
        checked_out = threading.Event()

        def idle():
            with engine.connect():
                checked_out.set()
                release.wait(5)

        try:
            with self.assertRaisesRegex(DatabaseOperationTimeout, "^DATABASE_SCOPE_TIMEOUT$"):
                self.store.run_bounded(idle, timeout=.3)
            self.assertTrue(checked_out.is_set())
        finally:
            release.set()

    def test_store_profile_uses_one_bounded_dispatch_for_its_lifecycle_work(self):
        self.store.migrate()
        calls = self._count_bounded_dispatches()
        with self.assertRaises(NoResultFound):
            self.store.profile("missing-profile")
        self.assertEqual(
            len(calls), 1,
            "owned store profile lifecycle work must share one bounded dispatch",
        )

    def test_bounded_scope_uses_one_dispatch_and_fails_closed(self):
        self.store.migrate()
        calls = self._count_bounded_dispatches()

        def work():
            with self.store.engine.begin() as connection:
                first = connection.execute(text("select 1")).scalar_one()
                second = connection.execute(text("select 2")).scalar_one()
            return first + second

        self.assertEqual(self.store.run_bounded(work), 3)
        self.assertEqual(
            len(calls), 1,
            "scoped database work must use one bounded dispatch for all nested lifecycle calls",
        )

        def nested():
            with self.store.engine.connect() as connection:
                return connection.execute(text("select 4")).scalar_one()

        calls.clear()
        self.assertEqual(self.store.run_bounded(lambda: self.store.run_bounded(nested)), 4)
        self.assertEqual(len(calls), 1)

        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .1)
        self.control.close_event.clear()
        entered, release = self.control.stall("fetchone")
        self.addCleanup(release.set)

        def stalled():
            with self.store.engine.connect() as connection:
                return connection.execute(text("select 1")).scalar_one()

        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            self.store.run_bounded(stalled, timeout=1.5)
        self._assert_bounded(started, .5)
        self.assertEqual(caught.exception.code, "DATABASE_NETWORK_TIMEOUT")
        self.assertTrue(entered.wait(2), "scoped fetch stall was not entered")
        self.control.unstall("fetchone")
        release.set()
        self.assertTrue(
            self.control.close_event.wait(2),
            "late scoped connection was not closed after timeout",
        )
        with self.store.engine.connect() as fresh:
            self.assertEqual(fresh.execute(text("select 1")).scalar_one(), 1)

    def test_default_scope_budget_allows_slow_multi_statement_work(self):
        self.store.migrate()
        elapsed = 0.0

        def work():
            nonlocal elapsed
            with self.store.engine.begin() as connection:
                first = connection.execute(text("select 1")).scalar_one()
                elapsed += 11.0
                second = connection.execute(text("select 2")).scalar_one()
            return first + second

        with mock.patch.object(bounds_module, "time", SimpleNamespace(monotonic=lambda: elapsed)):
            self.assertEqual(self.store.run_bounded(work), 3)

    def test_slow_healthy_workspace_bind_and_profile_read_use_full_scope_budget(self):
        import copy
        from tests.integration.test_spine import PROFILE

        self.store.migrate()
        elapsed = 0.0
        remaining = 2

        def advance_after_execute(*_):
            nonlocal elapsed, remaining
            if remaining:
                elapsed += 6.0
                remaining -= 1

        event.listen(self.store.engine, "after_cursor_execute", advance_after_execute)
        self.addCleanup(event.remove, self.store.engine, "after_cursor_execute", advance_after_execute)
        calls = self._count_bounded_dispatches()
        with mock.patch.object(bounds_module, "time", SimpleNamespace(monotonic=lambda: elapsed)):
            self.assertEqual(self.store.bind_workspace_mode("PERSONAL")["operation_mode"], "PERSONAL")
            self.assertEqual(len(calls), 1)
            self.store.save_profile(copy.deepcopy(PROFILE))
            calls.clear()
            remaining = 2
            self.assertEqual(self.store.profile(PROFILE["id"])["id"], PROFILE["id"])
            self.assertEqual(remaining, 0)
            self.assertEqual(len(calls), 1)

    def test_scoped_connect_has_its_own_deadline_and_late_connection_is_closed(self):
        self._timeout_patch("DATABASE_CONNECT_TIMEOUT_SECONDS", .1)
        entered, release = self.control.stall("connect")
        self.addCleanup(release.set)

        def connect():
            with self.store.engine.connect():
                self.fail("stalled connect yielded a connection")

        started = time.monotonic()
        with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_CONNECT_TIMEOUT"):
            self.store.run_bounded(connect, timeout=1.5)
        self._assert_bounded(started, .75)
        self.assertTrue(entered.is_set())
        self.control.unstall("connect")
        self.assertTrue(self.control.close_event.wait(2))
        with self.store.engine.connect() as recovered:
            self.assertEqual(recovered.exec_driver_sql("select 1").scalar_one(), 1)

    def test_interrupted_scope_wait_discards_the_inflight_connection(self):
        self.store.migrate()
        entered, release = self.control.stall("fetchone")
        self.addCleanup(release.set)
        self.control.close_event.clear()
        inflight = []

        def read():
            with self.store.engine.connect() as connection:
                inflight.append(connection.connection.driver_connection)
                return connection.exec_driver_sql("select 1").scalar_one()

        def interrupt(_scope, _timeout):
            self.assertTrue(entered.wait(2))
            raise KeyboardInterrupt

        with mock.patch.object(bounds_module._DatabaseScope, "wait", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.store.run_bounded(read)

        self.control.stalls.pop("fetchone")
        with self.store.engine.connect() as fresh:
            self.assertIsNot(fresh.connection.driver_connection, inflight[0])
            self.assertEqual(fresh.exec_driver_sql("select 1").scalar_one(), 1)
        release.set()
        self.assertTrue(self.control.close_event.wait(2))

    def test_bounded_scope_commit_stall_fails_closed_and_pool_recovers(self):
        self.store.migrate()
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .1)
        self.control.close_event.clear()
        entered, release = self.control.stall("commit")
        self.addCleanup(release.set)

        def commit_work():
            with self.store.engine.begin() as connection:
                connection.execute(text("select 1")).scalar_one()

        started = time.monotonic()
        with self.assertRaises(DatabaseOperationTimeout) as caught:
            self.store.run_bounded(commit_work)
        self._assert_bounded(started, .5)
        self.assertEqual(caught.exception.code, "DATABASE_NETWORK_TIMEOUT")
        self.assertTrue(entered.wait(2), "scoped commit stall was not entered")
        self.control.unstall("commit")
        release.set()
        self.assertTrue(
            self.control.close_event.wait(2),
            "late scoped commit connection was not closed",
        )
        with self.store.engine.begin() as fresh:
            self.assertEqual(fresh.execute(text("select 1")).scalar_one(), 1)

    def test_slow_healthy_control_read_uses_one_bounded_dispatch(self):
        from datetime import UTC, datetime, timedelta
        from packages.persistence import models as m
        from packages.persistence.store import now

        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id="owned-control", kind="DISCOVER", entity_id="synthetic", params={},
                state="RUNNING", attempt_count=1, updated_at=now(),
                lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            ))
        calls = self._count_bounded_dispatches()
        elapsed = 0.0
        remaining = 2

        def advance_after_execute(*_):
            nonlocal elapsed, remaining
            if remaining:
                elapsed += 6.0
                remaining -= 1

        event.listen(self.store.engine, "after_cursor_execute", advance_after_execute)
        self.addCleanup(event.remove, self.store.engine, "after_cursor_execute", advance_after_execute)
        with mock.patch.object(bounds_module, "time", SimpleNamespace(monotonic=lambda: elapsed)):
            check_cancelled(self.store, "owned-control", 1)
        self.assertEqual(remaining, 0)
        self.assertEqual(
            len(calls), 1,
            "control read lifecycle work must share one bounded dispatch",
        )

    def test_bounded_pool_worker_releases_completed_job_result_before_waiting(self):
        pool = bounds_module.BoundedCallPool("test-result-retention", max_workers=1)
        result = pool.run(_return_result_marker, 1)
        reference = weakref.ref(result)
        self._wait_for_bounded_pool_idle(pool)
        del result
        gc.collect()
        self.assertIsNone(
            reference(),
            "idle bounded worker retained the completed job result",
        )

    def test_bounded_pool_exception_does_not_pin_sqlite_resources_while_idle(self):
        pool = bounds_module.BoundedCallPool("test-exception-retention", max_workers=1)
        path = Path(self.directory.name) / "exception-retention.db"
        references = []

        def failing():
            resource = _SqliteResource(path)
            references.append(weakref.ref(resource))
            raise _SyntheticFailure("synthetic")

        gc.collect()
        enabled = gc.isenabled()
        gc.disable()
        try:
            caught = False
            try:
                pool.run(failing, 1)
            except _SyntheticFailure:
                caught = True
            self.assertTrue(caught, "job exception was not propagated to the caller")
            self._wait_for_bounded_pool_idle(pool)
            self.assertIsNone(
                references[0](),
                "exception traceback retained SQLite resources while the worker waited",
            )
        finally:
            (gc.enable if enabled else gc.disable)()
            gc.collect()

    def test_bounded_pool_cancelled_exception_releases_sqlite_resources_while_idle(self):
        pool = bounds_module.BoundedCallPool("test-cancelled-exception", max_workers=1)
        path = Path(self.directory.name) / "cancelled-exception.db"
        latch = _OwnedLatch()
        self.addCleanup(latch.release.set)
        references = []
        entered = threading.Event()

        def late_failure():
            resource = _SqliteResource(path)
            references.append(weakref.ref(resource))
            entered.set()
            latch.release.wait(5)
            raise _SyntheticFailure("late")

        gc.collect()
        enabled = gc.isenabled()
        gc.disable()
        try:
            with self.assertRaises(bounds_module.BoundedCallTimeout):
                pool.run(late_failure, .05)
            self.assertTrue(entered.wait(3), "cancelled job did not enter its body")
            self.assertIsNotNone(references[0]())
            latch.release.set()
            self._wait_for_bounded_pool_idle(pool)
            self.assertIsNone(
                references[0](),
                "cancelled exception retained SQLite resources while the worker waited",
            )
        finally:
            (gc.enable if enabled else gc.disable)()
            gc.collect()

    def test_nested_scope_preserves_timeout_identity_and_cleans_inner_owned_connection(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        inner_pool = bounds_module.BoundedCallPool("test-nested-scope-inner", max_workers=1)
        inner_path = Path(self.directory.name) / "nested-inner-scope.db"
        inner_latch = _OwnedLatch()
        self.addCleanup(inner_latch.release.set)
        inner_cleaned = threading.Event()
        inner_errors = []
        inner_resources = []

        def inner_owned():
            resource = _SqliteResource(inner_path)
            inner_resources.append(resource)
            if not inner_latch.wait(5):
                raise RuntimeError("inner latch was not released")
            return resource

        def cleanup_inner(result, _failure):
            if result is not None:
                result.close()
            inner_cleaned.set()

        def outer_work():
            with self.store.engine.connect() as connection:
                value = connection.execute(text("select sum(x) from nested_rows")).scalar_one()
                try:
                    inner_pool.run(inner_owned, .05, on_late=cleanup_inner)
                except bounds_module.BoundedCallTimeout as error:
                    inner_errors.append(error)
                    inner_latch.release.set()
                    self.assertTrue(inner_cleaned.wait(3), "inner owned connection was not cleaned")
                    raise
                return value

        b_ready, b_release = threading.Event(), threading.Event()
        self.addCleanup(b_release.set)
        b_results = []

        def b_work():
            with self.store.engine.connect() as connection:
                value = connection.execute(text("select sum(x) from nested_rows")).scalar_one()
                b_ready.set()
                if not b_release.wait(5):
                    raise RuntimeError("peer latch was not released")
                return value

        def b_caller():
            try:
                b_results.append(self.store.run_bounded(b_work, timeout=3))
            except BaseException as error:
                b_results.append(error)

        thread_b = threading.Thread(target=b_caller, name="owned-nested-peer", daemon=True)
        self.addCleanup(lambda: thread_b.ident is not None and thread_b.join(5))
        thread_b.start()
        self.assertTrue(b_ready.wait(3), "peer bounded caller did not produce its result")
        caught = []
        try:
            self.store.run_bounded(outer_work, timeout=3)
        except BaseException as error:
            caught.append(error)
        finally:
            b_release.set()
            thread_b.join(5)
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(b_results, [6], "peer bounded result was not retained")
        self.assertEqual(len(inner_errors), 1)
        self.assertEqual(len(caught), 1)
        self.assertIs(
            caught[0], inner_errors[0],
            "nested bounded timeout identity was not preserved",
        )
        self.assertTrue(inner_cleaned.is_set(), "inner timed-out owned connection was not cleaned")
        self.assertTrue(inner_resources and inner_resources[0].closed)

    def test_nested_lifecycle_timeout_identity_preserves_outer_owned_connection(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        inner_pool = bounds_module.BoundedCallPool("test-nested-lifecycle-inner", max_workers=1)
        inner_path = Path(self.directory.name) / "nested-inner-lifecycle.db"
        inner_latch = _OwnedLatch()
        self.addCleanup(inner_latch.release.set)
        inner_cleaned = threading.Event()
        inner_errors = []
        inner_resources = []

        def inner_owned():
            resource = _SqliteResource(inner_path)
            inner_resources.append(resource)
            if not inner_latch.wait(5):
                raise RuntimeError("inner latch was not released")
            return resource

        def cleanup_inner(result, _failure):
            if result is not None:
                result.close()
            inner_cleaned.set()

        with self.store.engine.connect() as outer:
            raw = outer.connection.driver_connection
            self.addCleanup(self.store.database_bounds._release_abandoned, raw)
            outer_value = outer.execute(text("select sum(x) from nested_rows")).scalar_one()

            def nested_timeout_commit(_connection):
                try:
                    inner_pool.run(inner_owned, .05, on_late=cleanup_inner)
                except bounds_module.BoundedCallTimeout as error:
                    inner_errors.append(error)
                    inner_latch.release.set()
                    self.assertTrue(inner_cleaned.wait(3), "inner owned connection was not cleaned")
                    raise

            with mock.patch.object(type(raw), "commit", new=nested_timeout_commit):
                caught = []
                try:
                    self.store.engine.dialect.do_commit(raw)
                except BaseException as error:
                    caught.append(error)
            self.assertEqual(len(inner_errors), 1)
            self.assertEqual(len(caught), 1)
            self.assertIs(
                caught[0], inner_errors[0],
                "nested bounded timeout identity was not preserved by the lifecycle bound",
            )
            self.assertFalse(
                self.store.database_bounds._is_abandoned(raw),
                "nested bounded timeout condemned the outer owned connection",
            )
            self.assertEqual(
                outer.execute(text("select sum(x) from nested_rows")).scalar_one(),
                outer_value,
                "outer owned connection result was not retained",
            )
        self.assertTrue(inner_resources and inner_resources[0].closed)

    def test_inner_bounded_timeout_on_existing_scoped_connection_releases_only_its_work(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        inner_timeout = threading.Event()
        inner_finished = threading.Event()
        inner_outcome = []
        inner_errors = []
        outer_values = []

        def outer_work():
            with self.store.engine.connect() as outer_conn:
                before = outer_conn.execute(text("select sum(x) from nested_rows")).scalar_one()
                outer_values.append(("before", before))
                entered, release = self.control.stall("fetchone")
                thread = None
                try:
                    def inner_work():
                        try:
                            return outer_conn.execute(
                                text("select sum(x) from nested_rows"),
                            ).scalar_one()
                        except BaseException as error:
                            inner_errors.append(error)
                            raise
                        finally:
                            inner_finished.set()

                    def inner_caller():
                        try:
                            inner_outcome.append((
                                "OK", self.store.run_bounded(inner_work, timeout=.15),
                            ))
                        except BaseException as error:
                            inner_outcome.append((
                                "ERROR", type(error).__name__, getattr(error, "code", None),
                            ))
                        finally:
                            inner_timeout.set()

                    thread = threading.Thread(
                        target=inner_caller, name="owned-nested-scoped-inner", daemon=True,
                    )
                    thread.start()
                    self.assertTrue(
                        entered.wait(3),
                        "inner bounded call did not reach the existing scoped connection fetch",
                    )
                    self.assertTrue(inner_timeout.wait(3), "inner bounded call did not time out")
                    outer_values.append(("recorded_while_inner_pending", before))
                    with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_CONNECTION_BUSY"):
                        outer_conn.exec_driver_sql("select 9")
                    self.control.unstall("fetchone")
                    release.set()
                    self.assertTrue(
                        inner_finished.wait(3),
                        "inner operation did not finish late",
                    )
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                    after = outer_conn.execute(text("select sum(x) from nested_rows")).scalar_one()
                    outer_values.append(("after", after))
                    sentinel = _SyntheticFailure("genuine-inner-error")
                    genuine_caught = []

                    def genuine_inner():
                        try:
                            outer_conn.execute(text("select 1")).scalar_one()
                        finally:
                            raise sentinel

                    try:
                        self.store.run_bounded(genuine_inner)
                    except BaseException as error:
                        genuine_caught.append(error)
                    self.assertEqual(len(genuine_caught), 1)
                    self.assertIs(
                        genuine_caught[0], sentinel,
                        "genuine inner error identity was not preserved",
                    )
                    self.assertEqual(
                        outer_conn.execute(text("select sum(x) from nested_rows")).scalar_one(),
                        before,
                    )
                    return before
                finally:
                    self.control.unstall("fetchone")
                    release.set()
                    if thread is not None:
                        thread.join(3)

        self.assertEqual(self.store.run_bounded(outer_work, timeout=5), 6)
        self.assertEqual(
            inner_outcome,
            [("ERROR", "DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT")],
        )
        self.assertEqual(len(inner_errors), 1)
        self.assertIsInstance(inner_errors[0], DatabaseOperationTimeout)
        self.assertEqual(inner_errors[0].code, "DATABASE_NETWORK_TIMEOUT")
        self.assertEqual(
            outer_values,
            [("before", 6), ("recorded_while_inner_pending", 6), ("after", 6)],
        )
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(
            self.control.close_count, close_count_before,
            "inner timeout cleanup closed the outer-owned connection",
        )
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_outer_scope_release_preserves_open_connection_for_late_inner_timeout(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        inner_timeout = threading.Event()
        inner_finished = threading.Event()
        inner_outcome = []
        inner_errors = []
        outer_values = []
        outer_holder = {}
        peer_ready = threading.Event()
        peer_release = threading.Event()
        peer_outcome = []
        peer_holder = {}
        self.addCleanup(peer_release.set)
        self.addCleanup(self.control.unstall, "fetchone")
        try:
            def outer_work():
                outer_conn = self.store.engine.connect()
                outer_holder["connection"] = outer_conn
                before = outer_conn.execute(
                    text("select sum(x) from nested_rows"),
                ).scalar_one()
                outer_values.append(("before", before))
                entered, release = self.control.stall("fetchone")
                outer_holder["release"] = release

                def inner_work():
                    try:
                        return outer_conn.execute(
                            text("select sum(x) from nested_rows"),
                        ).scalar_one()
                    except BaseException as error:
                        inner_errors.append(error)
                        raise
                    finally:
                        inner_finished.set()

                def inner_caller():
                    try:
                        inner_outcome.append((
                            "OK", self.store.run_bounded(inner_work, timeout=.15),
                        ))
                    except BaseException as error:
                        inner_outcome.append((
                            "ERROR", type(error).__name__, getattr(error, "code", None),
                        ))
                    finally:
                        inner_timeout.set()

                thread = threading.Thread(
                    target=inner_caller, name="late-inner-borrower", daemon=True,
                )
                outer_holder["thread"] = thread
                thread.start()
                if not entered.wait(3):
                    raise RuntimeError(
                        "inner bounded call did not reach the scoped connection fetch",
                    )
                if not inner_timeout.wait(3):
                    raise RuntimeError("inner bounded call did not time out")
                outer_values.append(("outer_records_result", before))
                return before

            self.assertEqual(self.store.run_bounded(outer_work, timeout=5), 6)
            outer_conn = outer_holder["connection"]
            self.assertEqual(outer_values, [("before", 6), ("outer_records_result", 6)])
            self.assertFalse(outer_conn.invalidated)

            def peer_work():
                with self.store.engine.connect() as connection:
                    first = sum(connection.execute(
                        text("select x from nested_rows order by x"),
                    ).scalars().all())
                    peer_ready.set()
                    if not peer_release.wait(5):
                        raise RuntimeError("peer release latch timed out")
                    second = sum(connection.execute(
                        text("select x from nested_rows order by x"),
                    ).scalars().all())
                    return (first, second)

            def peer_caller():
                try:
                    peer_outcome.append((
                        "OK", self.store.run_bounded(peer_work, timeout=3),
                    ))
                except BaseException as error:
                    peer_outcome.append((
                        "ERROR", type(error).__name__, getattr(error, "code", None),
                    ))

            peer_thread = threading.Thread(
                target=peer_caller, name="distinct-peer-caller", daemon=True,
            )
            peer_holder["thread"] = peer_thread
            peer_thread.start()
            self.assertTrue(
                peer_ready.wait(3), "distinct peer caller did not hold its connection",
            )

            self.control.unstall("fetchone")
            outer_holder["release"].set()
            self.assertTrue(inner_finished.wait(3), "late inner callback did not finish")
            outer_holder["thread"].join(3)
            self.assertFalse(outer_holder["thread"].is_alive())
            self.assertEqual(
                inner_outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT")],
            )
            self.assertEqual(len(inner_errors), 1)
            self.assertIsInstance(inner_errors[0], DatabaseOperationTimeout)
            self.assertEqual(inner_errors[0].code, "DATABASE_NETWORK_TIMEOUT")
            self.assertFalse(
                outer_conn.invalidated,
                "late inner timeout invalidated the outer caller's checked-out connection",
            )
            outer_raw = outer_conn.connection.dbapi_connection
            self.assertIsNotNone(
                self.store.database_bounds._scope_owner(outer_raw),
                "late inner timeout dropped ownership of the checked-out outer connection",
            )
            outer_values.append((
                "after_late_inner", outer_conn.execute(
                    text("select sum(x) from nested_rows"),
                ).scalar_one(),
            ))
            self.assertEqual(outer_values[-1], ("after_late_inner", 6))
            self.assertEqual(
                len(self.store.database_bounds._scope_owners), 2,
                "late inner timeout dropped checked-out connection ownership",
            )
            self.assertEqual(
                self.control.close_count, close_count_before,
                "late inner timeout closed the outer-owned connection",
            )
            peer_release.set()
            peer_thread.join(5)
            self.assertFalse(peer_thread.is_alive())
            self.assertEqual(peer_outcome, [("OK", (6, 6))])
            self.assertEqual(
                len(self.store.database_bounds._scope_owners), 1,
                "peer checkin did not release only its own scope ownership",
            )
        finally:
            self.control.unstall("fetchone")
            release = outer_holder.get("release")
            if release is not None:
                release.set()
            peer_release.set()
            thread = outer_holder.get("thread")
            if thread is not None:
                thread.join(3)
            peer_thread = peer_holder.get("thread")
            if peer_thread is not None:
                peer_thread.join(3)
            connection = outer_holder.get("connection")
            if connection is not None:
                connection.close()
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_cross_thread_checkin_cannot_let_stale_scope_invalidate_peer_checkout(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        inner_timeout = threading.Event()
        inner_finished = threading.Event()
        checked_in = threading.Event()
        peer_ready = threading.Event()
        peer_release = threading.Event()
        finish_outer = threading.Event()
        inner_outcome = []
        inner_errors = []
        peer_outcome = []
        outer_values = []
        outer_holder = {}
        peer_holder = {}
        self.addCleanup(finish_outer.set)
        self.addCleanup(peer_release.set)
        self.addCleanup(self.control.unstall, "fetchone")
        try:
            def outer_work():
                outer_conn = self.store.engine.connect()
                outer_holder["connection"] = outer_conn
                outer_raw = outer_conn.connection.dbapi_connection
                outer_holder["raw"] = outer_raw
                before = outer_conn.execute(
                    text("select sum(x) from nested_rows"),
                ).scalar_one()
                outer_values.append(("before", before))
                entered, release = self.control.stall("fetchone")
                outer_holder["release"] = release

                def inner_work():
                    try:
                        return outer_conn.execute(
                            text("select sum(x) from nested_rows"),
                        ).scalar_one()
                    except BaseException as error:
                        inner_errors.append(error)
                        raise
                    finally:
                        inner_finished.set()

                def inner_caller():
                    try:
                        inner_outcome.append((
                            "OK", self.store.run_bounded(inner_work, timeout=.15),
                        ))
                    except BaseException as error:
                        inner_outcome.append((
                            "ERROR", type(error).__name__, getattr(error, "code", None),
                        ))
                    finally:
                        inner_timeout.set()

                inner_thread = threading.Thread(
                    target=inner_caller, name="nested-borrower", daemon=True,
                )
                outer_holder["inner_thread"] = inner_thread
                inner_thread.start()
                if not entered.wait(3):
                    raise RuntimeError("nested borrowed call did not reach its fetch")
                if not inner_timeout.wait(3):
                    raise RuntimeError("nested borrowed call did not time out")

                def closer():
                    try:
                        outer_conn.close()
                    except BaseException as error:
                        outer_holder["close_error"] = error
                    finally:
                        outer_holder["closed"] = True
                        checked_in.set()

                closer_thread = threading.Thread(
                    target=closer, name="cross-thread-checkin", daemon=True,
                )
                outer_holder["closer_thread"] = closer_thread
                closer_thread.start()
                if not checked_in.wait(3):
                    raise RuntimeError("cross-thread checkin did not finish")
                outer_values.append(("checked_in_while_inner_late", before))

                def peer():
                    try:
                        with self.store.engine.connect() as peer_conn:
                            outer_holder["peer_same_raw"] = (
                                peer_conn.connection.dbapi_connection is outer_raw
                            )
                            first = sum(peer_conn.execute(
                                text("select x from nested_rows order by x"),
                            ).scalars().all())
                            outer_holder["peer_first"] = first
                            peer_ready.set()
                            if not peer_release.wait(5):
                                raise RuntimeError("peer release latch timed out")
                            second = sum(peer_conn.execute(
                                text("select x from nested_rows order by x"),
                            ).scalars().all())
                            peer_outcome.append(("OK", second))
                    except BaseException as error:
                        peer_outcome.append((
                            "ERROR", type(error).__name__, str(error)[:160],
                        ))

                peer_thread = threading.Thread(
                    target=peer, name="normal-peer", daemon=True,
                )
                peer_holder["thread"] = peer_thread
                peer_thread.start()
                if not peer_ready.wait(3):
                    raise RuntimeError("normal peer did not check out the raw")
                outer_values.append(("peer_holds_raw", before))

                self.control.unstall("fetchone")
                release.set()
                if not inner_finished.wait(3):
                    raise RuntimeError("late nested borrowed call did not finish")
                inner_thread.join(3)
                if inner_thread.is_alive():
                    raise RuntimeError("late nested borrowed caller did not finish")
                outer_values.append(("inner_late_resolved", before))
                finish_outer.wait(5)
                return before

            outcome = []
            try:
                outcome.append(("OK", self.store.run_bounded(outer_work, timeout=1.0)))
            except BaseException as error:
                outcome.append((
                    "ERROR", type(error).__name__, getattr(error, "code", None),
                ))
            self.assertEqual(
                outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_SCOPE_TIMEOUT")],
            )
            self.assertEqual(
                outer_values,
                [
                    ("before", 6),
                    ("checked_in_while_inner_late", 6),
                    ("peer_holds_raw", 6),
                    ("inner_late_resolved", 6),
                ],
            )
            self.assertFalse(
                outer_holder.get("peer_same_raw"),
                "peer checkout reused a raw whose borrower was still in the driver",
            )
            self.assertEqual(
                inner_outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT")],
            )
            self.assertEqual(len(inner_errors), 1)
            self.assertIsInstance(inner_errors[0], DatabaseOperationTimeout)
            self.assertEqual(inner_errors[0].code, "DATABASE_NETWORK_TIMEOUT")

            finish_outer.set()
            pool = self.store.database_bounds._pool_worker
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with pool._condition:
                    if not pool._jobs and pool._idle == pool._workers:
                        break
                time.sleep(.01)
            else:
                self.fail("bounded pool did not finish stale scope cleanup")
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(
                self.control.close_count, close_count_before + 1,
                "quarantined raw must close once after its borrower settles",
            )
            self.assertEqual(self.store.engine.pool.checkedout(), 1)
            peer_release.set()
            peer_holder["thread"].join(5)
            self.assertFalse(peer_holder["thread"].is_alive())
            self.assertEqual(
                peer_outcome,
                [("OK", 6)],
                "stale owner invalidated the normal peer's checked-out connection",
            )
        finally:
            self.control.unstall("fetchone")
            release = outer_holder.get("release")
            if release is not None:
                release.set()
            peer_release.set()
            finish_outer.set()
            for holder, key in (
                (outer_holder, "inner_thread"),
                (outer_holder, "closer_thread"),
                (peer_holder, "thread"),
            ):
                thread = holder.get(key)
                if thread is not None:
                    thread.join(5)
            connection = outer_holder.get("connection")
            if connection is not None and not outer_holder.get("closed"):
                connection.close()
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_prior_timeout_survives_three_owner_recheckouts_with_delayed_cleanup(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table recheckout_rows (x integer)")
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .3)
        close_count_before = self.control.close_count
        checked_in = threading.Event()
        attempt1_done = threading.Event()
        b_inserted = threading.Event()
        b_release_commit = threading.Event()
        c_first_done = threading.Event()
        c_release = threading.Event()
        attempt1_outcome = []
        b_outcome = []
        c_outcome = []
        holder = {}
        self.addCleanup(b_release_commit.set)
        self.addCleanup(c_release.set)
        self.addCleanup(self.control.unstall, "fetchone")
        try:
            conn1 = self.store.engine.connect()
            holder["conn1"] = conn1
            outer_raw = conn1.connection.dbapi_connection
            holder["raw"] = outer_raw
            self.assertEqual(
                conn1.execute(text("select count(*) from recheckout_rows")).scalar_one(),
                0,
            )
            entered, release1 = self.control.stall("fetchone")
            holder["release1"] = release1

            def attempt_one():
                try:
                    attempt1_outcome.append((
                        "OK",
                        conn1.execute(
                            text("select sum(x) from recheckout_rows"),
                        ).scalar_one(),
                    ))
                except BaseException as error:
                    attempt1_outcome.append((
                        "ERROR", type(error).__name__, getattr(error, "code", None),
                    ))
                finally:
                    attempt1_done.set()

            attempt1_thread = threading.Thread(
                target=attempt_one, name="prior-timeout", daemon=True,
            )
            holder["attempt1"] = attempt1_thread
            attempt1_thread.start()
            if not entered.wait(3):
                raise RuntimeError("prior ordinary call did not stall")

            def closer():
                try:
                    conn1.close()
                except BaseException as error:
                    holder["close_error"] = error
                finally:
                    holder["closed"] = True
                    checked_in.set()

            closer_thread = threading.Thread(
                target=closer, name="cross-thread-checkin", daemon=True,
            )
            holder["closer"] = closer_thread
            closer_thread.start()
            if not checked_in.wait(3):
                raise RuntimeError("cross-thread checkin did not finish")

            def b_work():
                with self.store.engine.connect() as connection:
                    holder["b_same_raw"] = (
                        connection.connection.dbapi_connection is outer_raw
                    )
                    connection.execute(text("insert into recheckout_rows values (7)"))
                    b_inserted.set()
                    if not b_release_commit.wait(5):
                        raise RuntimeError("B commit latch timed out")
                    connection.commit()
                    holder["b_abandoned_after_commit"] = (
                        self.store.database_bounds._is_abandoned(outer_raw)
                    )

            def b_caller():
                try:
                    b_outcome.append(("OK", self.store.run_bounded(b_work, timeout=3)))
                except BaseException as error:
                    b_outcome.append((
                        "ERROR", type(error).__name__, getattr(error, "code", None),
                    ))

            b_thread = threading.Thread(
                target=b_caller, name="bounded-peer-b", daemon=True,
            )
            holder["b_thread"] = b_thread
            b_thread.start()
            if not b_inserted.wait(3):
                raise RuntimeError("bounded peer B did not insert")
            if not attempt1_done.wait(3):
                raise RuntimeError("prior ordinary call did not time out")
            self.assertEqual(
                attempt1_outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT")],
            )
            self.assertEqual(
                len(self.store.database_bounds._abandoned), 0,
                "prior timeout abandoned a raw now owned by bounded peer B",
            )
            self.assertIsNotNone(
                self.store.database_bounds._scope_owner(outer_raw),
                "bounded peer B lost current ownership of the raw",
            )
            b_release_commit.set()
            b_thread.join(5)
            self.assertFalse(b_thread.is_alive())
            self.assertEqual(b_outcome, [("OK", None)])
            self.assertFalse(
                holder.get("b_abandoned_after_commit"),
                "prior timeout state leaked into bounded peer B's commit",
            )
            self.assertTrue(
                holder.get("b_same_raw"),
                "bounded peer B did not recheck out the released raw",
            )
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)

            def c_peer():
                try:
                    with self.store.engine.connect() as connection:
                        holder["c_same_raw"] = (
                            connection.connection.dbapi_connection is outer_raw
                        )
                        first = sum(connection.execute(
                            text("select x from recheckout_rows order by x"),
                        ).scalars().all())
                        holder["c_first"] = first
                        c_first_done.set()
                        if not c_release.wait(5):
                            raise RuntimeError("C release latch timed out")
                        second = sum(connection.execute(
                            text("select x from recheckout_rows order by x"),
                        ).scalars().all())
                        c_outcome.append(("OK", first, second))
                except BaseException as error:
                    c_outcome.append((
                        "ERROR", type(error).__name__, str(error)[:160],
                    ))

            c_thread = threading.Thread(
                target=c_peer, name="normal-peer-c", daemon=True,
            )
            holder["c_thread"] = c_thread
            c_thread.start()
            if not c_first_done.wait(3):
                raise RuntimeError("normal peer C did not read")
            self.assertEqual(holder.get("c_first"), 7)
            self.assertTrue(
                holder.get("c_same_raw"),
                "normal peer C did not recheck out the raw after bounded peer B",
            )
            self.control.unstall("fetchone")
            release1.set()
            pool = self.store.database_bounds._pool_worker
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with pool._condition:
                    if not pool._jobs and pool._idle == pool._workers:
                        break
                time.sleep(.01)
            else:
                self.fail("bounded pool did not finish prior late cleanup")
            self.assertEqual(
                self.control.close_count, close_count_before,
                "delayed prior timeout cleanup closed normal peer C's raw",
            )
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(self.store.engine.pool.checkedout(), 1)
            c_release.set()
            c_thread.join(5)
            self.assertFalse(c_thread.is_alive())
            self.assertEqual(
                c_outcome,
                [("OK", 7, 7)],
                "delayed prior timeout cleanup invalidated normal peer C",
            )
            with self.store.engine.connect() as independent:
                self.assertEqual(
                    sum(independent.execute(
                        text("select x from recheckout_rows order by x"),
                    ).scalars().all()),
                    7,
                    "prior timeout discarded bounded peer B's committed write",
                )
            closer_thread.join(3)
            attempt1_thread.join(3)
        finally:
            self.control.unstall("fetchone")
            release1 = holder.get("release1")
            if release1 is not None:
                release1.set()
            b_release_commit.set()
            c_release.set()
            for key in ("attempt1", "closer", "b_thread", "c_thread"):
                thread = holder.get(key)
                if thread is not None:
                    thread.join(5)
            pool = self.store.database_bounds._pool_worker
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with pool._condition:
                    if not pool._jobs and pool._idle == pool._workers:
                        break
                time.sleep(.01)
            connection = holder.get("conn1")
            if connection is not None and not holder.get("closed"):
                connection.close()
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_cross_thread_invalidation_cleans_epoch_for_late_inner_completion(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table nested_rows (x integer)")
            connection.exec_driver_sql("insert into nested_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        inner_timeout = threading.Event()
        inner_finished = threading.Event()
        invalidated = threading.Event()
        peer_ready = threading.Event()
        peer_release = threading.Event()
        inner_outcome = []
        inner_errors = []
        peer_outcome = []
        outer_values = []
        outer_holder = {}
        peer_holder = {}
        self.addCleanup(peer_release.set)
        self.addCleanup(self.control.unstall, "fetchone")
        try:
            def outer_work():
                outer_conn = self.store.engine.connect()
                outer_holder["connection"] = outer_conn
                outer_raw = outer_conn.connection.dbapi_connection
                outer_holder["raw_ref"] = weakref.ref(outer_raw)
                before = outer_conn.execute(
                    text("select sum(x) from nested_rows"),
                ).scalar_one()
                outer_values.append(("before", before))
                entered, release = self.control.stall("fetchone")
                outer_holder["release"] = release

                def inner_work():
                    try:
                        return outer_conn.execute(
                            text("select sum(x) from nested_rows"),
                        ).scalar_one()
                    except BaseException as error:
                        inner_errors.append((
                            type(error).__name__, getattr(error, "code", None),
                        ))
                        raise
                    finally:
                        inner_finished.set()

                def inner_caller():
                    try:
                        inner_outcome.append((
                            "OK", self.store.run_bounded(inner_work, timeout=.15),
                        ))
                    except BaseException as error:
                        inner_outcome.append((
                            "ERROR", type(error).__name__, getattr(error, "code", None),
                        ))
                    finally:
                        inner_timeout.set()

                inner_thread = threading.Thread(
                    target=inner_caller, name="nested-borrower-invalidated", daemon=True,
                )
                outer_holder["inner_thread"] = inner_thread
                inner_thread.start()
                if not entered.wait(3):
                    raise RuntimeError("nested borrowed call did not reach its fetch")
                if not inner_timeout.wait(3):
                    raise RuntimeError("nested borrowed call did not time out")

                def invalidator():
                    try:
                        outer_conn.invalidate()
                    except BaseException as error:
                        outer_holder["invalidate_error"] = (
                            type(error).__name__, str(error)[:160],
                        )
                    finally:
                        outer_holder["owners_after_invalidate"] = len(
                            self.store.database_bounds._scope_owners,
                        )
                        outer_holder["epochs_after_invalidate"] = len(
                            self.store.database_bounds._raw_epochs,
                        )
                        invalidated.set()

                invalidator_thread = threading.Thread(
                    target=invalidator, name="cross-thread-invalidate", daemon=True,
                )
                outer_holder["invalidator_thread"] = invalidator_thread
                invalidator_thread.start()
                if not invalidated.wait(3):
                    raise RuntimeError("cross-thread invalidation did not finish")

                def peer():
                    try:
                        with self.store.engine.connect() as peer_conn:
                            peer_raw = peer_conn.connection.dbapi_connection
                            outer_holder["peer_reused_old_raw"] = peer_raw is outer_raw
                            first = sum(peer_conn.execute(
                                text("select x from nested_rows order by x"),
                            ).scalars().all())
                            peer_holder["first"] = first
                            peer_ready.set()
                            if not peer_release.wait(5):
                                raise RuntimeError("peer release latch timed out")
                            second = sum(peer_conn.execute(
                                text("select x from nested_rows order by x"),
                            ).scalars().all())
                            peer_outcome.append(("OK", first, second))
                    except BaseException as error:
                        peer_outcome.append((
                            "ERROR", type(error).__name__, str(error)[:160],
                        ))

                peer_thread = threading.Thread(
                    target=peer, name="normal-peer-after-invalidate", daemon=True,
                )
                peer_holder["thread"] = peer_thread
                peer_thread.start()
                if not peer_ready.wait(3):
                    raise RuntimeError("new peer did not check out a replacement raw")

                self.control.unstall("fetchone")
                release.set()
                if not inner_finished.wait(3):
                    raise RuntimeError("late nested callback did not finish")
                inner_thread.join(3)
                if inner_thread.is_alive():
                    raise RuntimeError("late nested caller did not finish")
                outer_values.append(("inner_late_resolved", before))
                return before

            self.assertEqual(self.store.run_bounded(outer_work, timeout=5), 6)
            self.assertEqual(
                outer_values,
                [("before", 6), ("inner_late_resolved", 6)],
            )
            self.assertEqual(
                inner_outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT")],
            )
            self.assertEqual(len(inner_errors), 1)
            self.assertEqual(
                inner_errors[0], ("DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT"),
            )
            self.assertEqual(
                outer_holder.get("owners_after_invalidate"), 1,
                "the raw must remain tracked while the borrower is in the driver",
            )
            self.assertEqual(
                outer_holder.get("epochs_after_invalidate"), 1,
                "late cleanup must retain the quarantined epoch until the borrower settles",
            )
            self.assertFalse(
                outer_holder.get("peer_reused_old_raw"),
                "new peer must receive a replacement raw after invalidation",
            )
            old_raw_ref = outer_holder["raw_ref"]
            old_raw = old_raw_ref()
            self.assertIsNotNone(old_raw)
            self.assertIsNone(
                self.store.database_bounds._scope_owner(old_raw),
                "invalidated raw retained scope ownership",
            )
            self.assertNotIn(
                id(old_raw), self.store.database_bounds._raw_epochs,
                "invalidated raw retained its ownership epoch",
            )
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            peer_release.set()
            peer_holder["thread"].join(5)
            self.assertFalse(peer_holder["thread"].is_alive())
            self.assertEqual(peer_outcome, [("OK", 6, 6)])
            self.assertEqual(
                self.control.close_count, close_count_before + 1,
                "invalidation cleanup closed the replacement peer raw or double-closed",
            )
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
            del old_raw
            outer_holder.pop("connection", None)
            gc.collect()
            self.assertIsNone(
                old_raw_ref(),
                "bounds retained the invalidated raw after late inner completion",
            )
        finally:
            self.control.unstall("fetchone")
            release = outer_holder.get("release")
            if release is not None:
                release.set()
            peer_release.set()
            for key in ("inner_thread", "invalidator_thread"):
                thread = outer_holder.get(key)
                if thread is not None:
                    thread.join(5)
            peer_thread = peer_holder.get("thread")
            if peer_thread is not None:
                peer_thread.join(5)
            connection = outer_holder.pop("connection", None)
            if connection is not None:
                try:
                    connection.close()
                except BaseException:
                    pass
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_abandoned_timeout_late_cleanup_releases_owner_map_and_raw(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table timed_out_rows (x integer)")
            connection.exec_driver_sql("insert into timed_out_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        entered = threading.Event()
        peer_ready = threading.Event()
        peer_release = threading.Event()
        peer_outcome = []
        outer_errors = []
        outer_values = []
        outer_holder = {}
        peer_holder = {}
        self.addCleanup(peer_release.set)
        self.addCleanup(self.control.unstall, "fetchone")
        try:
            def outer_work():
                connection = self.store.engine.connect()
                outer_holder["connection"] = connection
                raw = connection.connection.dbapi_connection
                outer_holder["raw"] = raw
                outer_holder["raw_ref"] = weakref.ref(raw)
                before = connection.execute(
                    text("select sum(x) from timed_out_rows"),
                ).scalar_one()
                outer_values.append(("before", before))
                _, release = self.control.stall("fetchone")
                outer_holder["release"] = release
                entered.set()
                try:
                    return connection.execute(
                        text("select sum(x) from timed_out_rows"),
                    ).scalar_one()
                except BaseException as error:
                    outer_errors.append((
                        type(error).__name__, getattr(error, "code", None),
                    ))
                    raise
                finally:
                    try:
                        connection.close()
                    except BaseException:
                        pass

            started = time.monotonic()
            try:
                self.store.run_bounded(outer_work, timeout=.4)
                self.fail("timed-out scope unexpectedly returned")
            except DatabaseOperationTimeout as error:
                self.assertEqual(error.code, "DATABASE_NETWORK_TIMEOUT")
            self._assert_bounded(started, 1.5)
            self.assertTrue(entered.wait(2), "timed-out call did not reach its fetch")
            self.assertEqual(len(self.store.database_bounds._abandoned), 1)
            self.assertEqual(len(self.store.database_bounds._scope_owners), 1)
            self.assertEqual(len(self.store.database_bounds._raw_epochs), 1)

            def peer():
                try:
                    with self.store.engine.connect() as connection:
                        outer_holder["peer_reused_old_raw"] = (
                            connection.connection.dbapi_connection
                            is outer_holder["raw"]
                        )
                        first = sum(connection.execute(
                            text("select x from timed_out_rows order by x"),
                        ).scalars().all())
                        peer_ready.set()
                        if not peer_release.wait(5):
                            raise RuntimeError("peer release latch timed out")
                        second = sum(connection.execute(
                            text("select x from timed_out_rows order by x"),
                        ).scalars().all())
                        peer_outcome.append(("OK", first, second))
                except BaseException as error:
                    peer_outcome.append((
                        "ERROR", type(error).__name__, str(error)[:160],
                    ))

            peer_thread = threading.Thread(
                target=peer, name="peer-after-abandoned-timeout", daemon=True,
            )
            peer_holder["thread"] = peer_thread
            peer_thread.start()
            if not peer_ready.wait(3):
                raise RuntimeError(
                    f"peer did not check out a replacement raw: {peer_outcome!r} "
                    f"pool={self.store.engine.pool.status()!r} "
                    f"checkedout={self.store.engine.pool.checkedout()}",
                )
            self.control.unstall("fetchone")
            outer_holder["release"].set()
            pool = self.store.database_bounds._pool_worker
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with pool._condition:
                    if not pool._jobs and pool._idle == pool._workers:
                        break
                time.sleep(.01)
            else:
                self.fail("bounded pool did not finish late timeout cleanup")
            old_raw_ref = outer_holder["raw_ref"]
            old_raw = old_raw_ref()
            self.assertIsNotNone(old_raw)
            self.assertIsNone(
                self.store.database_bounds._scope_owner(old_raw),
                "late timeout cleanup retained scope ownership of the abandoned raw",
            )
            self.assertNotIn(
                id(old_raw), self.store.database_bounds._raw_epochs,
                "abandoned raw epoch was not released by late timeout cleanup",
            )
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(
                self.control.close_count, close_count_before + 1,
                "late timeout cleanup did not close the abandoned raw exactly once",
            )
            self.assertFalse(outer_holder.get("peer_reused_old_raw"))
            self.assertEqual(len(outer_errors), 1)
            self.assertEqual(
                outer_errors[0],
                ("DatabaseOperationTimeout", "DATABASE_NETWORK_TIMEOUT"),
            )
            self.assertEqual(outer_values, [("before", 6)])
            peer_release.set()
            peer_thread.join(5)
            self.assertFalse(peer_thread.is_alive())
            self.assertEqual(peer_outcome, [("OK", 6, 6)])
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
            del old_raw
            outer_holder.pop("connection", None)
            outer_holder.pop("raw", None)
            gc.collect()
            self.assertIsNone(
                old_raw_ref(),
                "bounds retained the abandoned raw after late timeout cleanup",
            )
        finally:
            self.control.unstall("fetchone")
            release = outer_holder.get("release")
            if release is not None:
                release.set()
            peer_release.set()
            peer_thread = peer_holder.get("thread")
            if peer_thread is not None:
                peer_thread.join(5)
            connection = outer_holder.pop("connection", None)
            if connection is not None:
                try:
                    connection.close()
                except BaseException:
                    pass
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_abandoned_scope_late_cleanup_cannot_close_overlapping_peer_checkout(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table overlap_rows (x integer)")
            connection.exec_driver_sql("insert into overlap_rows values (1), (2), (3)")
        close_count_before = self.control.close_count
        self.control.close_event.clear()
        close_entered, close_release = self.control.stall("close")
        outer_ready = threading.Event()
        allow_return = threading.Event()
        scope_done = threading.Event()
        peer_ready = threading.Event()
        peer_release = threading.Event()
        scope_outcome = []
        peer_outcome = []
        outer_holder = {}
        peer_holder = {}
        self.addCleanup(close_release.set)
        self.addCleanup(allow_return.set)
        self.addCleanup(peer_release.set)
        self.addCleanup(self.control.unstall, "close")
        try:
            def outer_work():
                connection = self.store.engine.connect()
                outer_holder["connection"] = connection
                raw = connection.connection.dbapi_connection
                outer_holder["raw"] = raw
                before = connection.execute(
                    text("select sum(x) from overlap_rows"),
                ).scalar_one()
                outer_holder["value"] = before
                outer_ready.set()
                if not allow_return.wait(5):
                    raise RuntimeError("abandoned scope return latch timed out")
                return before

            def scope_caller():
                try:
                    scope_outcome.append((
                        "OK", self.store.run_bounded(outer_work, timeout=.3),
                    ))
                except BaseException as error:
                    scope_outcome.append((
                        "ERROR", type(error).__name__, getattr(error, "code", None),
                    ))
                finally:
                    scope_done.set()

            scope_thread = threading.Thread(
                target=scope_caller, name="abandoned-scope", daemon=True,
            )
            outer_holder["scope_thread"] = scope_thread
            scope_thread.start()
            if not outer_ready.wait(3):
                raise RuntimeError("abandoned scope did not open its connection")
            self.assertTrue(scope_done.wait(3), "abandoned scope did not time out")
            self.assertEqual(
                scope_outcome,
                [("ERROR", "DatabaseOperationTimeout", "DATABASE_SCOPE_TIMEOUT")],
            )
            self.assertEqual(outer_holder.get("value"), 6)
            outer_holder["fenced_after_timeout"] = (
                self.store.database_bounds._is_abandoned(outer_holder["raw"])
            )

            allow_return.set()
            self.assertTrue(
                close_entered.wait(3),
                "abandoned scope did not begin its late raw close",
            )

            def peer_work():
                old_connection = outer_holder["connection"]
                old_connection.close()
                outer_holder["old_connection_closed"] = True
                with self.store.engine.connect() as peer_connection:
                    peer_raw = peer_connection.connection.dbapi_connection
                    outer_holder["peer_reused_old_raw"] = (
                        peer_raw is outer_holder["raw"]
                    )
                    first = sum(peer_connection.execute(
                        text("select x from overlap_rows order by x"),
                    ).scalars().all())
                    peer_holder["first"] = first
                    peer_ready.set()
                    if not peer_release.wait(5):
                        raise RuntimeError("peer release latch timed out")
                    second = sum(peer_connection.execute(
                        text("select x from overlap_rows order by x"),
                    ).scalars().all())
                    return (first, second)

            def peer_caller():
                try:
                    peer_outcome.append((
                        "OK", self.store.run_bounded(peer_work, timeout=3),
                    ))
                except BaseException as error:
                    peer_outcome.append((
                        "ERROR", type(error).__name__, str(error)[:160],
                    ))

            peer_thread = threading.Thread(
                target=peer_caller, name="overlapping-peer", daemon=True,
            )
            peer_holder["thread"] = peer_thread
            peer_thread.start()
            if not peer_ready.wait(3):
                raise RuntimeError(
                    f"overlapping peer did not reach its query: {peer_outcome!r}",
                )
            self.control.unstall("close")
            close_release.set()
            self.assertTrue(
                self.control.close_event.wait(2),
                "late abandoned raw close did not complete",
            )
            peer_release.set()
            peer_thread.join(5)
            self.assertFalse(peer_thread.is_alive())
            self.assertEqual(
                peer_outcome,
                [("OK", (6, 6))],
                "late abandoned cleanup invalidated the overlapping peer checkout",
            )
            self.assertFalse(outer_holder.get("peer_reused_old_raw"))
            self.assertTrue(outer_holder.get("old_connection_closed"))
            self.assertTrue(
                outer_holder.get("fenced_after_timeout"),
                "timed-out scope did not fence its checked-out connection",
            )
            self.assertEqual(len(self.store.database_bounds._abandoned), 0)
            self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
            self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
            self.assertEqual(
                self.control.close_count, close_count_before + 1,
                "abandoned cleanup closed the peer raw or double-closed",
            )
        finally:
            self.control.unstall("close")
            close_release.set()
            allow_return.set()
            peer_release.set()
            scope_thread = outer_holder.get("scope_thread")
            if scope_thread is not None:
                scope_thread.join(5)
            peer_thread = peer_holder.get("thread")
            if peer_thread is not None:
                peer_thread.join(5)
            connection = outer_holder.pop("connection", None)
            if connection is not None:
                try:
                    connection.close()
                except BaseException:
                    pass
            self.control.close_event.wait(2)
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)
        self.assertEqual(len(self.store.database_bounds._scope_owners), 0)
        self.assertEqual(len(self.store.database_bounds._raw_epochs), 0)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_scope_timeout_does_not_condemn_connection_owned_by_another_caller(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table scope_owned_guard (x integer)")
        with self.store.engine.connect() as warm:
            pooled_raw = warm.connection.driver_connection
            self.assertEqual(warm.execute(text("select 1")).scalar_one(), 1)

        released, hold, timed_out = threading.Event(), threading.Event(), threading.Event()
        outcome = []

        def owner_work():
            with self.store.engine.connect() as connection:
                connection.execute(text("select 1")).scalar_one()
            released.set()
            hold.wait(5)

        def scope_caller():
            try:
                self.store.run_bounded(owner_work, timeout=1.0)
                outcome.append("RETURNED")
            except DatabaseOperationTimeout as error:
                outcome.append(error.code)
            finally:
                timed_out.set()

        thread = threading.Thread(
            target=scope_caller, name="owned-scope-timeout", daemon=True,
        )
        self.addCleanup(hold.set)
        self.addCleanup(thread.join, 5)
        thread.start()
        self.assertTrue(released.wait(3), "scope did not release its connection")
        try:
            with self.store.engine.connect() as connection:
                self.assertIs(
                    connection.connection.driver_connection, pooled_raw,
                    "fixture must lend the returned scope connection to a new owner",
                )
                connection.execute(text("insert into scope_owned_guard values (7)"))
                self.assertTrue(timed_out.wait(3), "scope timeout was not observed")
                self.assertEqual(len(outcome), 1)
                self.assertTrue(str(outcome[0]).startswith("DATABASE_"), outcome)
                # The new owner's transaction must remain authoritative even
                # though the old scope timed out while it held this connection.
                connection.commit()
                self.assertEqual(
                    connection.execute(text("select count(*) from scope_owned_guard")).scalar_one(),
                    1,
                )
        finally:
            hold.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        cleanup_deadline = time.monotonic() + 2
        while (self.store.database_bounds._is_abandoned(pooled_raw)
               and time.monotonic() < cleanup_deadline):
            time.sleep(.01)
        self.assertFalse(self.store.database_bounds._is_abandoned(pooled_raw))
        with self.store.engine.connect() as fresh:
            self.assertEqual(
                fresh.execute(text("select count(*) from scope_owned_guard")).scalar_one(),
                1,
                "a scope timeout silently discarded another owner's committed write",
            )
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

    def test_timed_out_connection_creation_is_not_transferred_to_a_second_bounded_caller(self):
        self.store.migrate()
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("create table scope_owned_guard (x integer)")
        self.store.engine.dispose()
        close_entered, close_release = self.control.stall("close")
        self.addCleanup(close_release.set)
        raw_connection = bounds_module._raw_connection
        raw_latch = _OwnedLatch()
        latched = []
        self.addCleanup(raw_latch.release.set)

        def latched_raw_connection(connection):
            if not latched and isinstance(connection, sqlite3.Connection):
                latched.append(connection)
                if not raw_latch.wait(5):
                    raise RuntimeError("raw-connection ownership latch was not released")
            return raw_connection(connection)

        raw_patcher = mock.patch.object(
            bounds_module, "_raw_connection", side_effect=latched_raw_connection,
        )
        raw_patcher.start()
        self.addCleanup(raw_patcher.stop)
        a_timed_out = threading.Event()
        a_outcome = []

        def a_work():
            with self.store.engine.connect():
                return 1

        def a_caller():
            try:
                self.store.run_bounded(a_work, timeout=1.0)
                a_outcome.append("RETURNED")
            except DatabaseOperationTimeout as error:
                a_outcome.append(error.code)
            finally:
                a_timed_out.set()

        thread_a = threading.Thread(target=a_caller, name="owned-scope-a", daemon=True)
        self.addCleanup(lambda: thread_a.ident is not None and thread_a.join(5))
        b_ready, b_release = threading.Event(), threading.Event()
        self.addCleanup(b_release.set)
        b_outcome = []

        def b_work():
            with self.store.engine.connect() as connection:
                connection.execute(text("insert into scope_owned_guard values (9)"))
                b_ready.set()
                if not b_release.wait(5):
                    raise RuntimeError("second bounded caller latch was not released")
                connection.commit()
                return connection.execute(text("select count(*) from scope_owned_guard")).scalar_one()

        def b_caller():
            try:
                b_outcome.append(("OK", self.store.run_bounded(b_work, timeout=2.0)))
            except BaseException as error:
                b_outcome.append(("ERROR", type(error).__name__, str(error)[:160]))

        thread_b = threading.Thread(target=b_caller, name="owned-scope-b", daemon=True)
        self.addCleanup(lambda: thread_b.ident is not None and thread_b.join(5))
        thread_a.start()
        self.assertTrue(
            raw_latch.entered.wait(3),
            "scope did not reach connection ownership registration",
        )
        self.assertTrue(
            a_timed_out.wait(3),
            "first bounded caller did not time out while ownership registration was latched",
        )
        self.assertEqual(len(a_outcome), 1)
        self.assertTrue(str(a_outcome[0]).startswith("DATABASE_"), a_outcome)
        raw_latch.release.set()
        self.assertTrue(
            close_entered.wait(3),
            "stale cleanup did not attempt to close the timed-out connection",
        )
        thread_b.start()
        self.assertTrue(
            b_ready.wait(3),
            "second bounded caller did not acquire a usable SQLite connection",
        )
        # Stale cleanup completes while the independent bounded owner holds the connection.
        self.control.close_event.clear()
        close_release.set()
        self.control.unstall("close")
        self.assertTrue(
            self.control.close_event.wait(3),
            "stale cleanup close did not finish",
        )
        b_release.set()
        thread_b.join(5)
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(b_outcome, [("OK", 1)], b_outcome)

        def retry_readback():
            with self.store.engine.connect() as connection:
                return connection.execute(
                    text("select count(*) from scope_owned_guard"),
                ).scalar_one()

        self.assertEqual(self.store.run_bounded(retry_readback, timeout=2.0), 1)
        self.assertEqual(self.store.engine.pool.checkedout(), 0)
        self.assertEqual(len(self.store.database_bounds._abandoned), 0)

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

    def test_first_dialect_initialization_shares_connect_deadline(self):
        self._timeout_patch("DATABASE_CONNECT_TIMEOUT_SECONDS", .1)
        entered, release = self.control.stall("initialize")
        original = self.store.engine.dialect.initialize

        def initialize(connection):
            self.control.wait("initialize")
            return original(connection)

        with mock.patch.object(self.store.engine.dialect, "initialize", initialize):
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_CONNECT_TIMEOUT"):
                    with self.store.engine.connect():
                        self.fail("late initialization yielded a connection")
                self._assert_bounded(started, .35)
                self.assertTrue(entered.is_set())
                self.assertEqual(self.control.close_count, 0)
            finally:
                release.set()
            self.assertTrue(self.control.close_event.wait(2))
        with self.store.engine.connect() as fresh:
            self.assertEqual(fresh.exec_driver_sql("select 1").scalar(), 1)

    def test_reconnect_listener_is_bounded_and_cannot_overwrite_recovery(self):
        engine = self.store.engine
        for reason in ("invalidate", "soft", "ping", "recreated"):
            with self.subTest(reason=reason):
                if reason == "recreated":
                    engine.dispose()
                with engine.connect() as connection:
                    if reason == "soft":
                        connection.connection.invalidate(soft=True)
                    elif reason != "ping":
                        connection.invalidate()
                self.control.close_event.clear()
                entered, release = self.control.stall("foreign_keys")
                self.addCleanup(release.set)
                original_ping = engine.dialect.do_ping
                with mock.patch.object(bounds_module, "DATABASE_CONNECT_TIMEOUT_SECONDS", .05), \
                        mock.patch.object(engine.dialect, "do_ping",
                                          (lambda _: False) if reason == "ping" else original_ping):
                    started = time.monotonic()
                    with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_CONNECT_TIMEOUT"):
                        with engine.connect():
                            self.fail("stalled reconnect returned a usable connection")
                    self._assert_bounded(started, .3)
                self.assertTrue(entered.is_set())
                self.assertEqual(engine.pool.checkedout(), 0)
                self.control.stalls.pop("foreign_keys")
                self.control.close_event.clear()
                with engine.connect() as recovered:
                    raw = recovered.connection.driver_connection
                    self.assertEqual(recovered.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
                    release.set()
                    self.assertTrue(self.control.close_event.wait(2))
                    self.assertIs(recovered.connection.driver_connection, raw)
                    self.assertEqual(recovered.exec_driver_sql("select 1").scalar(), 1)

    def test_late_record_and_termination_do_not_enqueue_behind_their_own_worker(self):
        pool = bounds_module.BoundedCallPool("test-nested-cleanup", max_workers=1)
        bounds = self.store.database_bounds
        entered, release = self.control.stall("connect")
        self.addCleanup(release.set)
        with mock.patch.object(bounds, "_pool_worker", pool), \
                mock.patch.object(bounds_module, "DATABASE_CONNECT_TIMEOUT_SECONDS", .1), \
                mock.patch.object(bounds_module, "DATABASE_FINALIZE_TIMEOUT_SECONDS", 1):
            with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_CONNECT_TIMEOUT"):
                self.store.engine.connect()
            self.assertTrue(entered.is_set())
            self.control.unstall("connect")
            self.assertTrue(self.control.close_event.wait(.5))
            self.control.close_event.clear()
            with self.store.engine.connect() as connection:
                started = time.monotonic()
                connection.invalidate()
                self._assert_bounded(started, .5)
                self.assertTrue(self.control.close_event.is_set())
        self.assertEqual(self.control.close_count, 2)

    def test_queued_pool_disposal_still_retires_raw_connections_after_drain(self):
        for url in (self.url, "sqlite:///:memory:"):
            with self.subTest(url=url):
                store = Store(url)
                self.addCleanup(store.engine.dispose)
                with store.engine.connect() as connection:
                    raw = connection.connection.driver_connection
                old_pool = store.engine.pool
                pool = bounds_module.BoundedCallPool("test-queued-disposal", max_workers=1)
                entered, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def stall():
                    entered.set()
                    release.wait(5)

                with mock.patch.object(store.database_bounds, "_pool_worker", pool), \
                        mock.patch.object(bounds_module, "DATABASE_FINALIZE_TIMEOUT_SECONDS", .05):
                    with self.assertRaises(bounds_module.BoundedCallTimeout):
                        pool.run(stall, .1)
                    self.assertTrue(entered.is_set())
                    started = time.monotonic()
                    store.engine.dispose()
                    self._assert_bounded(started, .3)
                    self.assertIsNot(old_pool, store.engine.pool)
                    release.set()
                    pool.run(lambda: None, 2)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        raw.execute("select 1")
                    self.assertFalse(store.database_bounds._is_abandoned(raw))
                    with store.engine.connect() as fresh:
                        self.assertEqual(fresh.exec_driver_sql("select 1").scalar(), 1)

    def test_queued_timeouts_close_every_connection_after_worker_drains(self):
        pool = bounds_module.BoundedCallPool("test-queued-cleanup", max_workers=1)
        bounds = self.store.database_bounds
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .05)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        connections = [mock.Mock(spec=sqlite3.Connection) for _ in range(5)]
        with mock.patch.object(bounds, "_pool_worker", pool):
            def stall():
                entered.set()
                release.wait(5)

            with self.assertRaises(bounds_module.BoundedCallTimeout):
                pool.run(stall, .1)
            self.assertTrue(entered.is_set())
            for raw in connections:
                with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_NETWORK_TIMEOUT"):
                    self.store.engine.dialect.do_commit(raw)
                raw.close.assert_not_called()
            release.set()
            pool.run(lambda: None, 2)
        for raw in connections:
            raw.commit.assert_not_called()
            raw.close.assert_called_once_with()
            self.assertFalse(bounds._is_abandoned(raw))

    def test_network_cursor_execution_and_result_reads_are_bounded(self):
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .1)
        for stage in ("cursor", "execute", "executemany", "fetchone", "fetchmany", "fetchall"):
            with self.subTest(stage=stage), self.store.engine.connect() as connection:
                connection.exec_driver_sql("create temporary table tmp_read (x integer)")
                self.control.close_event.clear()
                entered, release = self.control.stall(stage)
                started = time.monotonic()
                try:
                    with self.assertRaisesRegex(DatabaseOperationTimeout, "DATABASE_NETWORK_TIMEOUT"):
                        if stage == "executemany":
                            connection.exec_driver_sql("insert into tmp_read values (?)", [(1,), (2,)])
                        else:
                            result = connection.execute(text("select 1 union all select 2"))
                            if stage.startswith("fetch"):
                                getattr(result, stage)()
                    self._assert_bounded(started, .5)
                    self.assertTrue(entered.is_set())
                    self.assertTrue(connection.invalidated)
                    self.assertFalse(self.control.close_event.is_set())
                finally:
                    self.control.unstall(stage)
                self.assertTrue(self.control.close_event.wait(2))
        with self.store.engine.connect() as fresh:
            self.assertEqual(fresh.execute(text("select 1")).scalar_one(), 1)

    def test_stalled_operation_control_statement_fails_closed(self):
        self.store.migrate()
        self._timeout_patch("DATABASE_NETWORK_TIMEOUT_SECONDS", .1)
        entered, release = self.control.stall("control_read")
        self.addCleanup(release.set)
        started = time.monotonic()
        with self.assertRaises(OperationControlUnavailable):
            check_cancelled(self.store, "missing-operation", 1)
        self._assert_bounded(started, .5)
        self.assertTrue(entered.is_set())
        release.set()
        self.assertTrue(self.control.close_event.wait(2))
        self.assertTrue(self._wait_for_bounded_pool_quiescent(self.store.database_bounds._pool_worker))
        self.assertEqual(self.store.engine.pool.checkedout(), 0)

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
        self.assertTrue(self.control.close_event.wait(2),
                        "late-created connection was not closed after control read timeout")

    def test_control_read_timeout_teardown_waits_for_pending_connect_cleanup(self):
        self._timeout_patch("DATABASE_CONNECT_TIMEOUT_SECONDS", 0.3)
        entered, release = self.control.stall("connect")
        self.addCleanup(release.set)
        original_connect = self.real_connect
        connect_started = threading.Event()
        connect_release = threading.Event()

        def gated_connect(*args, **kwargs):
            connect_started.set()
            if not connect_release.wait(5):
                raise RuntimeError("late connect gate was not released")
            return original_connect(*args, **kwargs)

        self.real_connect = gated_connect
        settle_done = threading.Event()
        settle_errors = []
        settle_thread = None
        try:
            started = time.monotonic()
            with self.assertRaises(OperationControlUnavailable):
                check_cancelled(self.store, "missing-operation", 1)
            self._assert_bounded(started)
            self.assertTrue(entered.wait(2), "control-read connect stall was not entered")

            def settle():
                try:
                    self._release_all_stalls()
                except BaseException as error:
                    settle_errors.append(error)
                finally:
                    settle_done.set()

            settle_thread = threading.Thread(
                target=settle, name="bounds-fixture-drain", daemon=True,
            )
            settle_thread.start()
            self.assertTrue(connect_started.wait(2), "late connect did not start")
            self.assertFalse(
                settle_done.is_set(),
                "teardown returned while pending connect cleanup was still active",
            )
            connect_release.set()
            self.assertTrue(settle_done.wait(2), "fixture cleanup drain did not finish")
            self.assertEqual(settle_errors, [])
            self.assertTrue(
                self.control.close_event.is_set(),
                "pending late connection was not closed before teardown returned",
            )
            self.real_connect = original_connect
            self.control.unstall("connect")
            with self.store.engine.connect() as peer:
                self.assertEqual(peer.execute(text("select 1")).scalar_one(), 1)
        finally:
            connect_release.set()
            self.control.unstall("connect")
            self.real_connect = original_connect
            if settle_thread is not None:
                settle_thread.join(5)
            self.control.close_event.wait(2)
        # The released worker still opens the database file. Let it finish before
        # cleanup removes the temporary directory.
        self.assertTrue(self.control.close_event.wait(10),
                        "late-created connection was not closed")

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
        expected = (
            ("statement_timeout", bounds_module.DATABASE_STATEMENT_TIMEOUT_MS),
            ("lock_timeout", bounds_module.DATABASE_LOCK_TIMEOUT_MS),
            ("idle_in_transaction_session_timeout",
             bounds_module.DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS),
        )
        for index, (name, limit) in enumerate(expected):
            with self.subTest(setting=name):
                statement = statements[index]
                self.assertIn(f"name = '{name}'", statement)
                self.assertIn("<= 0", statement)
                self.assertIn(f"> {limit}", statement)
                self.assertIn(f"'{limit}ms'", statement)
                self.assertIn("::text || 'ms'", statement)


if __name__ == "__main__":
    unittest.main()
