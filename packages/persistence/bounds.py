"""Bounded synchronous database lifecycle operations (MJ-REQ-004).

SQLAlchemy's synchronous DBAPI connect, pre-ping, execute/fetch, reset and
close/terminate calls can block indefinitely on DNS, TCP/TLS, a stalled peer or
a driver lock.  The Store keeps its existing pool selection and capacity
behavior, while this module adds finite bounds to those lifecycle stages:

* connection creation, dialect initialization and session setup run in a bounded
  daemon worker; a connection that arrives after the deadline is closed later;
* cursor creation, execution, fetches, pre-ping, reset, commit and close run in daemon
  workers; a timed-out connection is condemned and detached so the pool creates
  a fresh bounded connection instead of reusing blocked state;
* PostgreSQL sessions receive server-side statement, lock and idle-in-transaction
  timeouts;
* pool disposal is bounded as one finalization step.

Python cannot force-kill a daemon thread blocked inside a native syscall.  The
caller is still bounded immediately, the timed-out connection is never reused,
and the worker closes it when the native call eventually returns.
"""
from __future__ import annotations

import threading

from sqlalchemy.pool import QueuePool, SingletonThreadPool

from packages.domain.sync_bounds import BoundedCallPool, BoundedCallTimeout


DATABASE_CONNECT_TIMEOUT_SECONDS = 10.0
DATABASE_PING_TIMEOUT_SECONDS = 2.0
DATABASE_NETWORK_TIMEOUT_SECONDS = 5.0
DATABASE_RESET_TIMEOUT_SECONDS = 2.0
DATABASE_FINALIZE_TIMEOUT_SECONDS = 2.0
DATABASE_STATEMENT_TIMEOUT_MS = 30_000
DATABASE_LOCK_TIMEOUT_MS = 10_000
DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS = 60_000


