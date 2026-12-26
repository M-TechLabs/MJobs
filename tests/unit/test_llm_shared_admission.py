"""Cross-engine admission contract checks using one process-independent fake ledger."""
from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from services.ai.shared_admission import (
    AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError,
)
from services.ai.telemetry import (
    AIAdmissionCancelledError, AIConcurrencyLimitError, AIRequestRateLimitError,
    AISharedAdmissionUnavailableError, LLMTelemetryEngine,
)
import services.ai.telemetry as telemetry
from services.ai.shared_admission_store import SQLAlchemySharedAdmissionAuthority, _rates
from packages.persistence.store import Store
from sqlalchemy import select


class FakeSharedAuthority:
    """One atomic ledger shared by otherwise independent telemetry engines."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clock = time.monotonic
        self.active = {}
        self.reserved = {}
        self.dispatched = {}
        self.windows = {}
        self.owners = {}

    @staticmethod
    def _keys(workspace_id, provider, limits):
        return tuple((workspace_id, limit.name,
                      provider if limit.name == "provider" else "") for limit in limits)

    def _expire(self):
        now = self.clock()
        expired = [token for token, expires, _keys in self.owners.values() if expires <= now]
        for token in expired:
            self._remove_owner(token)

    def _remove_owner(self, token):
        owner = self.owners.pop(token, None)
        if owner is None:
            return
        _expires, keys = owner[1], owner[2]
        for key in keys:
            self.active.get(key, {}).pop(token, None)
            self.reserved.get(key, set()).discard(token)

    def acquire(self, *, workspace_id, provider, owner_token, timeout_seconds,
                lease_seconds, limits, rate_window_seconds,
                cancellation_event):
        with self.lock:
            self._expire()
            keys = self._keys(workspace_id, provider, limits)
            for key, limit in zip(keys, limits):
                current = len(self.active.get(key, {}))
                if current >= limit.concurrency_limit:
                    raise SharedAdmissionRejected("concurrency", limit.concurrency_limit, current)
                start, count = self.windows.get(key, (self.clock(), 0))
                if self.clock() - start >= rate_window_seconds:
                    start, count = self.clock(), 0
                reserved = self.reserved.setdefault(key, set())
                if (limit.request_rate_limit is not None
                        and count + len(reserved) >= limit.request_rate_limit):
                    self.windows[key] = (start, count)
                    raise SharedAdmissionRejected("rate", limit.request_rate_limit, count)
                self.windows[key] = (start, count)
            self.owners[owner_token] = (owner_token, self.clock() + lease_seconds, keys)
            for key, limit in zip(keys, limits):
                self.reserved.setdefault(key, set()).add(owner_token)
                self.active.setdefault(key, {})[owner_token] = {
                    "expires": self.clock() + lease_seconds,
                    "rate_limit": limit.request_rate_limit,
                }
        return _FakeLease(self, keys, owner_token)


class _FakeLease:
    def __init__(self, authority, scopes, token):
        self.authority, self.scopes, self.token = authority, scopes, token

    def mark_dispatched(self):
        with self.authority.lock:
            if any(self.token not in self.authority.active.get(scope, {})
                   for scope in self.scopes):
                raise RuntimeError("stale owner")
            for scope in self.scopes:
                if self.token in self.authority.reserved.get(scope, set()):
                    self.authority.reserved[scope].discard(self.token)
                    start, count = self.authority.windows[scope]
                    self.authority.windows[scope] = (start, count + 1)
                    self.authority.dispatched[scope] = (
                        self.authority.dispatched.get(scope, 0) + 1
                    )

    def release(self):
        with self.authority.lock:
            self.authority._remove_owner(self.token)


class MultiprocessFakeAuthority:
    """Pickle-safe fake ledger backed by manager proxies for spawn processes."""

    def __init__(self, active, lock):
        self.active, self.lock = active, lock

    def acquire(self, *, workspace_id, provider, owner_token, timeout_seconds,
                lease_seconds, limits, rate_window_seconds,
                cancellation_event):
        keys = tuple(f"{workspace_id}|{limit.name}|{provider if limit.name == 'provider' else ''}"
                     for limit in limits)
        with self.lock:
            for key, limit in zip(keys, limits):
                current = self.active.get(key)
                if current and current[1] > time.monotonic():
                    raise SharedAdmissionRejected("concurrency", limit.concurrency_limit, 1)
            for key in keys:
                self.active[key] = (owner_token, time.monotonic() + lease_seconds)
        return _MultiprocessFakeLease(self.active, self.lock, keys, owner_token)


class _MultiprocessFakeLease:
    def __init__(self, active, lock, keys, token):
        self.active, self.lock, self.keys, self.token = active, lock, keys, token

    def mark_dispatched(self):
        with self.lock:
            if any((current := self.active.get(key)) is None or current[0] != self.token
                   for key in self.keys):
                raise RuntimeError("stale owner")

    def release(self):
        with self.lock:
            for key in self.keys:
                current = self.active.get(key)
                if current is not None and current[0] == self.token:
                    self.active.pop(key, None)


# Spawned children must import the application stack before the holder can acquire
# its slot. These are failure bounds for process startup and IPC on loaded runners,
# not assertions about scheduling latency.
_PROCESS_STARTUP_TIMEOUT_SECONDS = 30.0
_PROCESS_CLEANUP_TIMEOUT_SECONDS = 10.0


def _hold_shared_slot(authority, entered, release, results):
    engine = LLMTelemetryEngine(shared_admission=authority, budget_ceiling_usd=None)
    try:
        with engine.acquire_slot("openai-compatible", timeout_seconds=3):
            entered.set()
            if not release.wait(_PROCESS_STARTUP_TIMEOUT_SECONDS):
                results.put("holder-timeout")
    except Exception as error:
        results.put(type(error).__name__)


def _contend_shared_slot(authority, entered, results):
    engine = LLMTelemetryEngine(shared_admission=authority, budget_ceiling_usd=None)
    if not entered.wait(_PROCESS_STARTUP_TIMEOUT_SECONDS):
        results.put("holder-not-entered")
        return
    try:
        with engine.acquire_slot("openai-compatible", timeout_seconds=0.2):
            results.put("unexpected-admission")
    except AIConcurrencyLimitError:
        results.put("shared-limit-enforced")
    except Exception as error:
        results.put(type(error).__name__)


class SharedAdmissionTests(unittest.TestCase):
    def setUp(self):
        self._default_engine = telemetry._DEFAULT_ENGINE
        self._engines = []
        telemetry._DEFAULT_ENGINE = None
        self.addCleanup(self._restore_default)

    def _tempdir(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        return directory

    def _restore_default(self):
        telemetry._DEFAULT_ENGINE = self._default_engine

    def _track_engine(self, engine):
        self._engines.append(engine)
        if engine.shared_admission is not None:
            self.addCleanup(engine.shared_admission.engine.dispose)
        return engine

    def test_default_configuration_stays_process_local_without_database_open(self):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": "not a database URL"}, clear=True):
            engine = telemetry.get_default_telemetry_engine()
            self.assertIsNone(engine.shared_admission)
            self.assertFalse(engine.shared_admission_required)
            with engine.acquire_slot("openai-compatible"):
                pass

    def test_shared_admission_validates_only_durable_database_bindings(self):
        telemetry._validate_shared_admission_database_url("sqlite+pysqlite:///admission.db")
        telemetry._validate_shared_admission_database_url("postgresql+psycopg://user:secret@db.example/mjobs")
        for url in ("sqlite:///:memory:", "mysql://db.example/mjobs", "postgresql://db.example/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                telemetry._validate_shared_admission_database_url(url)

    def test_explicit_default_engines_share_file_database_concurrency_and_rate(self):
        directory = self._tempdir()
        # Pin the durable ledger clock mid-window so a real 30-second wall-clock
        # rollover between acquire and mark_dispatched cannot reset the token.
        with patch.dict(os.environ, {
            "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "true",
            "MJOBS_DATABASE_URL": "sqlite:///unused.db",
            "MJOBS_AI_RATE_LIMIT_GLOBAL": "2",
            "MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE": "1",
            "MJOBS_AI_RATE_WINDOW_SECONDS": "30",
        }, clear=True), patch(
            "services.ai.shared_admission_store._database_time",
            return_value=1_800_000_015.0,
        ):
            # The schema exists before default engine construction. Each engine
            # owns a distinct pool while the ledger is common to both.
            url = "sqlite:///" + str(Path(directory) / "admission.sqlite3")
            equivalent_url = "sqlite+pysqlite:///" + str(Path(directory) / "admission.sqlite3")
            os.environ["MJOBS_DATABASE_URL"] = url
            schema_store = Store(url)
            SQLAlchemySharedAdmissionAuthority.create_test_schema(schema_store.engine)
            self.addCleanup(schema_store.engine.dispose)
            first = self._track_engine(telemetry.get_default_telemetry_engine())
            telemetry._DEFAULT_ENGINE = None
            os.environ["MJOBS_DATABASE_URL"] = equivalent_url
            second = self._track_engine(telemetry.get_default_telemetry_engine())
            first.global_concurrency_limit = second.global_concurrency_limit = 1
            self.assertIsNot(first.shared_admission.engine, second.shared_admission.engine)
            self.assertEqual(first.workspace_id, second.workspace_id)
            with first.acquire_slot("openai-compatible"):
                with self.assertRaises(AIConcurrencyLimitError):
                    with second.acquire_slot("openai-compatible", timeout_seconds=0.1):
                        self.fail("the independently initialized authority exceeded the shared slot")
            with first.acquire_slot("openai-compatible"):
                first.mark_request_sent()
            with self.assertRaises(AIRequestRateLimitError):
                with second.acquire_slot("openai-compatible", timeout_seconds=0.1):
                    second.mark_request_sent()
                    self.fail("the shared provider rate token must block dispatch")
            with second.shared_admission.engine.connect() as connection:
                counts = connection.execute(select(_rates.c.dispatched)).scalars().all()
            self.assertIn(1, counts)

            # The same fixed workspace namespace is safe in a different
            # database because the durable ledger tables are physically separate.
            other_url = "sqlite:///" + str(Path(directory) / "other-admission.sqlite3")
            other_store = Store(other_url)
            SQLAlchemySharedAdmissionAuthority.create_test_schema(other_store.engine)
            self.addCleanup(other_store.engine.dispose)
            telemetry._DEFAULT_ENGINE = None
            os.environ["MJOBS_DATABASE_URL"] = other_url
            other = self._track_engine(telemetry.get_default_telemetry_engine())
            other.global_concurrency_limit = 1
            with other.acquire_slot("openai-compatible"):
                other.mark_request_sent()
            with other.shared_admission.engine.connect() as connection:
                other_counts = connection.execute(select(_rates.c.dispatched)).scalars().all()
            self.assertEqual(other_counts, [1, 1])

    def test_explicit_required_mode_fails_closed_for_missing_schema_and_unavailable_db(self):
        for target in ("schema", "database"):
            with self.subTest(target=target):
                directory = self._tempdir()
                if target == "schema":
                    url = "sqlite:///" + str(Path(directory) / "empty.sqlite3")
                else:
                    url = "sqlite:///" + str(Path(directory) / "missing" / "db.sqlite3")
                with patch.dict(os.environ, {
                    "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "1",
                    "MJOBS_DATABASE_URL": url,
                }, clear=True):
                    telemetry._DEFAULT_ENGINE = None
                    engine = self._track_engine(telemetry.get_default_telemetry_engine())
                    dispatched = []
                    with self.assertRaises(AISharedAdmissionUnavailableError):
                        with engine.acquire_slot("openai-compatible"):
                            engine.mark_request_sent()
                            dispatched.append(True)
                    self.assertEqual(dispatched, [])
                    if target == "schema":
                        with engine.shared_admission.engine.connect() as connection:
                            tables = connection.exec_driver_sql(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            ).scalars().all()
                        self.assertEqual(tables, [])

    def test_explicit_required_mode_rejects_unsupported_database_before_dispatch(self):
        with patch.dict(os.environ, {
            "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "1",
            "MJOBS_DATABASE_URL": "mysql://db.example/mjobs",
        }, clear=True):
            with self.assertRaises(ValueError):
                telemetry.get_default_telemetry_engine()

    def test_fork_reset_drops_cached_default_and_detaches_shared_pool(self):
        class PoolEngine:
            calls = []

            def dispose(self, *, close):
                self.calls.append(close)

        pool = PoolEngine()

        class Authority:
            engine = pool

        previous_lock = telemetry._DEFAULT_ENGINE_LOCK
        telemetry._DEFAULT_ENGINE = LLMTelemetryEngine(
            shared_admission=Authority(), budget_ceiling_usd=None,
        )
        telemetry._reset_default_engine_after_fork()
        self.assertIsNone(telemetry._DEFAULT_ENGINE)
        self.assertIsNot(telemetry._DEFAULT_ENGINE_LOCK, previous_lock)
        self.assertEqual(pool.calls, [False])

    def test_explicit_required_mode_enforces_task_budget_through_shared_ledger(self):
        directory = self._tempdir()
        url = "sqlite:///" + str(Path(directory) / "admission.sqlite3")
        store = Store(url)
        SQLAlchemySharedAdmissionAuthority.create_test_schema(store.engine)
        from services.ai.shared_admission_store import _budget_holds, _budget_totals
        self.addCleanup(store.engine.dispose)
        with patch.dict(os.environ, {
            "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "1",
            "MJOBS_DATABASE_URL": url,
            "MJOBS_AI_TASK_BUDGETS_USD": '{"scoring": 1}',
        }, clear=True):
            engine = self._track_engine(telemetry.get_default_telemetry_engine())
            with engine.acquire_slot("openai-compatible", "scoring", liability_usd=0.4):
                with engine.shared_admission.engine.connect() as connection:
                    held = connection.execute(select(_budget_totals.c.held_micros)).scalar_one()
                    states = connection.execute(select(_budget_holds.c.state)).scalars().all()
                self.assertEqual(held, 400_000)
                self.assertEqual(states, ["held"])
            with engine.shared_admission.engine.connect() as connection:
                held = connection.execute(select(_budget_totals.c.held_micros)).scalar_one()
                states = connection.execute(select(_budget_holds.c.state)).scalars().all()
            self.assertEqual(held, 0)
            self.assertEqual(states, ["refunded"])

    def test_independent_processes_contend_on_one_shared_fake_ledger(self):
        context = multiprocessing.get_context("spawn")
        with context.Manager() as manager:
            authority = MultiprocessFakeAuthority(manager.dict(), manager.RLock())
            entered, release = context.Event(), context.Event()
            results = context.Queue()
            holder = context.Process(target=_hold_shared_slot,
                                     args=(authority, entered, release, results))
            contender = context.Process(target=_contend_shared_slot,
                                        args=(authority, entered, results))
            holder.start()
            contender.start()
            try:
                self.assertTrue(entered.wait(_PROCESS_STARTUP_TIMEOUT_SECONDS),
                                "first process did not acquire the shared slot")
                contender.join(_PROCESS_STARTUP_TIMEOUT_SECONDS)
                self.assertFalse(contender.is_alive(), "contending process did not finish")
                self.assertEqual(results.get(timeout=_PROCESS_CLEANUP_TIMEOUT_SECONDS),
                                 "shared-limit-enforced")
            finally:
                release.set()
                holder.join(_PROCESS_CLEANUP_TIMEOUT_SECONDS)
                if holder.is_alive():
                    holder.terminate()
                    holder.join(_PROCESS_CLEANUP_TIMEOUT_SECONDS)
                if contender.is_alive():
                    contender.terminate()
                    contender.join(_PROCESS_CLEANUP_TIMEOUT_SECONDS)
            self.assertEqual(holder.exitcode, 0)
            self.assertEqual(contender.exitcode, 0)

    def test_workspace_global_concurrency_blocks_different_providers(self):
        authority = FakeSharedAuthority()
        first = LLMTelemetryEngine(global_concurrency_limit=1,
                                   shared_admission=authority, budget_ceiling_usd=None)
        second = LLMTelemetryEngine(global_concurrency_limit=1,
                                    shared_admission=authority, budget_ceiling_usd=None)
        with first.acquire_slot("openai-compatible"):
            with self.assertRaises(AIConcurrencyLimitError):
                with second.acquire_slot("ollama"):
                    self.fail("workspace-global concurrency must span providers")
        with second.acquire_slot("ollama"):
            pass

    def test_two_engines_share_provider_concurrency_scope(self):
        authority = FakeSharedAuthority()
        first = LLMTelemetryEngine(global_concurrency_limit=2,
                                   shared_admission=authority, budget_ceiling_usd=None)
        second = LLMTelemetryEngine(global_concurrency_limit=2,
                                    provider_concurrency_limits={"openai-compatible": 1},
                                    shared_admission=authority, budget_ceiling_usd=None)
        with first.acquire_slot("openai-compatible"):
            with self.assertRaises(AIConcurrencyLimitError):
                with second.acquire_slot("openai-compatible", timeout_seconds=0.1):
                    self.fail("the second engine exceeded the shared provider cap")
            # Provider scope does not block a different provider below the global cap.
            with second.acquire_slot("ollama"):
                pass
        with second.acquire_slot("openai-compatible"):
            pass
        self.assertFalse(authority.active[("workspace", "workspace", "")])
        self.assertFalse(authority.active[("workspace", "provider", "openai-compatible")])

    def test_workspace_and_provider_rate_tokens_reserve_and_commit_once(self):
        authority = FakeSharedAuthority()
        engine_a = LLMTelemetryEngine(
            global_concurrency_limit=2,
            global_request_rate_limit=2,
            provider_request_rate_limits={"openai-compatible": 1},
            rate_window_seconds=30, shared_admission=authority, budget_ceiling_usd=None,
        )
        engine_b = LLMTelemetryEngine(
            global_concurrency_limit=2,
            global_request_rate_limit=2,
            provider_request_rate_limits={"openai-compatible": 1},
            rate_window_seconds=30, shared_admission=authority, budget_ceiling_usd=None,
        )
        with engine_a.acquire_slot("openai-compatible", "scoring"):
            engine_a.mark_request_sent()
        with self.assertRaises(AIRequestRateLimitError):
            with engine_b.acquire_slot("openai-compatible", "tailoring"):
                self.fail("one shared provider request should exhaust the rate window")
        with engine_b.acquire_slot("ollama"):
            engine_b.mark_request_sent()
        global_scope = ("workspace", "workspace", "")
        openai_scope = ("workspace", "provider", "openai-compatible")
        ollama_scope = ("workspace", "provider", "ollama")
        self.assertEqual(authority.dispatched[global_scope], 2)
        self.assertEqual(authority.dispatched[openai_scope], 1)
        self.assertEqual(authority.dispatched[ollama_scope], 1)

    def test_reserved_workspace_rate_token_blocks_other_provider_then_cancel_releases(self):
        authority = FakeSharedAuthority()
        first = LLMTelemetryEngine(global_request_rate_limit=1, rate_window_seconds=30,
                                   shared_admission=authority, budget_ceiling_usd=None)
        second = LLMTelemetryEngine(global_request_rate_limit=1, rate_window_seconds=30,
                                    shared_admission=authority, budget_ceiling_usd=None)

        with first.acquire_slot("openai-compatible"):
            with self.assertRaises(AIRequestRateLimitError):
                with second.acquire_slot("ollama"):
                    self.fail("reserved global rate token must block another provider")
        with second.acquire_slot("ollama"):
            second.mark_request_sent()
        self.assertEqual(authority.dispatched[("workspace", "workspace", "")], 1)

    def test_cancellation_after_reservation_releases_owner_lease(self):
        authority = FakeSharedAuthority()
        engine = LLMTelemetryEngine(global_concurrency_limit=1,
                                    shared_admission=authority, budget_ceiling_usd=None)

        class CancelAfterReservation:
            calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls >= 3

        with self.assertRaises(AIAdmissionCancelledError):
            with engine.acquire_slot("openai-compatible", cancellation_event=CancelAfterReservation()):
                self.fail("cancellation after shared reservation must stop before dispatch")
        self.assertFalse(authority.active[("workspace", "workspace", "")])
        self.assertFalse(authority.active[("workspace", "provider", "openai-compatible")])
        self.assertFalse(authority.reserved[("workspace", "workspace", "")])
        self.assertFalse(authority.reserved[("workspace", "provider", "openai-compatible")])
        with engine.acquire_slot("openai-compatible"):
            pass

    def test_required_authority_never_falls_back_to_local_admission(self):
        engine = LLMTelemetryEngine(shared_admission_required=True, budget_ceiling_usd=None)
        with self.assertRaises(AISharedAdmissionUnavailableError):
            with engine.acquire_slot("openai-compatible"):
                self.fail("missing required authority must fail closed")
        self.assertEqual(engine.get_summary()["active_concurrency"], 0)

    def test_unavailable_authority_and_process_local_spend_caps_fail_closed(self):
        class UnavailableAuthority:
            def acquire(self, **_kwargs):
                raise SharedAdmissionUnavailableError()

        no_budget = LLMTelemetryEngine(shared_admission=UnavailableAuthority(),
                                       budget_ceiling_usd=None)
        with self.assertRaises(AISharedAdmissionUnavailableError):
            with no_budget.acquire_slot("openai-compatible"):
                self.fail("an unavailable authority must not degrade to local admission")

        local_budget = LLMTelemetryEngine(
            shared_admission=FakeSharedAuthority(), task_budget_ceilings_usd={"scoring": 1.0},
        )
        with self.assertRaises(AISharedAdmissionUnavailableError):
            with local_budget.acquire_slot("openai-compatible", "scoring", liability_usd=0.1):
                self.fail("a process-local spend ceiling cannot authorize shared admission")

    def test_crashed_owner_capacity_recovers_only_after_lease_expiry(self):
        authority = FakeSharedAuthority()
        now = [100.0]
        authority.clock = lambda: now[0]
        engine = LLMTelemetryEngine(global_concurrency_limit=1,
                                    shared_admission=authority, budget_ceiling_usd=None)
        limits = (AdmissionLimitScope("workspace", 1, None),
                  AdmissionLimitScope("provider", 1, None))
        lease = authority.acquire(workspace_id="workspace", provider="openai-compatible",
                                  owner_token="dead-worker", timeout_seconds=1,
                                  lease_seconds=2, limits=limits,
                                  rate_window_seconds=60, cancellation_event=None)
        # Simulate a process crash: no release runs.
        now[0] += 1.9
        with self.assertRaises(SharedAdmissionRejected):
            authority.acquire(workspace_id="workspace", provider="openai-compatible",
                              owner_token="early", timeout_seconds=1,
                              lease_seconds=2, limits=limits, rate_window_seconds=60,
                              cancellation_event=None)
        now[0] += 0.2
        recovered = authority.acquire(workspace_id="workspace", provider="openai-compatible",
                                      owner_token="recovered", timeout_seconds=1,
                                      lease_seconds=2, limits=limits,
                                      rate_window_seconds=60, cancellation_event=None)
        recovered.release()
        lease.release()  # Stale cleanup cannot release the recovered owner.
        self.assertFalse(authority.active[("workspace", "workspace", "")])
        self.assertFalse(authority.active[("workspace", "provider", "openai-compatible")])


if __name__ == "__main__":
    unittest.main()
