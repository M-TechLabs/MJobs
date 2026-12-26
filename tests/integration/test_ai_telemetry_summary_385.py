"""Integration tests for profile-scoped GET /profiles/{profile_id}/ai-telemetry/summary (Refs #385)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update

from packages.persistence import models as m
from services.ai import telemetry as ai_telemetry
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from tests.integration import test_durable_ai_evaluation as durable


class AITelemetrySummaryEndpointTests(unittest.TestCase):
    def setUp(self):
        self.h = durable.DurableAIEvaluationTests(methodName="runTest")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.store.save_ai_task_settings("fixture", {
            "job_scoring": {"provider": "openai-compatible", "model": "gpt-4o"}
        })
        with self.h.store.engine.begin() as connection:
            connection.execute(update(m.matches).where(m.matches.c.profile_id == "fixture").values(score=99))
        response = {"choices": [{"message": {"content": json.dumps({
            "category": "STRONG", "rationale": "Synthetic result.", "job_evidence": []
        })}}], "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}
        provider = OpenAICompatibleProvider(client_factory=lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=response)),
            **kwargs,
        ))

        class Router:
            def __init__(self, configuration):
                self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

            def generate_structured(self, **kwargs):
                return self.router.generate_structured(**kwargs)

        self.router = Router
        self.h.router = Router

    def _complete_run(self, request_id="telemetry-fixture-0001"):
        queued = self.h.client.post("/profiles/fixture/ai-cost-plan/evaluate/queued", json={
            "request_id": request_id})
        self.assertEqual(queued.status_code, 202, queued.text)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}), \
             patch("services.ai.durable_evaluation.AITaskRouter", self.router):
            result = self.h.run_worker(queued.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED")
        return queued.json()["operation_id"]

    def test_unscoped_telemetry_endpoint_is_not_exposed(self):
        response = self.h.client.get("/ai-telemetry/summary")
        self.assertEqual(response.status_code, 404)

    def test_summary_is_strictly_profile_scoped_and_excludes_other_profiles_and_process_attempts(self):
        operation_id = self._complete_run()
        # Attach a synthetic provider-reported USD billed cost on fixture's receipt.
        with self.h.store.engine.begin() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()
            for state in states.values():
                for attempt in state["usage_receipt"]:
                    if attempt["request_sent"]:
                        attempt["actual_billed_cost_usd"] = 0.0123
                        attempt["actual_billed_cost_provenance"] = "PROVIDER_REPORTED_USAGE_COST"
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            ).values(candidate_states=states))

        with patch.dict(os.environ, {
            "MJOBS_AI_CONCURRENCY_GLOBAL": "6",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            # Record an unrelated process-wide attempt that must never leak to any profile.
            engine = ai_telemetry.get_default_telemetry_engine()
            engine.record_attempt(
                task="cover_letters",
                provider="other-secret-provider",
                model="other-secret-model",
                latency_ms=99,
                status="SUCCESS",
                prompt_tokens=9999,
                completion_tokens=9999,
                billed_cost_usd=9.99,
            )

            fixture_resp = self.h.client.get("/profiles/fixture/ai-telemetry/summary")
            other_resp = self.h.client.get("/profiles/other/ai-telemetry/summary")
            missing_resp = self.h.client.get("/profiles/does-not-exist/ai-telemetry/summary")

        self.assertEqual(fixture_resp.status_code, 200)
        self.assertEqual(other_resp.status_code, 200)
        self.assertEqual(missing_resp.status_code, 404)

        fixture = fixture_resp.json()
        self.assertEqual(fixture["status"], "AVAILABLE")
        self.assertEqual(fixture["profile_id"], "fixture")
        self.assertGreaterEqual(fixture["total_calls"], 1)
        self.assertIn("openai-compatible", fixture["by_provider"])
        self.assertIn("job_scoring", fixture["by_task"])
        self.assertEqual(
            fixture["actual_billed_cost_provenance"],
            "PROVIDER_REPORTED_USAGE_COST",
        )
        for forbidden_key in (
            "global_concurrency_limit",
            "active_concurrency",
            "enforcement_scope",
            "shared_admission_enabled",
            "budget_ceiling_usd",
            "budget_remaining_usd",
            "budget_warning_triggered",
            "budget_gates",
        ):
            self.assertNotIn(forbidden_key, fixture)
        for rep in fixture["by_provider"].values():
            self.assertNotIn("concurrency_limit", rep)
            self.assertNotIn("active_concurrency", rep)
        self.assertNotIn("other-secret-provider", json.dumps(fixture))
        self.assertNotIn("other-secret-model", json.dumps(fixture))
        self.assertNotIn("cover_letters", json.dumps(fixture))
        self.assertNotIn("prompt_text", json.dumps(fixture))
        self.assertNotIn("response_text", json.dumps(fixture))

        other = other_resp.json()
        self.assertEqual(other["status"], "AVAILABLE")
        self.assertEqual(other["profile_id"], "other")
        self.assertEqual(other["total_calls"], 0)
        self.assertEqual(other["total_tokens"], 0)
        self.assertEqual(other["total_cost_usd"], 0.0)
        self.assertIsNone(other["actual_billed_cost_usd"])
        self.assertEqual(other["by_provider"], {})
        self.assertEqual(other["by_task"], {})
        self.assertEqual(other["recent_attempts"], [])
        self.assertNotIn("global_concurrency_limit", other)
        self.assertNotIn("enforcement_scope", other)
        self.assertNotIn("openai-compatible", json.dumps(other))
        self.assertNotIn("other-secret-provider", json.dumps(other))
        self.assertNotIn(operation_id, json.dumps(other))

    def test_invalid_process_wide_env_config_does_not_affect_profile_summary(self):
        with patch.dict(os.environ, {
            "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": "secret-invalid-json-sentinel",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            response = self.h.client.get("/profiles/fixture/ai-telemetry/summary")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "AVAILABLE")
        self.assertEqual(payload["profile_id"], "fixture")
        self.assertNotIn("global_concurrency_limit", payload)
        self.assertNotIn("enforcement_scope", payload)
        self.assertNotIn("shared_admission_enabled", payload)
        self.assertNotIn("secret-invalid-json-sentinel", json.dumps(payload))

    def test_unrecorded_completed_run_and_mixed_totals_are_marked_incomplete(self):
        operation_id = self._complete_run("telemetry-unrecorded-0001")
        with self.h.store.engine.begin() as connection:
            states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()
            for state in states.values():
                del state["usage_receipt"]
            connection.execute(update(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            ).values(candidate_states=states))

        unrecorded_resp = self.h.client.get("/profiles/fixture/ai-telemetry/summary")
        self.assertEqual(unrecorded_resp.status_code, 200)
        unrecorded = unrecorded_resp.json()
        self.assertTrue(unrecorded["unrecorded_calls"])
        self.assertEqual(unrecorded["token_provenance"], "INCOMPLETE")
        self.assertEqual(unrecorded["cost_provenance"], "INCOMPLETE")
        self.assertIsNone(unrecorded["total_prompt_tokens"])
        self.assertIsNone(unrecorded["total_completion_tokens"])
        self.assertIsNone(unrecorded["total_tokens"])
        self.assertIsNone(unrecorded["total_cost_usd"])
        self.assertIsNone(unrecorded["actual_billed_cost_usd"])
        self.assertEqual(unrecorded["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertGreaterEqual(unrecorded["unknown_usage_calls"], 1)
        self.assertGreaterEqual(unrecorded["unknown_cost_calls"], 1)

        # Adding a recorded run must still keep combined totals and breakdowns marked incomplete.
        self._complete_run("telemetry-recorded-0002")
        mixed_resp = self.h.client.get("/profiles/fixture/ai-telemetry/summary")
        self.assertEqual(mixed_resp.status_code, 200)
        mixed = mixed_resp.json()
        self.assertTrue(mixed["unrecorded_calls"])
        self.assertEqual(mixed["token_provenance"], "INCOMPLETE")
        self.assertEqual(mixed["cost_provenance"], "INCOMPLETE")
        self.assertIsNone(mixed["total_prompt_tokens"])
        self.assertIsNone(mixed["total_completion_tokens"])
        self.assertIsNone(mixed["total_tokens"])
        self.assertIsNone(mixed["total_cost_usd"])
        self.assertGreaterEqual(mixed["total_calls"], 1)
        self.assertGreaterEqual(mixed["unknown_usage_calls"], 1)
        self.assertGreaterEqual(mixed["unknown_cost_calls"], 1)
        self.assertIn("openai-compatible", mixed["by_provider"])
        self.assertTrue(mixed["by_provider"]["openai-compatible"]["incomplete"])
        self.assertIn("job_scoring", mixed["by_task"])
        self.assertTrue(mixed["by_task"]["job_scoring"]["incomplete"])

    def test_completed_run_without_batch_is_marked_incomplete(self):
        operation_id = self._complete_run("telemetry-missing-batch-0001")
        with self.h.store.engine.begin() as connection:
            connection.execute(delete(m.ai_evaluation_batches).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            ))

        resp = self.h.client.get("/profiles/fixture/ai-telemetry/summary")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["unrecorded_calls"])
        self.assertEqual(payload["token_provenance"], "INCOMPLETE")
        self.assertEqual(payload["cost_provenance"], "INCOMPLETE")
        self.assertIsNone(payload["total_tokens"])
        self.assertIsNone(payload["total_cost_usd"])
        self.assertEqual(payload["unknown_usage_calls"], 1)
        self.assertEqual(payload["unknown_cost_calls"], 1)


if __name__ == "__main__":
    unittest.main()
