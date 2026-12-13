"""Cross-engine admission contract checks using one process-independent fake ledger."""
from __future__ import annotations

import multiprocessing
import threading
import time
import unittest

from services.ai.shared_admission import (
    AdmissionLimitScope, SharedAdmissionRejected, SharedAdmissionUnavailableError,
)
from services.ai.telemetry import (
    AIAdmissionCancelledError, AIConcurrencyLimitError, AIRequestRateLimitError,
    AISharedAdmissionUnavailableError, LLMTelemetryEngine,
)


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


def _hold_shared_slot(authority, entered, release, results):
    engine = LLMTelemetryEngine(shared_admission=authority, budget_ceiling_usd=None)
    try:
        with engine.acquire_slot("openai-compatible", timeout_seconds=3):
            entered.set()
            if not release.wait(3):
                results.put("holder-timeout")
    except Exception as error:
        results.put(type(error).__name__)


def _contend_shared_slot(authority, entered, results):
    engine = LLMTelemetryEngine(shared_admission=authority, budget_ceiling_usd=None)
    if not entered.wait(3):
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
                self.assertTrue(entered.wait(3), "first process did not acquire the shared slot")
                contender.join(4)
                self.assertFalse(contender.is_alive(), "contending process did not finish")
                self.assertEqual(results.get(timeout=1), "shared-limit-enforced")
            finally:
                release.set()
                holder.join(4)
                if holder.is_alive():
                    holder.terminate()
                    holder.join(2)
                if contender.is_alive():
                    contender.terminate()
                    contender.join(2)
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
            with local_budget.acquire_slot("openai-compatible", "scoring"):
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
