"""Durable profile-scoped aggregate reads only completed evaluation receipts."""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update

from packages.persistence import models as m
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from tests.integration import test_durable_ai_evaluation as durable


class AIUsageAggregateTests(unittest.TestCase):
    def setUp(self):
        self.h = durable.DurableAIEvaluationTests(methodName="runTest")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.store.save_ai_task_settings("fixture", {
            "job_scoring": {"provider": "openai-compatible", "model": "gpt-4o"}
        })
        with self.h.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(m.matches.c.profile_id == "fixture").values(score=99))
        self.requests = []
        response = {"choices": [{"message": {"content": json.dumps({
            "category": "STRONG", "rationale": "Synthetic result.", "job_evidence": []
        })}}], "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
        provider = OpenAICompatibleProvider(client_factory=lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(lambda req: self.requests.append(req) or httpx.Response(200, json=response)),
            **kwargs,
        ))

        class Router:
            def __init__(self, configuration):
                self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

            def generate_structured(self, **kwargs):
                return self.router.generate_structured(**kwargs)

        self.router = Router
        self.h.router = Router

    def _complete_run(self, request_id="aggregate-fixture-0001"):
        queued = self.h.client.post("/profiles/fixture/ai-cost-plan/evaluate/queued", json={
            "request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}), \
             patch("services.ai.durable_evaluation.AITaskRouter", self.router):
            result = self.h.run_worker(queued.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED")
        return queued.json()["operation_id"]

    def _set_usage(self, operation_id, prompt_tokens, completion_tokens=0):
        with self.h.store.engine.begin() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()
            for state in states.values():
                for attempt in state["usage_receipt"]:
                    if attempt["request_sent"]:
                        attempt["prompt_tokens"] = prompt_tokens
                        attempt["completion_tokens"] = completion_tokens
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            ).values(candidate_states=states))

    def test_aggregate_preserves_known_zero_and_profile_boundary(self):
        self._complete_run()
        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertEqual(result["coverage"], "LATEST_COMPLETED_EVALUATION_RUNS")
        self.assertEqual(result["run_count"], 1)
        self.assertEqual(result["prompt_tokens"], 0)
        self.assertEqual(result["completion_tokens"], 0)
        self.assertEqual(result["token_provenance"], "COMPLETE")
        other = self.h.client.get("/profiles/other/ai-cost-plan/usage").json()
        self.assertEqual(other["run_count"], 0)
        self.assertIsNone(other["prompt_tokens"])
        self.assertEqual(other["token_provenance"], "NOT_SENT")
        self.assertEqual(result["estimated_cost_basis"], "PRICE_TABLE_ESTIMATE")
        self.assertEqual(result["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertIsNone(result["actual_billed_cost_usd"])
        self.assertEqual(other["estimated_cost_basis"], "NO_RECORDED_PROVIDER_ATTEMPT")
        self.assertEqual(other["actual_billed_cost_provenance"], "NO_RECORDED_PROVIDER_ATTEMPT")
        self.assertIsNone(other["actual_billed_cost_usd"])

    def test_completed_run_without_receipt_is_unknown_not_unattempted(self):
        operation_id = self._complete_run()
        with self.h.store.engine.begin() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id)).scalar_one()
            for state in states.values():
                del state["usage_receipt"]
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id).values(candidate_states=states))
        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertEqual(result["run_count"], 1)
        self.assertEqual(result["estimated_cost_basis"], "UNAVAILABLE")
        self.assertEqual(result["actual_billed_cost_provenance"], "UNAVAILABLE")

        self._assert_incomplete(result)
        history = self.h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        self.assertEqual(history[0]["usage"]["attempt_count"], 0)
        self._assert_incomplete(history[0]["usage"])

        self._complete_run("aggregate-fixture-known-0002")
        mixed = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertEqual(mixed["sent_attempt_count"], 1)
        self._assert_incomplete(mixed)

    def test_run_without_batch_is_unknown_in_aggregate_and_history(self):
        operation_id = self._complete_run()
        with self.h.store.engine.begin() as connection:
            connection.execute(delete(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id))
        self._assert_incomplete(self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json())
        history = self.h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        self._assert_incomplete(history[0]["usage"])

    def _assert_incomplete(self, usage):
        self.assertTrue(usage["unrecorded_calls"])
        self.assertEqual(usage["token_provenance"], "INCOMPLETE")
        self.assertEqual(usage["cost_provenance"], "INCOMPLETE")
        self.assertIsNone(usage["prompt_tokens"])
        self.assertIsNone(usage["estimated_cost_usd"])

    def test_unknown_usage_is_not_reported_as_zero(self):
        operation_id = self._complete_run()
        known_run_id = self._complete_run("aggregate-fixture-known-0002")
        self._set_usage(operation_id, None)
        self._set_usage(known_run_id, 15, 2)
        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertIsNone(result["prompt_tokens"])
        self.assertEqual(result["token_provenance"], "INCOMPLETE")
        self.assertEqual(result["run_count"], 2)
        self.assertIsNone(result["completion_tokens"])
        self.assertEqual(result["estimated_cost_usd"], 0)
        self.assertEqual(result["cost_provenance"], "COMPLETE")
        self.assertNotIn("Synthetic result", json.dumps(result))

    def test_limit_selects_newest_runs_and_breaks_timestamp_ties_by_id(self):
        run_ids = [self._complete_run(f"aggregate-order-{index:04d}") for index in (1, 2, 3)]
        with self.h.store.engine.begin() as connection:
            for index, run_id in enumerate(run_ids, 1):
                connection.execute(update(m.ai_evaluation_runs).where(
                    m.ai_evaluation_runs.c.id == run_id,
                    m.ai_evaluation_runs.c.profile_id == "fixture",
                ).values(created_at="2026-01-01T00:00:00+00:00"))
                states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                    m.ai_evaluation_batches.c.id == run_id,
                    m.ai_evaluation_batches.c.profile_id == "fixture",
                )).scalar_one()
                for state in states.values():
                    for attempt in state["usage_receipt"]:
                        if attempt["request_sent"]:
                            attempt["prompt_tokens"] = index * 10
                connection.execute(update(m.ai_evaluation_batches).where(
                    m.ai_evaluation_batches.c.id == run_id,
                    m.ai_evaluation_batches.c.profile_id == "fixture",
                ).values(candidate_states=states))
        included = sorted(run_ids, reverse=True)[:2]
        expected_prompt_tokens = sum((run_ids.index(run_id) + 1) * 10 for run_id in included)
        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage?limit=2").json()
        self.assertEqual(result["run_limit"], 2)
        self.assertEqual(result["run_count"], 2)
        self.assertTrue(result["has_more_runs"])
        self.assertEqual(result["prompt_tokens"], expected_prompt_tokens)
        self.assertEqual(result["token_provenance"], "COMPLETE")

    def test_budget_gates_expose_only_canonical_ceilings_without_cross_profile_signal(self):
        import services.ai.telemetry as ai_telemetry

        with patch.dict(os.environ, {
            "MJOBS_AI_TASK_BUDGETS_USD": '{"job_scoring": 1.0, "private-unknown": 9.0}',
            "MJOBS_AI_PROVIDER_BUDGETS_USD": (
                '{"openai-compatible": 0.5, "azure": 2.5, "azure-openai": 1.5, "hidden-vendor": 4.0}'
            ),
            "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "0.5",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            before_other = self.h.client.get("/profiles/other/ai-cost-plan/usage").json()
            self._complete_run()
            engine = ai_telemetry.get_default_telemetry_engine()
            engine.record_attempt(
                task="job_scoring",
                provider="openai-compatible",
                model="gpt-4o",
                latency_ms=5,
                status="SUCCESS",
                prompt_tokens=200_000,
                completion_tokens=0,
            )
            fixture_usage = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
            other_usage = self.h.client.get("/profiles/other/ai-cost-plan/usage").json()

        self.assertEqual(before_other["budget_gates"], other_usage["budget_gates"])
        self.assertEqual(fixture_usage["budget_gates"], other_usage["budget_gates"])
        for payload in (fixture_usage, other_usage):
            gates = payload["budget_gates"]
            self.assertEqual(gates["status"], "AVAILABLE")
            self.assertEqual(gates["warning_threshold_ratio"], 0.5)
            self.assertEqual(gates["enforcement_scope"], "PROCESS_LOCAL_ONLY")
            self.assertFalse(gates["shared_admission_enabled"])
            self.assertEqual(gates["task_ceilings"], [{
                "task": "job_scoring",
                "ceiling_usd": 1.0,
                "warning_gate_usd": 0.5,
            }])
            self.assertEqual(gates["provider_ceilings"], [
                {
                    "provider": "openai-compatible",
                    "ceiling_usd": 0.5,
                    "warning_gate_usd": 0.25,
                },
                {
                    "provider": "azure-openai",
                    "ceiling_usd": 1.5,
                    "warning_gate_usd": 0.75,
                },
            ])
            dumped = json.dumps(gates)
            self.assertNotIn("private-unknown", dumped)
            self.assertNotIn("hidden-vendor", dumped)
            self.assertNotIn('"azure"', dumped)
            self.assertNotIn("warning_triggered", dumped)
            self.assertNotIn("budget_spend_usd", dumped)
            self.assertNotIn("total_cost_usd", dumped)
        self.assertEqual(fixture_usage["run_count"], 1)
        self.assertEqual(other_usage["run_count"], 0)
        self.assertEqual(other_usage["attempt_count"], 0)
        self.assertEqual(other_usage["sent_attempt_count"], 0)
        self.assertIsNone(other_usage["estimated_cost_usd"])
        self.assertEqual(other_usage["providers"], [])

    def test_alias_only_provider_ceiling_is_omitted_without_implying_enforcement(self):
        import services.ai.telemetry as ai_telemetry

        with patch.dict(os.environ, {
            "MJOBS_AI_PROVIDER_BUDGETS_USD": '{"azure": 2.5}',
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            payload = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()

        gates = payload["budget_gates"]
        self.assertEqual(gates["status"], "AVAILABLE")
        self.assertEqual(gates["provider_ceilings"], [])
        self.assertNotIn("azure", json.dumps(gates))

    def _set_billed_cost(self, operation_id, billed_cost_usd, provenance="PROVIDER_REPORTED_USAGE_COST"):
        with self.h.store.engine.begin() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()
            for state in states.values():
                for attempt in state["usage_receipt"]:
                    if attempt["request_sent"]:
                        attempt["actual_billed_cost_usd"] = billed_cost_usd
                        attempt["actual_billed_cost_provenance"] = provenance
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            ).values(candidate_states=states))

    def test_aggregate_combines_provider_reported_billed_costs_and_isolates_profile(self):
        first = self._complete_run("aggregate-billed-0001")
        second = self._complete_run("aggregate-billed-0002")
        self._set_billed_cost(first, 0.0042)
        self._set_billed_cost(second, 0.0018)

        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertEqual(result["run_count"], 2)
        self.assertEqual(result["actual_billed_cost_usd"], 0.006)
        self.assertEqual(result["actual_billed_cost_provenance"], "PROVIDER_REPORTED_USAGE_COST")
        self.assertNotIn("Synthetic result", json.dumps(result))

        other = self.h.client.get("/profiles/other/ai-cost-plan/usage").json()
        self.assertEqual(other["run_count"], 0)
        self.assertIsNone(other["actual_billed_cost_usd"])
        self.assertEqual(other["actual_billed_cost_provenance"], "NO_RECORDED_PROVIDER_ATTEMPT")

    def test_partial_billed_cost_across_runs_fails_closed_as_unavailable(self):
        billed = self._complete_run("aggregate-billed-partial-0001")
        self._complete_run("aggregate-billed-partial-0002")
        self._set_billed_cost(billed, 0.0042)

        result = self.h.client.get("/profiles/fixture/ai-cost-plan/usage").json()
        self.assertEqual(result["run_count"], 2)
        self.assertIsNone(result["actual_billed_cost_usd"])
        self.assertEqual(result["actual_billed_cost_provenance"], "UNAVAILABLE")

    def test_invalid_telemetry_budget_config_degrades_gates_safely(self):
        import services.ai.telemetry as ai_telemetry

        with patch.dict(os.environ, {
            "MJOBS_AI_TASK_BUDGETS_USD": "not-json-secret-sentinel",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            response = self.h.client.get("/profiles/fixture/ai-cost-plan/usage")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["budget_gates"]["status"], "UNAVAILABLE")
        self.assertEqual(payload["budget_gates"]["enforcement_scope"], "UNAVAILABLE")
        self.assertEqual(payload["budget_gates"]["task_ceilings"], [])
        self.assertEqual(payload["budget_gates"]["provider_ceilings"], [])
        self.assertNotIn("not-json-secret-sentinel", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
