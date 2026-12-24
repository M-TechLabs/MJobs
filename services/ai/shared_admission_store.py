"""SQLAlchemy-backed shared AI admission authority.

The metadata is private to this module so callers can create the tables in an
explicit schema migration. Workspace identifiers are hashed before storage;
prompts, tasks, profiles, and other request data never enter this ledger.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import time
from typing import Any

from sqlalchemy import BigInteger, Column, Float, Integer, MetaData, String, Table, func, insert, inspect, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url

from services.ai.shared_admission import (
    MAX_BUDGET_MICROS, AdmissionBudget, AdmissionLimitScope, SharedAdmissionRejected,
    SharedAdmissionUnavailableError, SharedBudgetDispositionError, SharedBudgetRejected,
)


_metadata = MetaData()
_locks = Table(
    "ai_admission_scope_locks", _metadata,
    Column("scope_key", String(64), primary_key=True),
)
_leases = Table(
    "ai_admission_leases", _metadata,
    Column("owner_token", String(200), primary_key=True),
    Column("workspace_key", String(64), nullable=False),
    Column("provider_key", String(64), nullable=False),
    Column("expires_at", Float, nullable=False),
    Column("state", String(16), nullable=False),
)
_lease_scopes = Table(
    "ai_admission_lease_scopes", _metadata,
    Column("owner_token", String(200), primary_key=True),
    Column("scope_key", String(64), primary_key=True),
    Column("window_id", Integer, nullable=False),
    Column("rate_enabled", Integer, nullable=False),
    Column("dispatched", Integer, nullable=False),
)
_rates = Table(
    "ai_admission_rate_windows", _metadata,
    Column("scope_key", String(64), primary_key=True),
    Column("window_id", Integer, primary_key=True),
    Column("reserved", Integer, nullable=False),
    Column("dispatched", Integer, nullable=False),
)
# Budget tables live in their own metadata so the frozen 20261213ai01 parity
# check keeps its original table set; they are created by 20261215ai02.
_budget_metadata = MetaData()
_budget_totals = Table(
    "ai_budget_scope_totals", _budget_metadata,
    Column("scope_key", String(64), primary_key=True),
    Column("settled_micros", BigInteger, nullable=False),
    Column("held_micros", BigInteger, nullable=False),
)
_budget_holds = Table(
    "ai_budget_holds", _budget_metadata,
    Column("owner_token", String(200), primary_key=True),
    Column("scope_key", String(64), primary_key=True),
    Column("liability_micros", BigInteger, nullable=False),
    # held: liability counted, not yet dispatched or settled.
    # uncertain: dispatched, released without verified cost; never refunded.
    # over_liability: dispatched cost exceeded the reserved liability; blocks
    #   the covered scopes until an operator acknowledges the overage.
    # acknowledged: operator explicitly disposed an over_liability hold; the
    #   full observed cost remains recorded in settled_micros and totals.
    # refunded: never dispatched; released or expired pre-dispatch.
    # settled: dispatched and settled with verified integer micros.
    Column("state", String(16), nullable=False),
    Column("settled_micros", BigInteger, nullable=True),
)
_FINALIZATION_LOCK_TIMEOUT_SECONDS = 0.25
_DISPOSITION_LOCK_TIMEOUT_SECONDS = 5.0


def validate_shared_admission_database_url(url: str) -> None:
    """Accept only durable database bindings supported by shared admission."""
    try:
        parsed = make_url(url)
    except Exception:
        raise ValueError("Invalid database URL for shared AI admission") from None
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        if (not parsed.database or parsed.database == ":memory:"
                or parsed.query.get("mode") == "memory"
                or parsed.database.startswith("file::memory:")):
            raise ValueError("Shared AI admission requires a file-backed database")
    elif backend == "postgresql":
        if not parsed.host or not parsed.database:
            raise ValueError("Shared AI admission requires a bound database")
    else:
        raise ValueError("Shared AI admission requires SQLite or PostgreSQL")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _scope(workspace_key: str, scope: AdmissionLimitScope, provider_key: str) -> str:
    identity = provider_key if scope.name == "provider" else "workspace"
    return _digest(json.dumps((workspace_key, scope.name, identity), separators=(",", ":")))


def _budget_tables_present(connection) -> bool:
    """Durable schema detection: the ledger exists only after 20261215ai02."""
    inspector = inspect(connection)
    return (inspector.has_table("ai_budget_holds")
            and inspector.has_table("ai_budget_scope_totals"))


def _budget_scope(workspace_key: str, name: str, provider_key: str, task_key: str | None = None) -> str:
    if name == "provider":
        identity = provider_key
    elif name == "task":
        identity = task_key or ""
    else:
        identity = "workspace"
    return _digest(json.dumps(("budget", workspace_key, name, identity), separators=(",", ":")))


def _database_time(connection) -> float:
    dialect = connection.dialect.name
    if dialect == "postgresql":
        value = connection.execute(select(func.extract("epoch", func.clock_timestamp()))).scalar_one()
    elif dialect == "sqlite":
        # SQLite's clock comes from its own VFS. julianday retains subsecond
        # precision on supported runtimes and avoids a process clock boundary.
        value = connection.exec_driver_sql(
            "SELECT (julianday('now') - 2440587.5) * 86400.0"
        ).scalar_one()
    else:
        raise SharedAdmissionUnavailableError()
    result = float(value)
    if not math.isfinite(result):
        raise SharedAdmissionUnavailableError()
    return result


def _insert_ignore(connection, table, values, keys):
    factory = {"sqlite": sqlite_insert, "postgresql": pg_insert}.get(connection.dialect.name)
    if factory is None:
        raise SharedAdmissionUnavailableError()
    connection.execute(factory(table).values(**values).on_conflict_do_nothing(index_elements=keys))


class SQLAlchemySharedAdmissionAuthority:
    """Reserve global and provider slots/rate tokens in one DB transaction."""

    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def create_test_schema(engine) -> None:
        """Create private tables for isolated tests; production needs a migration."""
        _metadata.create_all(engine)
        _budget_metadata.create_all(engine)

    @staticmethod
    @contextmanager
    def _acquire_transaction(engine, deadline):
        with engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                previous_busy_ms = int(connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
                try:
                    remaining = max(0.0, deadline - time.monotonic())
                    connection.exec_driver_sql(
                        f"PRAGMA busy_timeout={min(25, max(0, math.ceil(remaining * 1000)))}")
                    yield connection
                finally:
                    connection.exec_driver_sql(f"PRAGMA busy_timeout={previous_busy_ms}")
            elif connection.dialect.name == "postgresql":
                remaining_ms = max(1, math.ceil((deadline - time.monotonic()) * 1000))
                connection.execute(text("SELECT set_config('lock_timeout', :timeout, true)"),
                                   {"timeout": f"{remaining_ms}ms"})
                yield connection
            else:
                raise SharedAdmissionUnavailableError()

    def acquire(
        self, *, workspace_id: str, provider: str, owner_token: str,
        timeout_seconds: float, lease_seconds: float,
        limits: tuple[AdmissionLimitScope, ...], rate_window_seconds: float,
        cancellation_event: Any = None, budget: AdmissionBudget | None = None,
    ):
        if budget is not None and type(budget) is not AdmissionBudget:
            raise ValueError("Invalid shared admission request")
        if (not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 512
                or not isinstance(provider, str) or not provider or len(provider) > 64
                or not isinstance(owner_token, str) or not owner_token or len(owner_token) > 200
                or not math.isfinite(timeout_seconds) or timeout_seconds < 0
                or not math.isfinite(lease_seconds) or lease_seconds <= 0
                or not math.isfinite(rate_window_seconds) or rate_window_seconds <= 0
                or len(limits) != 2 or {limit.name for limit in limits} != {"workspace", "provider"}):
            raise ValueError("Invalid shared admission request")
        workspace_key = _digest("workspace:" + workspace_id)
        provider_key = _digest("provider:" + provider.casefold())
        resolved = [(limit, _scope(workspace_key, limit, provider_key)) for limit in limits]
        budget_resolved = ()
        if budget is not None:
            budget_resolved = tuple(
                (name, _budget_scope(workspace_key, name, provider_key, budget.task), ceiling)
                for name, ceiling in (("workspace", budget.workspace_ceiling_micros),
                                      ("provider", budget.provider_ceiling_micros),
                                      ("task", budget.task_ceiling_micros))
                if ceiling is not None
            )
        deadline = time.monotonic() + timeout_seconds
        while True:
            if cancellation_event is not None and cancellation_event.is_set():
                raise SharedAdmissionUnavailableError()
            try:
                return self._acquire_once(workspace_key, provider_key, owner_token,
                                          lease_seconds, rate_window_seconds, resolved,
                                          deadline, budget, budget_resolved)
            except _ConcurrencyFull as full:
                if time.monotonic() >= deadline:
                    raise SharedAdmissionRejected("concurrency", full.limit, full.current) from None
                time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))
            except Exception as error:
                if not _is_lock_wait_error(error):
                    raise
                if cancellation_event is not None and cancellation_event.is_set():
                    raise SharedAdmissionUnavailableError() from None
                if time.monotonic() >= deadline:
                    raise SharedAdmissionUnavailableError() from None
                time.sleep(min(0.01, max(0.001, deadline - time.monotonic())))

    def _acquire_once(self, workspace_key, provider_key, token, lease_seconds, window_seconds, resolved,
                      deadline, budget=None, budget_resolved=()):
        with self._acquire_transaction(self.engine, deadline) as connection:
            if connection.dialect.name == "sqlite":
                # Short busy waits return control regularly for cancellation.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            scope_keys = sorted({key for _limit, key in resolved}
                                | {key for _name, key, _ceiling in budget_resolved})
            for key in scope_keys:
                _insert_ignore(connection, _locks, {"scope_key": key}, ["scope_key"])
            # Lock every affected key in stable order to serialize cross-process
            # decisions on PostgreSQL; SQLite has already acquired its write lock.
            connection.execute(select(_locks.c.scope_key).where(
                _locks.c.scope_key.in_(scope_keys)).order_by(_locks.c.scope_key).with_for_update()).all()
            # Sample only after owning the stable scope fence so lock contention
            # cannot carry a decision across a rate-window or expiry boundary.
            now = _database_time(connection)
            # Legacy 20261213ai01 schemas lack the optional budget tables. Only a
            # budgeted request requires them; an unbudgeted request never touches them.
            budget_present = _budget_tables_present(connection)
            if budget is not None and not budget_present:
                # Fail closed: a monetary ceiling cannot be enforced without its ledger.
                raise SharedAdmissionUnavailableError()
            duplicate = connection.execute(select(_leases.c.state).where(
                _leases.c.owner_token == token)).scalar_one_or_none()
            if duplicate is not None:
                raise SharedAdmissionUnavailableError()
            self._recover_expired(connection, now, scope_keys, budget_present)
            for limit, key in resolved:
                active = connection.execute(select(func.count()).select_from(_lease_scopes.join(
                    _leases, _lease_scopes.c.owner_token == _leases.c.owner_token)).where(
                    _lease_scopes.c.scope_key == key,
                    or_(_leases.c.state == "dispatched",
                        (_leases.c.state == "active") & (_leases.c.expires_at > now))
                )).scalar_one()
                if active >= limit.concurrency_limit:
                    raise _ConcurrencyFull(active, limit.concurrency_limit)
            if budget is not None:
                # Monetary ceilings are decided before any rate token is taken. Any
                # rejection raises inside this transaction, so no partial hold commits.
                for name, key, ceiling in budget_resolved:
                    _insert_ignore(connection, _budget_totals,
                                   {"scope_key": key, "settled_micros": 0, "held_micros": 0},
                                   ["scope_key"])
                    totals = connection.execute(select(_budget_totals).where(
                        _budget_totals.c.scope_key == key).with_for_update()).mappings().one()
                    committed = totals["settled_micros"] + totals["held_micros"]
                    blocked = connection.execute(select(func.count()).select_from(
                        _budget_holds).where(
                        _budget_holds.c.scope_key == key,
                        _budget_holds.c.state.in_(("uncertain", "over_liability")),
                    )).scalar_one()
                    if blocked or committed + budget.liability_micros > ceiling:
                        raise SharedBudgetRejected(name, ceiling, committed)
                for name, key, ceiling in budget_resolved:
                    connection.execute(update(_budget_totals).where(
                        _budget_totals.c.scope_key == key
                    ).values(held_micros=_budget_totals.c.held_micros + budget.liability_micros))
                connection.execute(insert(_budget_holds), [
                    {"owner_token": token, "scope_key": key,
                     "liability_micros": budget.liability_micros, "state": "held",
                     "settled_micros": None}
                    for _name, key, _ceiling in budget_resolved
                ])
            scoped_windows = []
            for limit, key in resolved:
                window_id = math.floor(now / window_seconds)
                if limit.request_rate_limit is not None:
                    _insert_ignore(connection, _rates, {"scope_key": key, "window_id": window_id,
                                                        "reserved": 0, "dispatched": 0},
                                   ["scope_key", "window_id"])
                    rate = connection.execute(select(_rates).where(
                        _rates.c.scope_key == key, _rates.c.window_id == window_id
                    ).with_for_update()).mappings().one()
                    current = rate["reserved"] + rate["dispatched"]
                    if current >= limit.request_rate_limit:
                        raise SharedAdmissionRejected("rate", limit.request_rate_limit, current)
                    connection.execute(update(_rates).where(
                        _rates.c.scope_key == key, _rates.c.window_id == window_id
                    ).values(reserved=_rates.c.reserved + 1))
                scoped_windows.append((key, window_id, limit.request_rate_limit is not None))
            connection.execute(insert(_leases).values(
                owner_token=token, workspace_key=workspace_key, provider_key=provider_key,
                expires_at=now + lease_seconds, state="active"))
            connection.execute(insert(_lease_scopes), [
                {"owner_token": token, "scope_key": key, "window_id": window_id,
                 "rate_enabled": int(rate_enabled), "dispatched": 0}
                for key, window_id, rate_enabled in scoped_windows
            ])
        return SQLAlchemyAdmissionLease(
            self.engine, token,
            rate_limits={key: limit.request_rate_limit for limit, key in resolved},
            rate_window_seconds=window_seconds,
        )

    @staticmethod
    def _budget_scope_keys(
        workspace_id: str, provider: str, task: str | None = None,
    ) -> dict[str, str]:
        if (not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 512
                or not isinstance(provider, str) or not provider or len(provider) > 64
                or (task is not None and (not isinstance(task, str) or len(task) > 64))):
            raise ValueError("Invalid shared admission request")
        workspace_key = _digest("workspace:" + workspace_id)
        provider_key = _digest("provider:" + provider.casefold())
        scopes = {
            "workspace": _budget_scope(workspace_key, "workspace", provider_key),
            "provider": _budget_scope(workspace_key, "provider", provider_key),
        }
        if task is not None:
            scopes["task"] = _budget_scope(workspace_key, "task", provider_key, task)
        return scopes

    @staticmethod
    def _scope_budget_totals(connection, scopes: dict[str, str]) -> dict[str, dict[str, object]]:
        rows = connection.execute(select(_budget_totals).where(
            _budget_totals.c.scope_key.in_(tuple(scopes.values()))
        )).mappings().all()
        blocked_rows = connection.execute(select(
            _budget_holds.c.scope_key, _budget_holds.c.state
        ).where(
            _budget_holds.c.scope_key.in_(tuple(scopes.values())),
            _budget_holds.c.state.in_(("uncertain", "over_liability")),
        )).mappings().all()
        by_key = {row["scope_key"]: row for row in rows}
        blocked_by_key: dict[str, set[str]] = {}
        for row in blocked_rows:
            blocked_by_key.setdefault(row["scope_key"], set()).add(row["state"])
        result: dict[str, dict[str, object]] = {}
        for name, key in scopes.items():
            row = by_key.get(key)
            settled = int(row["settled_micros"]) if row is not None else 0
            held = int(row["held_micros"]) if row is not None else 0
            states = blocked_by_key.get(key, set())
            result[name] = {
                "settled_micros": settled,
                "held_micros": held,
                "committed_micros": settled + held,
                "blocked": bool(states),
                "blocked_state": sorted(states)[0] if states else None,
            }
        return result

    def read_budget_totals(
        self,
        *,
        workspace_id: str,
        provider: str,
        task: str | None = None,
    ) -> dict[str, dict[str, object]]:
        """Read committed micros for the workspace, provider and optional task scopes."""
        scopes = self._budget_scope_keys(workspace_id, provider, task)
        with self.engine.connect() as connection:
            if not _budget_tables_present(connection):
                raise SharedAdmissionUnavailableError()
            return self._scope_budget_totals(connection, scopes)

    def list_blocked_budget_holds(
        self,
        *,
        workspace_id: str,
        provider: str,
        task: str | None = None,
    ) -> dict[str, object]:
        """Read blocked holds and scope totals without mutating the ledger."""
        scopes = self._budget_scope_keys(workspace_id, provider, task)
        names = {key: name for name, key in scopes.items()}
        with self.engine.connect() as connection:
            if not _budget_tables_present(connection):
                raise SharedAdmissionUnavailableError()
            totals = self._scope_budget_totals(connection, scopes)
            rows = connection.execute(select(_budget_holds).where(
                _budget_holds.c.scope_key.in_(tuple(scopes.values())),
                _budget_holds.c.state.in_(("uncertain", "over_liability")),
            ).order_by(_budget_holds.c.owner_token, _budget_holds.c.scope_key)).mappings().all()
        grouped: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            grouped.setdefault(str(row["owner_token"]), []).append({
                "scope": names.get(row["scope_key"], "other"),
                "state": row["state"],
                "liability_micros": int(row["liability_micros"]),
                "settled_micros": (None if row["settled_micros"] is None
                                   else int(row["settled_micros"])),
            })
        return {
            "scopes": totals,
            "blocked_holds": [
                {"owner_token": owner_token, "holds": holds}
                for owner_token, holds in sorted(grouped.items())
            ],
        }

    def dispose_blocked_budget_hold(
        self,
        *,
        workspace_id: str,
        provider: str,
        task: str | None = None,
        owner_token: str,
        action: str,
        verified_cost_micros: int | None = None,
    ) -> dict[str, object]:
        """Atomically apply one explicit operator disposition to a blocked attempt.

        ``settle_verified_cost`` finalizes every ``uncertain`` hold for the
        attempt with a verified nonnegative integer USD-micro cost. A cost above
        any hold's reserved liability becomes ``over_liability`` again and keeps
        the covered scopes blocked. ``acknowledge_over_liability`` clears the
        block on ``over_liability`` holds whose observed cost is already booked.
        All scope rows for the attempt must be in the expected state, so retries
        and cross-workspace guesses never partially change the ledger.
        """
        if action not in {"settle_verified_cost", "acknowledge_over_liability"}:
            raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
        if not isinstance(owner_token, str) or not owner_token or len(owner_token) > 200:
            raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
        if action == "settle_verified_cost":
            if (type(verified_cost_micros) is not int
                    or not 0 <= verified_cost_micros <= MAX_BUDGET_MICROS):
                raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
        elif verified_cost_micros is not None:
            raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID")
        try:
            scopes = self._budget_scope_keys(workspace_id, provider, task)
        except ValueError:
            raise SharedBudgetDispositionError("AI_BUDGET_DISPOSITION_INVALID") from None
        deadline = time.monotonic() + _DISPOSITION_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                return self._dispose_blocked_budget_hold_once(
                    scopes=scopes,
                    owner_token=owner_token,
                    action=action,
                    verified_cost_micros=verified_cost_micros,
                    task_filtered=task is not None,
                    deadline=deadline,
                )
            except _FinalizationLockWait:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SharedAdmissionUnavailableError() from None
                time.sleep(min(0.01, max(0.001, remaining)))

    def _dispose_blocked_budget_hold_once(
        self,
        *,
        scopes: dict[str, str],
        owner_token: str,
        action: str,
        verified_cost_micros: int | None,
        task_filtered: bool,
        deadline: float,
    ) -> dict[str, object]:
        names = {key: name for name, key in scopes.items()}
        scope_keys = set(scopes.values())
        workspace_provider_keys = {scopes["workspace"], scopes["provider"]}
        try:
            with self._acquire_transaction(self.engine, deadline) as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                if not _budget_tables_present(connection):
                    raise SharedAdmissionUnavailableError()
                hold_keys = set(connection.execute(select(_budget_holds.c.scope_key).where(
                    _budget_holds.c.owner_token == owner_token
                )).scalars().all())
                allowed_keys = {scopes["workspace"], scopes["provider"]}
                if task_filtered:
                    allowed_keys.add(scopes["task"])
                if (not hold_keys or not (hold_keys & scope_keys)
                        or not hold_keys <= allowed_keys):
                    raise SharedBudgetDispositionError("AI_BUDGET_HOLD_NOT_FOUND")
                lock_keys = sorted(hold_keys | scope_keys)
                for key in lock_keys:
                    _insert_ignore(connection, _locks, {"scope_key": key}, ["scope_key"])
                connection.execute(select(_locks.c.scope_key).where(
                    _locks.c.scope_key.in_(lock_keys)).order_by(_locks.c.scope_key)
                    .with_for_update()).all()
                holds = connection.execute(select(_budget_holds).where(
                    _budget_holds.c.owner_token == owner_token
                ).order_by(_budget_holds.c.scope_key).with_for_update()).mappings().all()
                expected_state = (
                    "uncertain" if action == "settle_verified_cost" else "over_liability"
                )
                if not holds or any(row["state"] != expected_state for row in holds):
                    raise SharedBudgetDispositionError("AI_BUDGET_HOLD_NOT_ACTIONABLE")
                if action == "settle_verified_cost":
                    for row in holds:
                        liability = int(row["liability_micros"])
                        changed = connection.execute(update(_budget_totals).where(
                            _budget_totals.c.scope_key == row["scope_key"],
                            _budget_totals.c.held_micros >= liability,
                        ).values(
                            held_micros=_budget_totals.c.held_micros - liability,
                            settled_micros=_budget_totals.c.settled_micros + verified_cost_micros,
                        )).rowcount
                        if changed != 1:
                            raise SharedAdmissionUnavailableError()
                    for row in holds:
                        new_state = (
                            "over_liability"
                            if verified_cost_micros > int(row["liability_micros"])
                            else "settled"
                        )
                        changed = connection.execute(update(_budget_holds).where(
                            _budget_holds.c.owner_token == owner_token,
                            _budget_holds.c.scope_key == row["scope_key"],
                            _budget_holds.c.state == "uncertain",
                        ).values(state=new_state, settled_micros=verified_cost_micros)).rowcount
                        if changed != 1:
                            raise SharedAdmissionUnavailableError()
                else:
                    changed = connection.execute(update(_budget_holds).where(
                        _budget_holds.c.owner_token == owner_token,
                        _budget_holds.c.state == "over_liability",
                    ).values(state="acknowledged")).rowcount
                    if changed != len(holds):
                        raise SharedAdmissionUnavailableError()
                totals = self._scope_budget_totals(connection, scopes)
                resulting = connection.execute(select(_budget_holds).where(
                    _budget_holds.c.owner_token == owner_token
                ).order_by(_budget_holds.c.scope_key)).mappings().all()
        except Exception as error:
            if _is_lock_wait_error(error):
                raise _FinalizationLockWait() from None
            raise
        return {
            "owner_token": owner_token,
            "action": action,
            "holds": [{
                "scope": names.get(
                    row["scope_key"],
                    "other" if row["scope_key"] in workspace_provider_keys else "task",
                ),
                "state": row["state"],
                "liability_micros": int(row["liability_micros"]),
                "settled_micros": (None if row["settled_micros"] is None
                                   else int(row["settled_micros"])),
            } for row in resulting],
            "scopes": totals,
        }

    @staticmethod
    def _recover_expired(connection, now, scope_keys, budget_present=True):
        expired = connection.execute(select(_leases.c.owner_token).select_from(
            _leases.join(_lease_scopes, _leases.c.owner_token == _lease_scopes.c.owner_token)
        ).where(_lease_scopes.c.scope_key.in_(scope_keys),
                # A dispatched transport may still be running after its
                # admission lease expires. A crash therefore fails closed:
                # only pre-dispatch reservations are recoverable by time, and
                # dispatched work needs owner-fenced completion. Any operator
                # disposition is a separate workflow, not inferred here.
                _leases.c.state == "active",
                _leases.c.expires_at <= now).with_for_update(of=_leases)).scalars().all()
        budget_expired = ()
        if budget_present:
            budget_expired = connection.execute(select(_leases.c.owner_token).select_from(
                _leases.join(_budget_holds, _leases.c.owner_token == _budget_holds.c.owner_token)
            ).where(_budget_holds.c.scope_key.in_(scope_keys),
                    _budget_holds.c.state == "held",
                    _leases.c.state == "active",
                    _leases.c.expires_at <= now).with_for_update(of=_leases)).scalars().all()
        expired = tuple(dict.fromkeys((*expired, *budget_expired)))
        for token in expired:
            rows = connection.execute(select(_lease_scopes).where(
                _lease_scopes.c.owner_token == token).with_for_update()).mappings().all()
            for row in rows:
                if row["rate_enabled"] and not row["dispatched"]:
                    connection.execute(update(_rates).where(
                        _rates.c.scope_key == row["scope_key"],
                        _rates.c.window_id == row["window_id"], _rates.c.reserved > 0
                    ).values(reserved=_rates.c.reserved - 1))
            # Only a pre-dispatch (active) lease reaches here, so its held budget
            # provably never reached the provider and can be refunded.
            if budget_present:
                SQLAlchemySharedAdmissionAuthority._refund_budget(connection, token, "held")
            connection.execute(update(_leases).where(_leases.c.owner_token == token,
                _leases.c.state.in_(("active", "dispatched"))).values(state="expired"))

    @staticmethod
    def _refund_budget(connection, token, from_state: str) -> None:
        """Move one owner's budget holds from ``from_state`` back to refunded.

        Totals and hold rows change together; a missing or inconsistent row fails
        closed so the transaction rolls back instead of leaking capacity.
        """
        holds = connection.execute(select(_budget_holds).where(
            _budget_holds.c.owner_token == token, _budget_holds.c.state == from_state
        ).with_for_update()).mappings().all()
        for hold in holds:
            changed = connection.execute(update(_budget_totals).where(
                _budget_totals.c.scope_key == hold["scope_key"],
                _budget_totals.c.held_micros >= hold["liability_micros"],
            ).values(held_micros=_budget_totals.c.held_micros - hold["liability_micros"])).rowcount
            if changed != 1:
                raise SharedAdmissionUnavailableError()
        if holds:
            changed = connection.execute(update(_budget_holds).where(
                _budget_holds.c.owner_token == token, _budget_holds.c.state == from_state
            ).values(state="refunded")).rowcount
            if changed != len(holds):
                raise SharedAdmissionUnavailableError()

    @staticmethod
    def _settle_budget(connection, token, cost_micros: int) -> None:
        """Move one dispatched owner's held liability to observed settled spend.

        An observed cost above the reserved liability is still recorded in full
        (never under-recorded) and its hold becomes ``over_liability`` so the
        scopes reject further budgeted admission until explicit disposition.
        """
        holds = connection.execute(select(_budget_holds).where(
            _budget_holds.c.owner_token == token, _budget_holds.c.state == "held"
        ).with_for_update()).mappings().all()
        for hold in holds:
            changed = connection.execute(update(_budget_totals).where(
                _budget_totals.c.scope_key == hold["scope_key"],
                _budget_totals.c.held_micros >= hold["liability_micros"],
            ).values(
                held_micros=_budget_totals.c.held_micros - hold["liability_micros"],
                settled_micros=_budget_totals.c.settled_micros + cost_micros,
            )).rowcount
            if changed != 1:
                raise SharedAdmissionUnavailableError()
        for hold in holds:
            state = (
                "over_liability"
                if cost_micros > hold["liability_micros"]
                else "settled"
            )
            changed = connection.execute(update(_budget_holds).where(
                _budget_holds.c.owner_token == token,
                _budget_holds.c.scope_key == hold["scope_key"],
                _budget_holds.c.state == "held",
            ).values(state=state, settled_micros=cost_micros)).rowcount
            if changed != 1:
                raise SharedAdmissionUnavailableError()


def _is_lock_wait_error(error: BaseException) -> bool:
    original = getattr(error, "orig", error)
    message = str(original).casefold()
    return ("database is locked" in message or "database is busy" in message
            or "lock timeout" in message or "canceling statement due to lock timeout" in message)


class _ConcurrencyFull(Exception):
    def __init__(self, current, limit):
        self.current, self.limit = current, limit


class _FinalizationLockWait(Exception):
    """A finalization attempt lost a lock wait and may be retried."""


@dataclass
class SQLAlchemyAdmissionLease:
    engine: Any
    owner_token: str
    # Kept on the owner handle rather than in the ledger schema. Dispatch must
    # revalidate rollover against the same limits used for the reservation.
    rate_limits: dict[str, int | None] | None = None
    rate_window_seconds: float | None = None

    def mark_dispatched(self) -> None:
        self._finish(dispatch=True)

    def release(self) -> None:
        self._finish(dispatch=False)

    def settle(self, cost_micros: int) -> None:
        """Settle a dispatched attempt with verified integer USD-micro cost.

        The cost is charged in full to every budget scope held by this attempt,
        even when it exceeds the reserved liability. Callers with unresolved cost
        must not call this; the dispatched lease then keeps its liability held.
        """
        if type(cost_micros) is not int or not 0 <= cost_micros <= MAX_BUDGET_MICROS:
            raise ValueError("Invalid settled cost; expected integer USD micros")
        self._finish(dispatch=False, settled_micros=cost_micros)

    def _finish(self, *, dispatch: bool, settled_micros: int | None = None) -> None:
        deadline = time.monotonic() + _FINALIZATION_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                self._finish_once(
                    dispatch=dispatch, settled_micros=settled_micros, deadline=deadline)
                return
            except _FinalizationLockWait:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # No state transition committed. Active reservations can
                    # expire normally; dispatched leases remain fenced until
                    # the owner retries release, preserving fail-closed crash
                    # semantics.
                    raise SharedAdmissionUnavailableError() from None
                time.sleep(min(0.01, max(0.001, remaining)))

    def _finish_once(
        self, *, dispatch: bool, settled_micros: int | None, deadline: float,
    ) -> None:
        rollover_rejected = False
        try:
            transaction = SQLAlchemySharedAdmissionAuthority._acquire_transaction(self.engine, deadline)
            with transaction as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                # Legacy schemas have no budget ledger; then no holds can exist.
                budget_present = _budget_tables_present(connection)
                scope_keys = set(connection.execute(select(_lease_scopes.c.scope_key).where(
                    _lease_scopes.c.owner_token == self.owner_token
                )).scalars().all())
                if budget_present:
                    scope_keys |= set(connection.execute(select(_budget_holds.c.scope_key).where(
                        _budget_holds.c.owner_token == self.owner_token
                    )).scalars().all())
                if not scope_keys:
                    raise SharedAdmissionUnavailableError()
                # Match acquire's scope-lock -> lease -> lease-scope -> rate order.
                # This fence makes rollover validation and the counter transfer one
                # atomic decision across SQLite and PostgreSQL.
                scope_keys = sorted(scope_keys)
                for key in scope_keys:
                    _insert_ignore(connection, _locks, {"scope_key": key}, ["scope_key"])
                connection.execute(select(_locks.c.scope_key).where(
                    _locks.c.scope_key.in_(scope_keys)).order_by(_locks.c.scope_key)
                    .with_for_update()).all()
                lease = connection.execute(select(_leases).where(
                    _leases.c.owner_token == self.owner_token).with_for_update()).mappings().one_or_none()
                allowed_states = {"active", "dispatched"} if not dispatch else {"active"}
                rows = connection.execute(select(_lease_scopes).where(
                    _lease_scopes.c.owner_token == self.owner_token).order_by(
                        _lease_scopes.c.scope_key).with_for_update()).mappings().all()
                # Time is read after the full owner fence, immediately before
                # lease expiry and rate-window decisions.
                now = _database_time(connection)
                if (lease is None or lease["state"] not in allowed_states
                        or (lease["state"] == "active" and lease["expires_at"] <= now)):
                    raise SharedAdmissionUnavailableError()
                prior_state = lease["state"]
                if settled_micros is not None and prior_state != "dispatched":
                    # Only a verified transport attempt may carry a settled cost.
                    raise SharedAdmissionUnavailableError()
                current_windows = {}
                if dispatch:
                    if self.rate_limits is None or self.rate_window_seconds is None:
                        raise SharedAdmissionUnavailableError()
                    current_windows = {
                        row["scope_key"]: math.floor(now / self.rate_window_seconds)
                        for row in rows if row["rate_enabled"]
                    }
                    for row in rows:
                        if not row["rate_enabled"]:
                            continue
                        key = row["scope_key"]
                        limit = self.rate_limits.get(key)
                        if limit is None:
                            continue
                        window_id = current_windows[key]
                        _insert_ignore(connection, _rates, {"scope_key": key, "window_id": window_id,
                                                            "reserved": 0, "dispatched": 0},
                                       ["scope_key", "window_id"])
                        rate = connection.execute(select(_rates).where(
                            _rates.c.scope_key == key, _rates.c.window_id == window_id
                        ).with_for_update()).mappings().one()
                        own_reservation = int(row["window_id"] == window_id and not row["dispatched"])
                        if rate["reserved"] + rate["dispatched"] - own_reservation >= limit:
                            rollover_rejected = True
                            break
                if rollover_rejected:
                    # Commit a clean release before reporting refusal. Raising in
                    # this transaction would roll the refund back.
                    self._refund_reservations(connection, rows)
                    # Rollover refusal happens before mark_dispatched, so the
                    # budget liability never reached the provider and is refunded.
                    if budget_present:
                        SQLAlchemySharedAdmissionAuthority._refund_budget(
                            connection, self.owner_token, "held")
                    connection.execute(update(_leases).where(
                        _leases.c.owner_token == self.owner_token,
                        _leases.c.state == "active").values(state="released"))
                else:
                    for row in rows:
                        if dispatch and row["rate_enabled"] and not row["dispatched"]:
                            key = row["scope_key"]
                            new_window = current_windows[key]
                            old_window = row["window_id"]
                            if old_window == new_window:
                                changed = connection.execute(update(_rates).where(
                                    _rates.c.scope_key == key, _rates.c.window_id == old_window,
                                    _rates.c.reserved > 0,
                                ).values(reserved=_rates.c.reserved - 1,
                                         dispatched=_rates.c.dispatched + 1)).rowcount
                            else:
                                changed = connection.execute(update(_rates).where(
                                    _rates.c.scope_key == key, _rates.c.window_id == old_window,
                                    _rates.c.reserved > 0,
                                ).values(reserved=_rates.c.reserved - 1)).rowcount
                                if changed == 1:
                                    changed = connection.execute(update(_rates).where(
                                        _rates.c.scope_key == key, _rates.c.window_id == new_window,
                                    ).values(dispatched=_rates.c.dispatched + 1)).rowcount
                            if changed != 1:
                                raise SharedAdmissionUnavailableError()
                            connection.execute(update(_lease_scopes).where(
                                _lease_scopes.c.owner_token == self.owner_token,
                                _lease_scopes.c.scope_key == key,
                            ).values(window_id=new_window, dispatched=1))
                        elif not dispatch and row["rate_enabled"] and not row["dispatched"]:
                            changed = connection.execute(update(_rates).where(
                                _rates.c.scope_key == row["scope_key"],
                                _rates.c.window_id == row["window_id"], _rates.c.reserved > 0,
                            ).values(reserved=_rates.c.reserved - 1)).rowcount
                            if changed != 1:
                                raise SharedAdmissionUnavailableError()
                    # Without the ledger table no hold can exist, so there is nothing to move.
                    if not budget_present or dispatch:
                        pass  # Liability stays held until settled, released, or expired.
                    elif settled_micros is not None:
                        SQLAlchemySharedAdmissionAuthority._settle_budget(
                            connection, self.owner_token, settled_micros)
                    elif prior_state == "active":
                        SQLAlchemySharedAdmissionAuthority._refund_budget(
                            connection, self.owner_token, "held")
                    else:
                        # Released after dispatch without verified cost: keep the
                        # conservative liability held, never refund it.
                        connection.execute(update(_budget_holds).where(
                            _budget_holds.c.owner_token == self.owner_token,
                            _budget_holds.c.state == "held",
                        ).values(state="uncertain"))
                    connection.execute(update(_leases).where(
                        _leases.c.owner_token == self.owner_token,
                        _leases.c.state.in_(("active", "dispatched"))
                    ).values(state="dispatched" if dispatch else "released"))
        except Exception as error:
            if _is_lock_wait_error(error):
                raise _FinalizationLockWait() from None
            raise
        if rollover_rejected:
            raise SharedAdmissionUnavailableError()

    @staticmethod
    def _refund_reservations(connection, rows) -> None:
        for row in rows:
            if row["rate_enabled"] and not row["dispatched"]:
                changed = connection.execute(update(_rates).where(
                    _rates.c.scope_key == row["scope_key"],
                    _rates.c.window_id == row["window_id"], _rates.c.reserved > 0,
                ).values(reserved=_rates.c.reserved - 1)).rowcount
                if changed != 1:
                    raise SharedAdmissionUnavailableError()