class DatabaseOperationTimeout(TimeoutError):
    """A bounded synchronous database lifecycle operation exceeded its limit."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _raw_connection(connection):
    if connection is None:
        return None
    return getattr(connection, "dbapi_connection", connection)


_POOL_CLASSES = {}
# One shared daemon pool avoids leaving idle worker threads per Store engine.
_DATABASE_POOL = BoundedCallPool("mjobs-database-bounds", max_workers=64)


class _BoundedPoolMixin:
    """Bound pool disposal and carry bounds across Engine.dispose/recreate."""

    def __init__(self, creator, *args, **kwargs):
        super().__init__(creator, *args, **kwargs)
        bounds = getattr(creator, "_mjobs_database_bounds", None)
        if bounds is not None:
            self._mjobs_database_bounds = bounds

    def _create_connection(self):
        # Keep pool capacity waiting and SingletonThreadPool thread ownership
        # on the caller. The record factory includes SQLAlchemy's connect
        # listeners, first-use mutex, dialect probes and initialization reset.
        bounds = getattr(self, "_mjobs_database_bounds", None)
        if bounds is None:
            return super()._create_connection()
        return bounds.create_record(super()._create_connection)

    def dispose(self):
        bounds = getattr(self, "_mjobs_database_bounds", None)
        if bounds is None:
            return super().dispose()
        return bounds.finalize_pool(super().dispose)

    def recreate(self):
        recreated = super().recreate()
        bounds = getattr(self, "_mjobs_database_bounds", None)
        if bounds is not None:
            recreated._mjobs_database_bounds = bounds
        return recreated


def bounded_pool_class(base_class):
    """Return a cached subclass of the dialect-selected pool class."""
    if not issubclass(base_class, (QueuePool, SingletonThreadPool)):
        return base_class
    bounded = _POOL_CLASSES.get(base_class)
    if bounded is None:
        bounded = type(
            f"Bounded{base_class.__name__}",
            (_BoundedPoolMixin, base_class),
            {"__module__": __name__},
        )
        _POOL_CLASSES[base_class] = bounded
    return bounded


class _BoundedCursor:
    """Keep DBAPI execution and result transport under the same ownership rule."""

    _network_methods = frozenset({
        "execute", "executemany", "fetchone", "fetchmany", "fetchall",
        "nextset", "scroll", "close",
    })

    def __init__(self, bounds, connection, cursor):
        self._bounds = bounds
        self._connection = connection
        self._cursor = cursor
        self._expired = False

    def __getattr__(self, name):
        method = getattr(self._cursor, name)
        if name not in self._network_methods:
            return method

        def call(*args, **kwargs):
            if self._expired:
                if name == "close":
                    return None
                raise DatabaseOperationTimeout("DATABASE_NETWORK_TIMEOUT")
            try:
                result = self._bounds.network_call(
                    self._connection, lambda: method(*args, **kwargs),
                )
            except DatabaseOperationTimeout:
                self._expired = True
                raise
            return self if result is self._cursor else result

        return call

    @property
    def arraysize(self):
        return self._cursor.arraysize

    @arraysize.setter
    def arraysize(self, value):
        self._cursor.arraysize = value


class DatabaseBounds:
    """Install finite lifecycle deadlines on one SQLAlchemy engine dialect/pool."""

    def __init__(self, engine):
        self.engine = engine
        self.dialect = engine.dialect
        self.backend = engine.dialect.name
        self._pool_worker = _DATABASE_POOL
        self._lock = threading.Lock()
        self._abandoned = {}
        self._creating = threading.local()
        self._install_creator()
        self._install_dialect_methods()
        self._install_execution_context()
        engine._mjobs_database_bounds = self

    # -- abandoned connection ownership -----------------------------------
    def _abandon(self, raw):
        if raw is None:
            return
        with self._lock:
            self._abandoned[id(raw)] = raw

    def _is_abandoned(self, raw):
        if raw is None:
            return False
        with self._lock:
            return id(raw) in self._abandoned

    def _release_abandoned(self, raw):
        if raw is None:
            return
        with self._lock:
            self._abandoned.pop(id(raw), None)

    def _late_close(self, raw):
        try:
            raw.close()
        except BaseException:
            pass
        finally:
            self._release_abandoned(raw)

    def _detach_without_blocking_close(self, connection):
        """Detach an acquired pool record before its blocked driver call ends."""
        invalidate = getattr(connection, "invalidate", None)
        if callable(invalidate):
            try:
                invalidate()
            except BaseException:
                pass

    # -- connection creation (connect/DNS/network) ------------------------
    def create_record(self, factory):
        def create():
            self._creating.active = True
            try:
                return factory()
            finally:
                self._creating.active = False

        def discard(record, _error):
            if record is not None:
                record.close()

        try:
            return self._pool_worker.run(
                create, DATABASE_CONNECT_TIMEOUT_SECONDS, on_late=discard,
            )
        except BoundedCallTimeout:
            raise DatabaseOperationTimeout("DATABASE_CONNECT_TIMEOUT") from None

    def _install_creator(self):
        pool = self.engine.pool
        original_invoke = pool._invoke_creator
        bounds = self

        def bounded_creator(connection_record):
            def connect_once():
                connection = original_invoke(connection_record)
                try:
                    bounds._configure_new_connection(connection)
                except BaseException:
                    try:
                        connection.close()
                    except BaseException:
                        pass
                    raise
                return connection

            # Initial creation already owns the entire connect deadline.
            # An invalidated record may also reconnect in place.
            if getattr(bounds._creating, "active", False):
                return connect_once()

            def close_late_connection(connection, _failure):
                if connection is not None:
                    try:
                        connection.close()
                    except BaseException:
                        pass

            try:
                return bounds._pool_worker.run(
                    connect_once,
                    DATABASE_CONNECT_TIMEOUT_SECONDS,
                    on_late=close_late_connection,
                )
            except BoundedCallTimeout:
                raise DatabaseOperationTimeout("DATABASE_CONNECT_TIMEOUT") from None

        bounded_creator._mjobs_database_bounds = bounds
        pool._creator = bounded_creator
        pool._mjobs_database_bounds = bounds

    def _configure_new_connection(self, connection):
        if self.backend != "postgresql":
            return
        previous_autocommit = getattr(connection, "autocommit", None)
        if previous_autocommit is False:
            connection.autocommit = True
        try:
            cursor = connection.cursor()
            try:
                # Trusted integer constants only; never caller or URL text.
                cursor.execute(f"SET statement_timeout = {int(DATABASE_STATEMENT_TIMEOUT_MS)}")
                cursor.execute(f"SET lock_timeout = {int(DATABASE_LOCK_TIMEOUT_MS)}")
                cursor.execute(
                    "SET idle_in_transaction_session_timeout = "
                    f"{int(DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS)}"
                )
            finally:
                cursor.close()
        finally:
            if previous_autocommit is False:
                connection.autocommit = False

    def _install_execution_context(self):
        bounds = self

        class BoundedExecutionContext(self.dialect.execution_ctx_cls):
            def create_cursor(self):
                create = super().create_cursor
                if getattr(bounds._creating, "active", False):
                    return create()
                connection = self.root_connection
                cursor = bounds.network_call(connection, create)
                return _BoundedCursor(bounds, connection, cursor)

        self.dialect.execution_ctx_cls = BoundedExecutionContext

    def network_call(self, connection, invoke):
        raw = connection.connection.dbapi_connection
        return self._run_owned(
            raw, connection, invoke, DATABASE_NETWORK_TIMEOUT_SECONDS,
            "DATABASE_NETWORK_TIMEOUT",
        )

    def _run_owned(self, raw, owner, invoke, timeout, code, *, silent=False):
        detached = threading.Event()

        def late_cleanup(_result, failure):
            # The driver may return between expiry and invalidate(). Never
            # release the marker before the caller has relinquished ownership.
            detached.wait()
            if silent and failure is None:
                self._release_abandoned(raw)  # close already completed
            else:
                self._late_close(raw)

        try:
            return self._pool_worker.run(invoke, timeout, on_late=late_cleanup)
        except BoundedCallTimeout:
            try:
                self._abandon(raw)
                if owner is not None:
                    self._detach_without_blocking_close(owner)
            finally:
                detached.set()
            if not silent:
                raise DatabaseOperationTimeout(code) from None

    # -- dialect lifecycle calls ------------------------------------------
    def _install_dialect_methods(self):
        dialect = self.dialect
        for name in ("do_ping", "do_rollback", "do_commit", "do_close", "do_terminate"):
            original = getattr(dialect, name)
            setattr(dialect, name, self._wrap_lifecycle(name, original))

    def _wrap_lifecycle(self, name, original):
        bounds = self

        def wrapper(connection, *args, **kwargs):
            if getattr(bounds._creating, "active", False):
                return original(connection, *args, **kwargs)
            raw = _raw_connection(connection)
            if bounds._is_abandoned(raw):
                if name == "do_ping":
                    return False
                return None
            if name == "do_ping":
                timeout = DATABASE_PING_TIMEOUT_SECONDS
                code = "DATABASE_PING_TIMEOUT"
                silent = False
            elif name == "do_rollback":
                timeout = DATABASE_RESET_TIMEOUT_SECONDS
                code = "DATABASE_RESET_TIMEOUT"
                silent = False
            elif name == "do_commit":
                timeout = DATABASE_NETWORK_TIMEOUT_SECONDS
                code = "DATABASE_NETWORK_TIMEOUT"
                silent = False
            else:
                timeout = DATABASE_FINALIZE_TIMEOUT_SECONDS
                code = "DATABASE_FINALIZE_TIMEOUT"
                silent = True

            def invoke():
                return original(connection, *args, **kwargs)

            owner = connection if name in {"do_rollback", "do_commit"} else None
            return bounds._run_owned(raw, owner, invoke, timeout, code, silent=silent)

        wrapper.__name__ = f"bounded_{name}"
        return wrapper

    # -- pool finalization -------------------------------------------------
    def finalize_pool(self, dispose):
        def bounded_dispose():
            dispose()

        try:
            self._pool_worker.run(
                bounded_dispose,
                DATABASE_FINALIZE_TIMEOUT_SECONDS,
            )
        except BoundedCallTimeout:
            # The caller is bounded now; any late closes remain owned by their
            # own bounded lifecycle workers and abandoned-connection cleanup.
            return None
        return None


def install_database_bounds(engine):
    """Wrap an existing Store engine with bounded lifecycle operations."""
    if getattr(engine, "_mjobs_database_bounds", None) is not None:
        return engine._mjobs_database_bounds
    return DatabaseBounds(engine)
