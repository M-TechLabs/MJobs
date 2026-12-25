"""Shared budget settlement across the RQ fork, billing, and warnings (MJ-REF-015)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine, select

import services.ai.telemetry as telemetry
from services.ai.providers import AIProviderError, OpenAICompatibleProvider
from services.ai.shared_admission import (
    AdmissionBudget, AdmissionLimitScope, SharedBudgetRejected,
)
from services.ai.shared_admission_store import (
    SQLAlchemySharedAdmissionAuthority, _budget_holds, _budget_totals,
)
from services.ai.telemetry import (
    AIBudgetExceededError, LLMTelemetryEngine, estimate_attempt_liability_usd,
)
from services.ai.usage_receipt import (
    capture_usage_receipt, combine_billed_costs, project_usage_receipts,
)


WIDE = (AdmissionLimitScope("workspace", 8, None), AdmissionLimitScope("provider", 8, None))
# Mocked provider calls can be delayed by parallel CI workers; keep test behavior stable.
PROVIDER_TEST_TIMEOUT_SECONDS = 30


class SharedBudgetSettlement385Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "budget-385.sqlite3"
        self.url = "sqlite:///" + self.path.as_posix()
        self.engine = create_engine(self.url, connect_args={"timeout": 5})
        self._extra_engines = []
        SQLAlchemySharedAdmissionAuthority.create_test_schema(self.engine)
        self.authority = SQLAlchemySharedAdmissionAuthority(self.engine)

    def tearDown(self):
        for engine in (self.engine, *self._extra_engines):
            try:
                engine.dispose()
            except Exception:
                pass
        self.directory.cleanup()

    def _totals(self, engine=None):
        with (engine or self.engine).connect() as connection:
            rows = connection.execute(select(_budget_totals)).mappings().all()
        return {
            row["scope_key"]: (row["settled_micros"], row["held_micros"])
            for row in rows
        }

    def _holds(self, engine=None):
        with (engine or self.engine).connect() as connection:
            rows = connection.execute(select(_budget_holds)).mappings().all()
        return sorted(
            (row["scope_key"], row["state"], row["settled_micros"], row["liability_micros"])
            for row in rows
        )

    def _provider(self, responses):
        requests = []
        provider = OpenAICompatibleProvider(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: requests.append(request) or responses.pop(0)
                ),
                **kwargs,
            )
        )
        return provider, requests

    def test_shared_ledger_supports_task_scope_and_engine_maps_ceilings(self):
        budget = AdmissionBudget(
            liability_micros=2_000_000,
            task="job_scoring",
            task_ceiling_micros=5_000_000,
        )
        lease = self.authority.acquire(
            workspace_id="workspace", provider="openai-compatible", owner_token="owner-a",
            timeout_seconds=0, lease_seconds=30, limits=WIDE, rate_window_seconds=60,
            cancellation_event=None, budget=budget,
        )
        with self.assertRaises(SharedBudgetRejected) as rejected:
            self.authority.acquire(
                workspace_id="workspace", provider="openai-compatible", owner_token="owner-b",
                timeout_seconds=0, lease_seconds=30, limits=WIDE, rate_window_seconds=60,
                cancellation_event=None,
                budget=AdmissionBudget(
                    liability_micros=4_000_000,
                    task="job_scoring",
                    task_ceiling_micros=5_000_000,
                ),
            )
        self.assertEqual(rejected.exception.scope, "task")
        self.assertEqual(rejected.exception.committed_micros, 2_000_000)
        lease.release()
        totals = self.authority.read_budget_totals(
            workspace_id="workspace", provider="openai-compatible", task="job_scoring")
        self.assertEqual(totals["task"]["committed_micros"], 0)
        with self.assertRaises(ValueError):
            AdmissionBudget(liability_micros=1, task_ceiling_micros=2)
        with self.assertRaises(ValueError):
            AdmissionBudget(liability_micros=1, task="BAD TASK", task_ceiling_micros=2)

        engine_path = Path(self.directory.name) / "engine-budget.sqlite3"
        ledger_engine = create_engine(
            "sqlite:///" + engine_path.as_posix(), connect_args={"timeout": 5})
        self._extra_engines.append(ledger_engine)
        SQLAlchemySharedAdmissionAuthority.create_test_schema(ledger_engine)
        ledger_authority = SQLAlchemySharedAdmissionAuthority(ledger_engine)
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 0.5},
            provider_budget_ceilings_usd={"openai-compatible": 1.0},
            budget_warning_threshold=0.5,
            shared_admission=ledger_authority,
        )
        self.assertEqual(
            engine.get_budget_gates()["enforcement_scope"],
            "SHARED_ADMISSION_LEDGER_BUDGETS",
        )
        with engine.acquire_slot("openai-compatible", "job_scoring", liability_usd=0.1):
            totals = self._totals(ledger_engine)
            self.assertEqual(len(totals), 2)
            self.assertTrue(all(held == 100_000 and settled == 0
                                for settled, held in totals.values()))
            holds = self._holds(ledger_engine)
            self.assertEqual({state for _key, state, _s, _l in holds}, {"held"})
        self.assertTrue(all(held == 0 for _settled, held in self._totals(ledger_engine).values()))
        self.assertEqual({state for _key, state, _s, _l in self._holds(ledger_engine)}, {"refunded"})

        with self.assertRaises(AIBudgetExceededError):
            with engine.acquire_slot("openai-compatible", "job_scoring", liability_usd=0.6):
                self.fail("an over-ceiling liability must be rejected before dispatch")
        with self.assertRaises(AIBudgetExceededError):
            with engine.acquire_slot("openai-compatible", "job_scoring"):
                self.fail("an unknown attempt liability must fail closed")

    def test_ledger_over_liability_settles_full_cost_but_blocks_scope(self):
        lease = self.authority.acquire(
            workspace_id="workspace", provider="openai-compatible", owner_token="owner-over",
            timeout_seconds=0, lease_seconds=30, limits=WIDE, rate_window_seconds=60,
            cancellation_event=None,
            budget=AdmissionBudget(
                liability_micros=2_000_000, task="job_scoring", task_ceiling_micros=5_000_000),
        )
        lease.mark_dispatched()
        lease.settle(3_000_000)
        self.assertEqual(
            next(iter(self._totals().values())), (3_000_000, 0))
        hold = self._holds()[0]
        self.assertEqual((hold[1], hold[2]), ("over_liability", 3_000_000))
        totals = self.authority.read_budget_totals(
            workspace_id="workspace", provider="openai-compatible", task="job_scoring")
        self.assertTrue(totals["task"]["blocked"])
        self.assertEqual(totals["task"]["blocked_state"], "over_liability")
        # 3M settled + 1M new liability would fit the 5M ceiling, but the
        # over-liability hold blocks the scope fail-closed.
        with self.assertRaises(SharedBudgetRejected):
            self.authority.acquire(
                workspace_id="workspace", provider="openai-compatible", owner_token="owner-next",
                timeout_seconds=0, lease_seconds=30, limits=WIDE, rate_window_seconds=60,
                cancellation_event=None,
                budget=AdmissionBudget(
                    liability_micros=1_000_000, task="job_scoring", task_ceiling_micros=5_000_000),
            )

    def test_over_liability_provider_cost_is_recorded_in_full_flagged_and_blocks_budget(self):
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 0.10},
            shared_admission=self.authority,
            budget_warning_listener=events.append,
        )
        liability = estimate_attempt_liability_usd(
            "gpt-4o", "synthetic", provider="openai-compatible", max_output_tokens=4096)
        self.assertIsNotNone(liability)
        self.assertLess(liability, 0.10)
        provider, requests = self._provider([
            httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 1_000_000.0},
            }),
            httpx.Response(200, json={
                "choices": [{"message": {"content": "must not be sent"}}],
            }),
        ])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
            ), "ok")
            summary = engine.get_summary()
            attempt = summary["recent_attempts"][-1]
            self.assertEqual(attempt["actual_billed_cost_usd"], 1_000_000.0)
            self.assertEqual(attempt["budget_settlement_status"], "OVER_LIABILITY")
            self.assertIsNotNone(attempt["reserved_liability_usd"])
            self.assertGreater(attempt["reserved_liability_usd"], 0)
            self.assertLess(attempt["reserved_liability_usd"], 0.10)
            self.assertEqual(summary["actual_billed_cost_usd"], 1_000_000.0)
            totals = self._totals()
            self.assertEqual(len(totals), 1)
            self.assertEqual(next(iter(totals.values())), (1_000_000_000_000, 0))
            holds = self._holds()
            self.assertEqual(len(holds), 1)
            self.assertEqual(holds[0][1], "over_liability")
            self.assertEqual(holds[0][2], 1_000_000_000_000)
            ledger_totals = self.authority.read_budget_totals(
                workspace_id="workspace", provider="openai-compatible", task="job_scoring")
            self.assertTrue(ledger_totals["task"]["blocked"])
            self.assertEqual(ledger_totals["task"]["blocked_state"], "over_liability")
            self.assertTrue(any(
                event.get("event") == "AI_BUDGET_OVER_LIABILITY" for event in events))
            self.assertTrue(any(
                event.get("observed_cost_usd") == 1_000_000.0 for event in events))
            with self.assertRaises(AIProviderError) as blocked:
                provider.generate(
                    task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                )
        self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(requests), 1)

    def test_over_liability_from_provider_token_counts_is_flagged_and_blocks_budget(self):
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 1.0},
            shared_admission=self.authority,
            budget_warning_listener=events.append,
        )
        provider, requests = self._provider([httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
        })])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
            ), "ok")
            attempt = engine.get_summary()["recent_attempts"][-1]
            self.assertIsNone(attempt["actual_billed_cost_usd"])
            self.assertEqual(attempt["actual_billed_cost_provenance"], "UNAVAILABLE")
            self.assertEqual(attempt["estimated_cost"], 2.5)
            self.assertEqual(attempt["budget_settlement_status"], "OVER_LIABILITY")
            self.assertEqual(next(iter(self._totals().values())), (2_500_000, 0))
            self.assertEqual(self._holds()[0][1], "over_liability")
            self.assertTrue(any(
                event.get("event") == "AI_BUDGET_OVER_LIABILITY" for event in events))
            with self.assertRaises(AIProviderError) as blocked:
                provider.generate(
                    task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                )
        self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(requests), 1)

    def test_uncertain_cost_warns_and_blocks_budget_even_with_remaining_capacity(self):
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 1.0},
            shared_admission=self.authority,
            budget_warning_listener=events.append,
        )
        provider, requests = self._provider([
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
            httpx.Response(200, json={"choices": [{"message": {"content": "unused"}}]}),
        ])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
            ), "ok")
            attempt = engine.get_summary()["recent_attempts"][-1]
            self.assertEqual(attempt["budget_settlement_status"], "UNCERTAIN")
            holds = self._holds()
            self.assertEqual(holds[0][1], "uncertain")
            held_micros = next(iter(self._totals().values()))[1]
            self.assertLess(held_micros, 500_000)
            self.assertTrue(any(
                event.get("event") == "AI_BUDGET_UNCERTAIN" for event in events))
            with self.assertRaises(AIProviderError) as blocked:
                provider.generate(
                    task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                )
        self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(requests), 1)

    def test_provider_billed_cost_settles_shared_budget_and_emits_safe_warning(self):
        events = []
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 0.5},
            budget_warning_threshold=0.01,
            shared_admission=self.authority,
            budget_warning_listener=events.append,
        )
        provider, requests = self._provider([httpx.Response(200, json={
            "id": "chatcmpl-123",
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.02},
        })])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ), capture_usage_receipt() as receipt:
            self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o",
                prompt="synthetic private prompt", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
            ), "ok")

        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].content.decode("utf-8"))
        self.assertEqual(payload["max_tokens"], 4096)
        attempt = engine.get_summary()["recent_attempts"][-1]
        self.assertEqual(attempt["actual_billed_cost_usd"], 0.02)
        self.assertEqual(attempt["actual_billed_cost_provenance"], "PROVIDER_REPORTED_USAGE_COST")
        self.assertEqual(attempt["provider_request_id"], "chatcmpl-123")
        self.assertEqual(attempt["cost_provenance"], "PRICE_TABLE_ESTIMATE")
        self.assertEqual(attempt["estimated_cost"], 0.0026)
        self.assertEqual(attempt["budget_settlement_status"], "SETTLED")
        totals = self._totals()
        self.assertEqual(len(totals), 1)
        self.assertEqual(next(iter(totals.values())), (20_000, 0))
        holds = self._holds()
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0][1], "settled")
        self.assertEqual(holds[0][2], 20_000)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["event"], "AI_BUDGET_WARNING")
        self.assertEqual(event["scope"], "task")
        self.assertEqual(event["task"], "job_scoring")
        self.assertEqual(event["spend_usd"], 0.02)
        self.assertNotIn("private prompt", repr(event))
        self.assertNotIn("gpt-4o", repr(event))
        projected = project_usage_receipts({"job": {"usage_receipt": receipt}})
        self.assertEqual(projected["actual_billed_cost_usd"], 0.02)
        self.assertEqual(projected["actual_billed_cost_provenance"], "PROVIDER_REPORTED_USAGE_COST")
        self.assertEqual(projected["estimated_cost_basis"], "PRICE_TABLE_ESTIMATE")
        self.assertEqual(projected["estimated_cost_usd"], 0.0026)
        self.assertEqual(engine.get_summary()["actual_billed_cost_usd"], 0.02)
        self.assertEqual(
            engine.get_summary()["actual_billed_cost_provenance"],
            "PROVIDER_REPORTED_USAGE_COST",
        )

    def test_unknown_cost_keeps_dispatched_liability_uncertain_and_blocks_next_call(self):
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 0.05},
            shared_admission=self.authority,
        )
        liability = estimate_attempt_liability_usd(
            "gpt-4o", "synthetic", provider="openai-compatible", max_output_tokens=4096)
        self.assertIsNotNone(liability)
        self.assertLessEqual(liability, 0.05)
        provider, requests = self._provider([httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
        })])
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ):
            self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
            ), "ok")
            attempt = engine.get_summary()["recent_attempts"][-1]
            self.assertIsNone(attempt["actual_billed_cost_usd"])
            self.assertEqual(attempt["actual_billed_cost_provenance"], "UNAVAILABLE")
            self.assertIsNone(attempt["estimated_cost"])
            self.assertEqual(attempt["cost_provenance"], "UNAVAILABLE")
            totals = self._totals()
            self.assertEqual(len(totals), 1)
            settled, held = next(iter(totals.values()))
            self.assertEqual(settled, 0)
            self.assertGreater(held, 0)
            holds = self._holds()
            self.assertEqual(len(holds), 1)
            self.assertEqual(holds[0][1], "uncertain")
            with self.assertRaises(AIProviderError) as blocked:
                provider.generate(
                    task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                )
        self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(requests), 1)
        self.assertEqual(self._totals(), totals)

    def test_invalid_billed_values_and_mixed_receipts_fail_closed(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        for invalid in (True, -1, float("nan"), float("inf"), "0.5", 1_000_001.0):
            with self.subTest(invalid=invalid):
                attempt = engine.record_attempt(
                    task="job_scoring", provider="openai-compatible", model="gpt-4o",
                    latency_ms=1, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
                    billed_cost_usd=invalid, provider_request_id="bad id with spaces",
                )
                self.assertIsNone(attempt["actual_billed_cost_usd"])
                self.assertEqual(attempt["actual_billed_cost_provenance"], "UNAVAILABLE")
                self.assertIsNone(attempt["provider_request_id"])
                self.assertEqual(attempt["estimated_cost"], 0.0025)
                self.assertEqual(attempt["cost_provenance"], "PRICE_TABLE_ESTIMATE")

        not_sent = engine.record_attempt(
            task="job_scoring", provider="openai-compatible", model="gpt-4o",
            latency_ms=1, status="BUDGET_STOP", request_sent=False, billed_cost_usd=9.0,
        )
        self.assertEqual(not_sent["actual_billed_cost_usd"], 0.0)
        self.assertEqual(not_sent["actual_billed_cost_provenance"], "NOT_SENT")

        with capture_usage_receipt() as receipt:
            engine.record_attempt(
                task="job_scoring", provider="openai-compatible", model="gpt-4o",
                latency_ms=1, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
                billed_cost_usd=0.123456, provider_request_id="chatcmpl-1",
            )
            engine.record_attempt(
                task="job_scoring", provider="openai-compatible", model="gpt-4o",
                latency_ms=1, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
            )
        mixed = project_usage_receipts({"job": {"usage_receipt": receipt}})
        self.assertIsNone(mixed["actual_billed_cost_usd"])
        self.assertEqual(mixed["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertEqual(mixed["estimated_cost_usd"], 0.005)
        summary = engine.get_summary()
        self.assertIsNone(summary["actual_billed_cost_usd"])
        self.assertEqual(summary["actual_billed_cost_provenance"], "UNAVAILABLE")

        complete = [{
            "sent_attempt_count": 1,
            "actual_billed_cost_usd": 0.25,
            "actual_billed_cost_provenance": "PROVIDER_REPORTED_USAGE_COST",
            "unrecorded_calls": False,
        }]
        self.assertEqual(combine_billed_costs(complete), {
            "actual_billed_cost_usd": 0.25,
            "actual_billed_cost_provenance": "PROVIDER_REPORTED_USAGE_COST",
        })
        self.assertEqual(combine_billed_costs(complete + [{
            "sent_attempt_count": 1,
            "actual_billed_cost_usd": None,
            "actual_billed_cost_provenance": "UNAVAILABLE",
            "unrecorded_calls": False,
        }])["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertEqual(combine_billed_costs([])["actual_billed_cost_provenance"],
                         "NO_RECORDED_PROVIDER_ATTEMPT")

    def test_warning_log_contains_only_safe_dimensions(self):
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 0.1},
            budget_warning_threshold=0.5,
        )
        with self.assertLogs("mjobs.ai.budget", level="WARNING") as captured:
            engine.record_attempt(
                task="job_scoring", provider="openai-compatible", model="gpt-4o",
                latency_ms=1, status="SUCCESS", prompt_tokens=100_000, completion_tokens=0,
            )
        output = "\n".join(captured.output)
        self.assertIn("AI_BUDGET_WARNING", output)
        self.assertIn("job_scoring", output)
        self.assertNotIn("gpt-4o", output)
        self.assertNotIn("prompt", output.lower())

    def test_spend_and_warning_survive_simulated_rq_fork(self):
        responses = [
            httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10_000, "completion_tokens": 0},
            }),
            httpx.Response(200, json={"choices": [{"message": {"content": "unused"}}]}),
        ]
        provider, requests = self._provider(responses)
        prior_default = telemetry._DEFAULT_ENGINE
        prior_lock = telemetry._DEFAULT_ENGINE_LOCK
        engines = []
        try:
            with patch.dict(os.environ, {
                "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "true",
                "MJOBS_DATABASE_URL": self.url,
                "MJOBS_AI_TASK_BUDGETS_USD": '{"job_scoring": 0.05}',
                "MJOBS_AI_PROVIDER_BUDGETS_USD": '{"openai-compatible": 0.05}',
                "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "0.4",
            }, clear=True):
                telemetry._DEFAULT_ENGINE = None
                first = telemetry.get_default_telemetry_engine()
                engines.append(first)
                # This test measures budget persistence, not SQLite scheduling
                # latency under parallel CI workers. Keep admission limits intact
                # while allowing the ledger operation a generous test deadline.
                self.assertEqual(provider.generate(
                task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                ), "ok")
                self.assertEqual(len(requests), 1)
                self.assertAlmostEqual(first.get_summary()["total_cost_usd"], 0.025, places=6)
                self.assertTrue(first.budget_warning_triggered_for(
                    task="job_scoring", provider="openai-compatible"))
                settled = self._totals()
                self.assertEqual(len(settled), 2)
                self.assertTrue(all(value == (25_000, 0) for value in settled.values()))

                # RQ work horses discard process-local engine state at fork.
                inherited_pool = first.shared_admission.engine.pool
                telemetry._reset_default_engine_after_fork()
                inherited_pool.dispose()
                self.assertIsNone(telemetry._DEFAULT_ENGINE)
                second = telemetry.get_default_telemetry_engine()
                engines.append(second)
                self.assertIsNot(first, second)
                self.assertEqual(second.get_summary()["total_calls"], 0)
                self.assertEqual(second.get_summary()["total_cost_usd"], 0.0)
                # The warning state and committed spend survive the fork via the ledger.
                self.assertTrue(second.budget_warning_triggered_for(
                    task="job_scoring", provider="openai-compatible"))
                summary = second.get_summary()
                self.assertEqual(
                    summary["by_task"]["job_scoring"]["budget_spend_usd"], 0.025)
                self.assertTrue(
                    summary["by_task"]["job_scoring"]["budget_warning_triggered"])
                self.assertEqual(
                    summary["by_provider"]["openai-compatible"]["budget_spend_usd"], 0.025)
                self.assertTrue(
                    summary["by_provider"]["openai-compatible"]["budget_warning_triggered"])
                with self.assertRaises(AIProviderError) as blocked:
                    provider.generate(
                        task="job_scoring", model="gpt-4o",
                        prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                    )
                self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
                self.assertEqual(len(requests), 1)
                self.assertEqual(self._totals(), settled)
        finally:
            for engine in engines:
                try:
                    engine.shared_admission.engine.dispose()
                except Exception:
                    pass
            telemetry._DEFAULT_ENGINE = prior_default
            telemetry._DEFAULT_ENGINE_LOCK = prior_lock

    def test_unknown_cost_survives_simulated_rq_fork_as_uncertain_liability(self):
        provider, requests = self._provider([httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
        })])
        prior_default = telemetry._DEFAULT_ENGINE
        prior_lock = telemetry._DEFAULT_ENGINE_LOCK
        engines = []
        try:
            with patch.dict(os.environ, {
                "MJOBS_AI_SHARED_ADMISSION_REQUIRED": "true",
                "MJOBS_DATABASE_URL": self.url,
                "MJOBS_AI_TASK_BUDGETS_USD": '{"job_scoring": 0.05}',
            }, clear=True):
                telemetry._DEFAULT_ENGINE = None
                first = telemetry.get_default_telemetry_engine()
                engines.append(first)
                self.assertEqual(provider.generate(
                    task="job_scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                ), "ok")
                self.assertEqual(len(requests), 1)
                settled = self._totals()
                settled_micros, held_micros = next(iter(settled.values()))
                self.assertEqual(settled_micros, 0)
                self.assertGreater(held_micros, 0)
                self.assertEqual(self._holds()[0][1], "uncertain")

                inherited_pool = first.shared_admission.engine.pool
                telemetry._reset_default_engine_after_fork()
                inherited_pool.dispose()
                second = telemetry.get_default_telemetry_engine()
                engines.append(second)
                with self.assertRaises(AIProviderError) as blocked:
                    provider.generate(
                        task="job_scoring", model="gpt-4o",
                        prompt="synthetic", timeout_seconds=PROVIDER_TEST_TIMEOUT_SECONDS,
                    )
                self.assertEqual(blocked.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
                self.assertEqual(len(requests), 1)
                self.assertEqual(self._totals(), settled)
        finally:
            for engine in engines:
                try:
                    engine.shared_admission.engine.dispose()
                except Exception:
                    pass
            telemetry._DEFAULT_ENGINE = prior_default
            telemetry._DEFAULT_ENGINE_LOCK = prior_lock


if __name__ == "__main__":
    unittest.main()
