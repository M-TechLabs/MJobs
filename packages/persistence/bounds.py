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

import math
import threading
import time
from contextlib import nullcontext
from weakref import ref

from sqlalchemy import event
from sqlalchemy.pool import QueuePool, SingletonThreadPool
from sqlalchemy.pool.base import _ConnectionRecord

from packages.domain.sync_bounds import BoundedCallPool, BoundedCallTimeout


DATABASE_CONNECT_TIMEOUT_SECONDS = 10.0
DATABASE_PING_TIMEOUT_SECONDS = 2.0
DATABASE_NETWORK_TIMEOUT_SECONDS = 15.0
DATABASE_RESET_TIMEOUT_SECONDS = 2.0
DATABASE_FINALIZE_TIMEOUT_SECONDS = 2.0
DATABASE_SCOPE_TIMEOUT_SECONDS = 30.0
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


class _DatabaseScope:
    """One bounded dispatch owns all nested lifecycle work for a store block."""

    __slots__ = (
        "lock", "deadline", "abandoned", "active_code", "raws",
        "raw_epochs", "raw_owners", "call_deadline", "expired", "done", "abort_finished",
    )

    def __init__(self, deadline):
        self.lock = threading.Condition()
        self.deadline = deadline
        self.abandoned = False
        self.active_code = None
        self.raws = []
        self.raw_epochs = {}
        self.raw_owners = {}
        self.call_deadline = deadline
        self.expired = False
        self.done = False
        self.abort_finished = threading.Event()

    def try_set(self):
        with self.lock:
            if self.expired or time.monotonic() >= self.call_deadline:
                self.expired = True
                self.lock.notify_all()
                return False
            # The job lock excludes the caller's abandonment decision.
            self.clear_tracking_locked()
            self.done = True
            self.lock.notify_all()
            return True

    def is_set(self):
        with self.lock:
            return self.done

    def wait(self, _timeout):
        # The caller supervises the active driver call without another worker
        # handoff. A deadline shortened by the worker wakes this wait.
        with self.lock:
            while not self.done and not self.expired:
                remaining = self.call_deadline - time.monotonic()
                if remaining <= 0:
                    self.expired = True
                    break
                self.lock.wait(remaining)
            return self.done

    def live_locked(self):
        if not self.abandoned and not self.expired and time.monotonic() < self.call_deadline:
            return True
        self.expired = True
        self.lock.notify_all()
        # If the driver returned just past its limit, let the caller mark
        # ownership before the worker can unwind and check the raw back in.
        self.lock.wait_for(self.abort_finished.is_set)
        return False

    def start_call_locked(self, timeout, code):
        self.call_deadline = min(self.deadline, time.monotonic() + timeout)
        self.active_code = code
        self.lock.notify_all()

    def finish_call_locked(self):
        live = self.live_locked()
        if live:
            self.call_deadline = self.deadline
            self.active_code = None
            self.lock.notify_all()
        return live

    def clear_tracking_locked(self):
        self.raws.clear()
        self.raw_epochs.clear()
        self.raw_owners.clear()

    def track_locked(self, raw):
        if raw is not None and not any(item is raw for item in self.raws):
            self.raws.append(raw)

    def track(self, raw):
        with self.lock:
            if not self.abandoned:
                self.track_locked(raw)


_POOL_CLASSES = {}
# One shared daemon pool avoids leaving idle worker threads per Store engine.
_DATABASE_POOL = BoundedCallPool("mjobs-database-bounds", max_workers=64)


class _BoundedConnectionRecord(_ConnectionRecord):
    """Cover SQLAlchemy's in-place reconnects as well as new pool entries."""

    def __init__(self, pool):
        self._pool = pool
        super().__init__(pool)

    def _ConnectionRecord__connect(self):
        # SQLAlchemy 2.1 invokes this same private hook from __init__ and
        # get_connection (hard/soft invalidation, recycling and failed ping).
        # A timed-out worker must never mutate the slot returned to the pool.
        bounds = self._pool._mjobs_database_bounds
        if getattr(bounds._worker_state, "creating", False):
            return super()._ConnectionRecord__connect()

        prior_info = dict(self.record_info)

        def reconnect():
            candidate = _ConnectionRecord(self._pool, connect=False)
            candidate.record_info.update(prior_info)
            candidate.get_connection()
            return candidate

        candidate = bounds.create_record(reconnect)
        self.info.update(candidate.info)
        self.record_info.clear()
        self.record_info.update(candidate.record_info)
        self.finalize_callback.extend(candidate.finalize_callback)
        self.starttime = candidate.starttime
        self.fresh = candidate.fresh
        self.dbapi_connection = candidate.dbapi_connection
        candidate.dbapi_connection = None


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
        return bounds.create_record(lambda: _BoundedConnectionRecord(self))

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

    def __init__(self, bounds, connection, raw, cursor):
        self._bounds = bounds
        self._connection = connection
        self._raw = raw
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
                    self._connection, lambda: method(*args, **kwargs), raw=self._raw,
                    scope_cleanup=(name == "close"),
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
        # Each checked-out raw gets one ownership epoch when first used;
        # checkin removes it. Timeout abandonment and late close apply only
        # to the epoch that owned the raw, never a later peer checkout.
        self._abandoned = {}
        self._abandoned_epochs = {}
        self._raw_epochs = {}
        self._epoch_counter = 0
        self._scope_owners = {}
        self._scoped_driver_calls = {}
        self._deferred_close = {}
        self._closing = set()
        self._worker_state = threading.local()
        self._install_creator()
        self._install_dialect_methods()
        self._install_execution_context()
        engine._mjobs_database_bounds = self
        event.listen(engine, "checkout", self._capture_checkout)
        event.listen(engine, "checkin", self._forget_scoped_checkin)
        event.listen(engine, "invalidate", self._forget_invalidated)
        event.listen(engine, "close", self._forget_invalidated)
        event.listen(engine, "handle_error", self._handle_bounded_error)

    def _active_scope(self):
        return getattr(self._worker_state, "scope", None)

    def _capture_checkout(self, dbapi_connection, _record, fairy):
        raw = _raw_connection(dbapi_connection)
        scope = self._active_scope()
        if scope is not None:
            with scope.lock:
                self._claim_scope_raw_locked(scope, raw, fairy)
                if scope.live_locked():
                    return
                # The waiter may already have taken its abandonment snapshot.
                # Make this checkout part of the worker's late cleanup too.
                self._abandon_owned(raw, scope, scope.raw_epochs.get(id(raw)))
                raise DatabaseOperationTimeout(scope.active_code or "DATABASE_SCOPE_TIMEOUT")

    def _forget_checked_raw(self, raw, record=None):
        if raw is None:
            return
        owner = self._scope_owner(raw)
        with owner.lock if owner is not None else nullcontext():
            if record is not None:
                with self._lock:
                    key = id(raw)
                    if self._scoped_driver_calls.get(key):
                        epoch = self._raw_epoch_locked(raw)
                        self._mark_abandoned_locked(raw, epoch)
                        self._deferred_close[key] = epoch
                    if key in self._abandoned:
                        # Checkin listeners run before the record is published
                        # to the pool. Drop the raw without calling the driver.
                        if record.dbapi_connection is raw:
                            record.dbapi_connection = None
                        return
            if owner is not None:
                owner.raws = [item for item in owner.raws if item is not raw]
                owner.raw_epochs.pop(id(raw), None)
                owner.raw_owners.pop(id(raw), None)
            self._forget_raw_ownership(raw, owner)

    def _forget_scoped_checkin(self, dbapi_connection, record):
        # A connection returned to the pool is no longer owned by the scope
        # that checked it out.  Later abandonment must never condemn or close
        # a connection now held by another caller.
        self._forget_checked_raw(_raw_connection(dbapi_connection), record)

    def _forget_invalidated(self, dbapi_connection, _connection_record, _exception=None):
        # SQLAlchemy invalidates/closes a raw before its checkin event runs
        # with a null connection, so clean ownership here too.  An abandoned
        # raw is kept tracked for its own fail-closed late close.
        raw = _raw_connection(dbapi_connection)
        if raw is None:
            return
        with self._lock:
            if id(raw) in self._abandoned or self._scoped_driver_calls.get(id(raw)):
                return
        self._forget_checked_raw(raw)

    def run_bounded(self, fn, *, timeout=None):
        """Run store-owned database work through one bounded worker dispatch.

        The default 30-second scope can accommodate a 10-second connect and
        multiple healthy calls whose combined duration exceeds any single
        call's budget. It also caps the total time spent in the scope.
        The caller enforces the earlier of the active lifecycle call's own
        deadline and the scope deadline. Calls execute inline on one worker,
        and timed-out connections are abandoned and closed when they return.
        Pools that own per-thread connection state (for example SQLite
        SingletonThreadPool memory databases) stay on the caller thread.
        Nested work inherits the current deadline and cannot set a timeout.
        """
        if not callable(fn):
            raise TypeError("Bounded scope target must be callable")
        if self._active_scope() is not None:
            if timeout is not None:
                raise ValueError("Explicit timeout is unsupported inside a bounded database scope")
            return fn()
        if not isinstance(self.engine.pool, QueuePool):
            # SingletonThreadPool owns thread-local connections (SQLite
            # in-memory identity); keep checkout on the caller thread and
            # retain the per-call lifecycle bounds below.
            return fn()
        if timeout is None:
            timeout = DATABASE_SCOPE_TIMEOUT_SECONDS
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("Bounded scope timeout must be finite and positive")
        scope = _DatabaseScope(time.monotonic() + timeout)
        caller_thread = threading.current_thread()
        caller_name = caller_thread.name

        def execute_scope():
            worker_thread = threading.current_thread()
            previous_name = worker_thread.name
            if worker_thread is not caller_thread:
                # Preserve the initiating thread's name for thread-name-scoped
                # cancellation/polling hooks and SQL diagnostics while the
                # shared worker owns the scoped lifecycle work.
                worker_thread.name = caller_name
            self._worker_state.scope = scope
            try:
                result = fn()
            finally:
                self._worker_state.scope = None
                if worker_thread is not caller_thread:
                    worker_thread.name = previous_name
                with scope.lock:
                    live = scope.live_locked()
            if not live:
                raise DatabaseOperationTimeout(scope.active_code or "DATABASE_SCOPE_TIMEOUT")
            return result

        def abort_scope():
            # Mark under the same lock as checkin. No SQLAlchemy event or
            # driver callback runs on the deadline waiter.
            with scope.lock:
                scope.abandoned = True
                for item in scope.raws:
                    epoch = scope.raw_epochs.get(id(item))
                    self._abandon_owned(item, scope, epoch)

        def late_cleanup(_result, _failure):
            scope.abort_finished.wait()
            with scope.lock:
                abandoned = scope.abandoned
                tracked = [
                    (item, scope.raw_epochs.get(id(item)), scope.raw_owners.get(id(item)))
                    for item in scope.raws
                ]
                scope.clear_tracking_locked()
            for item, epoch, owner_ref in tracked:
                try:
                    abandoned_item = (
                        epoch is not None and self._is_abandoned_epoch(item, epoch)
                    )
                    owned = (
                        epoch is not None
                        and self._scope_owner(item) is scope
                        and self._raw_epoch_matches(item, epoch)
                    )
                    if abandoned_item:
                        owner = owner_ref() if owner_ref is not None else None
                        fairy = getattr(owner, "_dbapi_connection", owner)
                        if _raw_connection(fairy) is item:
                            self._invalidate_checkout(owner)
                        self._late_close(item, epoch)
                    elif owned and not abandoned:
                        try:
                            item.close()
                        except BaseException:
                            pass
                finally:
                    if epoch is None:
                        self._release_scope_owner(item, scope)
                    elif not self._is_abandoned_epoch(item, epoch):
                        self._finish_owned_raw(item, scope, epoch)

        timed_out = False

        def mark_timeout():
            nonlocal timed_out
            timed_out = True
            try:
                abort_scope()
            finally:
                with scope.lock:
                    scope.abort_finished.set()
                    scope.lock.notify_all()

        try:
            return self._pool_worker.run(
                execute_scope, timeout, on_late=late_cleanup, on_timeout=mark_timeout,
                completion=scope,
            )
        except BoundedCallTimeout:
            if not timed_out:
                # A nested bounded call raised BoundedCallTimeout as its own
                # error; preserve its identity instead of classifying this
                # scope as the timed-out owner.
                raise
            raise DatabaseOperationTimeout(
                scope.active_code or "DATABASE_SCOPE_TIMEOUT",
            ) from None

    # -- abandoned connection ownership -----------------------------------
    def _register_scope_owner(self, raw, scope):
        if raw is None:
            return
        with self._lock:
            self._scope_owners[id(raw)] = (raw, scope)

    def _release_scope_owner(self, raw, scope):
        if raw is None:
            return
        with self._lock:
            entry = self._scope_owners.get(id(raw))
            if entry is not None and entry[1] is scope:
                self._scope_owners.pop(id(raw), None)

    def _scope_owner(self, raw):
        if raw is None:
            return None
        with self._lock:
            entry = self._scope_owners.get(id(raw))
            return None if entry is None else entry[1]

    def _raw_epoch_locked(self, raw):
        entry = self._raw_epochs.get(id(raw))
        if entry is None or entry[0] is not raw:
            self._epoch_counter += 1
            entry = (raw, self._epoch_counter)
            self._raw_epochs[id(raw)] = entry
        return entry[1]

    def _raw_epoch(self, raw):
        if raw is None:
            return 0
        with self._lock:
            return self._raw_epoch_locked(raw)

    def _raw_epoch_matches(self, raw, epoch):
        if raw is None or epoch is None:
            return False
        with self._lock:
            entry = self._raw_epochs.get(id(raw))
            return entry is not None and entry[0] is raw and entry[1] == epoch

    def _claim_scope_raw_locked(self, scope, raw, owner=None):
        if raw is None:
            return
        scope.track_locked(raw)
        if owner is not None and callable(getattr(owner, "invalidate", None)):
            scope.raw_owners[id(raw)] = ref(owner)
        if id(raw) not in scope.raw_epochs:
            scope.raw_epochs[id(raw)] = self._raw_epoch(raw)
        self._register_scope_owner(raw, scope)

    def _forget_raw_ownership(self, raw, owner=None):
        if raw is None:
            return
        with self._lock:
            self._raw_epochs.pop(id(raw), None)
            self._abandoned.pop(id(raw), None)
            self._abandoned_epochs.pop(id(raw), None)
            if owner is not None:
                entry = self._scope_owners.get(id(raw))
                if entry is not None and entry[1] is owner:
                    self._scope_owners.pop(id(raw), None)

    def _finish_owned_raw(self, raw, scope, epoch):
        if raw is None or epoch is None:
            return
        with self._lock:
            entry = self._raw_epochs.get(id(raw))
            if entry is not None and entry[0] is raw and entry[1] == epoch:
                self._raw_epochs.pop(id(raw), None)
                self._abandoned_epochs.pop(id(raw), None)
                self._abandoned.pop(id(raw), None)
            owner_entry = self._scope_owners.get(id(raw))
            if owner_entry is not None and owner_entry[1] is scope:
                self._scope_owners.pop(id(raw), None)

    def _forget_abandoned_epoch(self, raw, epoch):
        if raw is None or epoch is None:
            return
        with self._lock:
            key = id(raw)
            entry = self._raw_epochs.get(key)
            if entry is not None and entry[0] is raw and entry[1] == epoch:
                self._raw_epochs.pop(key, None)
                self._scope_owners.pop(key, None)
            if self._abandoned_epochs.get(key) == epoch:
                self._abandoned.pop(key, None)
                self._abandoned_epochs.pop(key, None)

    def _mark_abandoned_locked(self, raw, epoch):
        self._abandoned[id(raw)] = raw
        self._abandoned_epochs[id(raw)] = epoch

    def _abandon_owned(self, raw, scope, epoch):
        if raw is None or epoch is None:
            return False
        with self._lock:
            owner_entry = self._scope_owners.get(id(raw))
            if owner_entry is None or owner_entry[1] is not scope:
                return False
            epoch_entry = self._raw_epochs.get(id(raw))
            if (
                epoch_entry is None
                or epoch_entry[0] is not raw
                or epoch_entry[1] != epoch
            ):
                return False
            self._mark_abandoned_locked(raw, epoch)
            return True

    def _abandon_unowned(self, raw, epoch):
        if raw is None or epoch is None:
            return False
        with self._lock:
            if id(raw) in self._scope_owners:
                return False
            epoch_entry = self._raw_epochs.get(id(raw))
            if (
                epoch_entry is None
                or epoch_entry[0] is not raw
                or epoch_entry[1] != epoch
            ):
                return False
            self._mark_abandoned_locked(raw, epoch)
            return True

    def _handle_bounded_error(self, context):
        # SQLAlchemy treats TimeoutError (and asyncio.TimeoutError, which is
        # the built-in in Python 3.11+) as an exit exception and invalidates
        # the connection. A borrowed connection owned by another scope must
        # survive an inner timeout; its owner releases it. The owner map stays
        # attached to a checked-out raw until checkin, so a late inner
        # callback still recognizes the outer owner after the outer scope
        # work has returned.
        if not isinstance(context.original_exception, TimeoutError):
            return
        connection = getattr(context, "connection", None)
        if connection is None:
            return
        try:
            raw = connection.connection.dbapi_connection
        except Exception:
            return
        owner = self._scope_owner(raw)
        if (getattr(context.original_exception, "code", None) == "DATABASE_CONNECTION_BUSY"
                or (owner is not None and owner is not self._active_scope())):
            context.is_disconnect = False
            context.invalidate_pool_on_disconnect = False

    def _abandon(self, raw, epoch=None):
        if raw is None:
            return False
        with self._lock:
            epoch_entry = self._raw_epochs.get(id(raw))
            if epoch is None:
                epoch = (
                    epoch_entry[1]
                    if epoch_entry is not None and epoch_entry[0] is raw
                    else None
                )
            elif (
                epoch_entry is None
                or epoch_entry[0] is not raw
                or epoch_entry[1] != epoch
            ):
                return False
            self._mark_abandoned_locked(raw, epoch)
            return True

    def _is_abandoned(self, raw):
        if raw is None:
            return False
        with self._lock:
            return id(raw) in self._abandoned

    def _is_abandoned_epoch(self, raw, epoch):
        if raw is None or epoch is None:
            return False
        with self._lock:
            return (
                id(raw) in self._abandoned
                and self._abandoned_epochs.get(id(raw)) == epoch
            )

    def _release_abandoned(self, raw, epoch=None):
        if raw is None:
            return
        with self._lock:
            if epoch is not None and self._abandoned_epochs.get(id(raw)) != epoch:
                return
            self._abandoned.pop(id(raw), None)
            self._abandoned_epochs.pop(id(raw), None)

    def _late_close(self, raw, epoch=None):
        if raw is None:
            return
        key = id(raw)
        with self._lock:
            if epoch is not None:
                epoch_entry = self._raw_epochs.get(key)
                if (self._abandoned_epochs.get(key) != epoch
                        or epoch_entry is None
                        or epoch_entry[0] is not raw or epoch_entry[1] != epoch):
                    return
                if self._scoped_driver_calls.get(key):
                    self._deferred_close[key] = epoch
                    return
            if key in self._closing:
                return
            self._closing.add(key)
        try:
            raw.close()
        except BaseException:
            pass
        finally:
            if epoch is None:
                self._release_abandoned(raw)
            else:
                self._forget_abandoned_epoch(raw, epoch)
            with self._lock:
                self._closing.discard(key)

    def _finish_scoped_driver(self, raw):
        with self._lock:
            self._scoped_driver_calls.pop(id(raw), None)
            epoch = self._deferred_close.pop(id(raw), None)
        if epoch is not None:
            self._late_close(raw, epoch)

    def _invalidate_checkout(self, connection):
        fairy = getattr(connection, "_dbapi_connection", connection)
        record = getattr(fairy, "_connection_record", None)
        raw = _raw_connection(fairy)
        invalidate = getattr(connection, "invalidate", None)
        if callable(invalidate):
            try:
                invalidate()
            except BaseException:
                # A user invalidation listener may raise before SQLAlchemy
                # gets to discard the raw. Keep it out of the pool anyway.
                with self._lock:
                    if record is not None and record.dbapi_connection is raw:
                        record.dbapi_connection = None

    # -- connection creation (connect/DNS/network) ------------------------
    def create_record(self, factory):
        def create():
            self._worker_state.creating = True
            try:
                return factory()
            finally:
                self._worker_state.creating = False

        def discard(record, _error):
            if record is not None:
                self._finalize_inline(record.close)

        scope = self._active_scope()
        if scope is not None:
            with scope.lock:
                if not scope.live_locked():
                    raise DatabaseOperationTimeout(scope.active_code or "DATABASE_CONNECT_TIMEOUT")
                scope.start_call_locked(DATABASE_CONNECT_TIMEOUT_SECONDS, "DATABASE_CONNECT_TIMEOUT")
            raw = None
            try:
                record = create()
                raw = _raw_connection(getattr(record, "dbapi_connection", None))
            finally:
                with scope.lock:
                    live = scope.finish_call_locked()
                    if live:
                        self._claim_scope_raw_locked(scope, raw)
            if live:
                return record
            discard(record, None)
            raise DatabaseOperationTimeout(
                scope.active_code or "DATABASE_CONNECT_TIMEOUT",
            ) from None
        try:
            timed_out = False

            def mark_timeout():
                nonlocal timed_out
                timed_out = True

            return self._pool_worker.run(
                create, DATABASE_CONNECT_TIMEOUT_SECONDS,
                on_late=discard, on_timeout=mark_timeout,
            )
        except BoundedCallTimeout:
            if not timed_out:
                raise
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

            # Store records own the whole deadline. Retain the creator bound
            # for dialects whose pool class does not use our record factory.
            if getattr(bounds._worker_state, "creating", False):
                return connect_once()

            scope = bounds._active_scope()
            if scope is not None:
                with scope.lock:
                    if not scope.live_locked():
                        raise DatabaseOperationTimeout(
                            scope.active_code or "DATABASE_CONNECT_TIMEOUT",
                        )
                    scope.start_call_locked(DATABASE_CONNECT_TIMEOUT_SECONDS, "DATABASE_CONNECT_TIMEOUT")
                raw = None
                try:
                    connection = connect_once()
                    raw = _raw_connection(connection)
                finally:
                    with scope.lock:
                        live = scope.finish_call_locked()
                        if live:
                            self._claim_scope_raw_locked(scope, raw)
                if live:
                    return connection
                try:
                    connection.close()
                except BaseException:
                    pass
                raise DatabaseOperationTimeout(
                    scope.active_code or "DATABASE_CONNECT_TIMEOUT",
                ) from None

            def close_late_connection(connection, _failure):
                if connection is not None:
                    try:
                        connection.close()
                    except BaseException:
                        pass

            timed_out = False

            def mark_timeout():
                nonlocal timed_out
                timed_out = True

            try:
                return bounds._pool_worker.run(
                    connect_once,
                    DATABASE_CONNECT_TIMEOUT_SECONDS,
                    on_late=close_late_connection,
                    on_timeout=mark_timeout,
                )
            except BoundedCallTimeout:
                if not timed_out:
                    raise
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
                # Literal defaults cap zero/unlimited and looser session timeouts
                # at the finite ceiling while preserving tighter or equal
                # configured bounds. pg_settings.setting is in milliseconds.
                cursor.execute(
                    "SELECT set_config('statement_timeout', CASE WHEN "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout') <= 0 OR "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'statement_timeout') > 30000 "
                    "THEN '30000ms' ELSE "
                    "(SELECT setting::bigint::text || 'ms' FROM pg_settings WHERE name = 'statement_timeout') "
                    "END, false)"
                )
                cursor.execute(
                    "SELECT set_config('lock_timeout', CASE WHEN "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'lock_timeout') <= 0 OR "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'lock_timeout') > 10000 "
                    "THEN '10000ms' ELSE "
                    "(SELECT setting::bigint::text || 'ms' FROM pg_settings WHERE name = 'lock_timeout') "
                    "END, false)"
                )
                cursor.execute(
                    "SELECT set_config('idle_in_transaction_session_timeout', CASE WHEN "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout') <= 0 OR "
                    "(SELECT setting::bigint FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout') > 60000 "
                    "THEN '60000ms' ELSE "
                    "(SELECT setting::bigint::text || 'ms' FROM pg_settings WHERE name = 'idle_in_transaction_session_timeout') "
                    "END, false)"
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
                if getattr(bounds._worker_state, "creating", False):
                    return create()
                connection = self.root_connection
                raw = connection.connection.dbapi_connection
                cursor = bounds.network_call(connection, create, raw=raw)
                return _BoundedCursor(bounds, connection, raw, cursor)

        self.dialect.execution_ctx_cls = BoundedExecutionContext

    def network_call(self, connection, invoke, *, raw=None, scope_cleanup=False):
        if raw is None:
            raw = connection.connection.dbapi_connection
        return self._run_owned(
            raw, connection, invoke, DATABASE_NETWORK_TIMEOUT_SECONDS,
            "DATABASE_NETWORK_TIMEOUT", scope_cleanup=scope_cleanup,
        )

    def _run_owned(
        self, raw, owner, invoke, timeout, code, *, silent=False, scope_cleanup=False,
        release_closed=False,
    ):
        scope = self._active_scope()
        cleanup = (silent or scope_cleanup
                   or code in {"DATABASE_RESET_TIMEOUT", "DATABASE_FINALIZE_TIMEOUT"})

        def reserve_driver():
            # Scoped raws can be used sequentially by another caller. During
            # its driver call, neither the owner nor a peer may use the raw.
            if raw is None:
                return False, False, None
            key = id(raw)
            with self._lock:
                if key in self._abandoned:
                    if cleanup:
                        return None
                    raise DatabaseOperationTimeout(code)
                if key in self._scoped_driver_calls:
                    if silent and self._scoped_driver_calls[key]:
                        epoch = self._raw_epoch_locked(raw)
                        self._mark_abandoned_locked(raw, epoch)
                        self._deferred_close[key] = epoch
                    if cleanup:
                        return None
                    raise DatabaseOperationTimeout("DATABASE_CONNECTION_BUSY")
                entry = self._scope_owners.get(key)
                borrowed = entry is not None and entry[1] is not scope
                guarded = scope is not None or borrowed
                if guarded:
                    self._scoped_driver_calls[key] = borrowed
                epoch = None if guarded else self._raw_epoch_locked(raw)
                return borrowed, guarded, epoch

        if scope is not None:
            with scope.lock:
                if not scope.live_locked():
                    if cleanup:
                        return None
                    raise DatabaseOperationTimeout(scope.active_code or "DATABASE_SCOPE_TIMEOUT")
                reservation = reserve_driver()
                if reservation is None:
                    return None
                borrowed, guarded, _epoch = reservation
                scope.start_call_locked(timeout, code)
                if not borrowed:
                    self._claim_scope_raw_locked(scope, raw, owner)
            try:
                try:
                    result = invoke()
                finally:
                    with scope.lock:
                        live = scope.finish_call_locked()
            finally:
                if guarded:
                    self._finish_scoped_driver(raw)
            if not live:
                if cleanup:
                    return None
                raise DatabaseOperationTimeout(scope.active_code or code)
            if release_closed:
                self._forget_checked_raw(raw)
            return result

        detached = threading.Event()
        reservation = reserve_driver()
        if reservation is None:
            return None
        borrowed, _guarded, epoch = reservation
        timed_out = False
        borrow_started = False

        def invoke_borrowed():
            nonlocal borrow_started
            borrow_started = True
            try:
                return invoke()
            finally:
                self._finish_scoped_driver(raw)

        def mark_timeout():
            nonlocal timed_out
            timed_out = True

        def late_cleanup(_result, failure):
            # The driver may return between expiry and invalidate(). Never
            # release the marker before the caller has relinquished ownership.
            detached.wait()
            if borrowed:
                if not borrow_started:
                    self._finish_scoped_driver(raw)
                return
            if release_closed and failure is None:
                self._forget_abandoned_epoch(raw, epoch)  # close already completed
            else:
                self._late_close(raw, epoch)

        try:
            result = self._pool_worker.run(
                invoke_borrowed if borrowed else invoke, timeout,
                on_late=late_cleanup, on_timeout=mark_timeout,
                completion=threading.Event() if borrowed else None,
            )
            if release_closed:
                self._forget_checked_raw(raw)
            return result
        except BaseException as error:
            if not timed_out:
                raise
            if borrowed:
                detached.set()
            else:
                try:
                    abandoned = self._abandon_unowned(raw, epoch)
                    if (
                        abandoned
                        and owner is not None
                        and self._scope_owner(raw) is None
                        and self._raw_epoch_matches(raw, epoch)
                    ):
                        self._invalidate_checkout(owner)
                finally:
                    detached.set()
            if not isinstance(error, BoundedCallTimeout):
                raise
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
            if getattr(bounds._worker_state, "creating", False):
                return original(connection, *args, **kwargs)
            if (name in {"do_close", "do_terminate"}
                    and getattr(bounds._worker_state, "finalizing", False)):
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
                if name == "do_terminate":
                    return bounds._finalize_inline(original, connection, *args, **kwargs)
                return original(connection, *args, **kwargs)

            owner = connection if name in {"do_rollback", "do_commit"} else None
            return bounds._run_owned(
                raw, owner, invoke, timeout, code, silent=silent,
                release_closed=name in {"do_close", "do_terminate"},
            )

        wrapper.__name__ = f"bounded_{name}"
        return wrapper

    # -- pool finalization -------------------------------------------------
    def _finalize_inline(self, fn, *args, **kwargs):
        # Already inside a worker. A nested close (including do_terminate's
        # do_close) must not queue behind its own job in a saturated pool.
        self._worker_state.finalizing = True
        try:
            return fn(*args, **kwargs)
        finally:
            self._worker_state.finalizing = False

    def finalize_pool(self, dispose):
        scope = self._active_scope()
        if scope is not None:
            with scope.lock:
                if not scope.live_locked():
                    return None
                scope.start_call_locked(DATABASE_FINALIZE_TIMEOUT_SECONDS, "DATABASE_FINALIZE_TIMEOUT")
            try:
                self._finalize_inline(dispose)
            finally:
                with scope.lock:
                    scope.finish_call_locked()
            return None
        timed_out = False

        def mark_timeout():
            nonlocal timed_out
            timed_out = True

        try:
            self._pool_worker.run(
                lambda: self._finalize_inline(dispose),
                DATABASE_FINALIZE_TIMEOUT_SECONDS,
                on_timeout=mark_timeout,
                run_if_abandoned=True,
            )
        except BoundedCallTimeout:
            if not timed_out:
                raise
            # Engine.dispose replaces the pool. The old pool remains owned
            # by this job even when its deadline expired while queued.
            return None
        return None


def install_database_bounds(engine):
    """Wrap an existing Store engine with bounded lifecycle operations."""
    if getattr(engine, "_mjobs_database_bounds", None) is not None:
        return engine._mjobs_database_bounds
    return DatabaseBounds(engine)
