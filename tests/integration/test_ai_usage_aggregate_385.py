"""Durable profile-scoped aggregate reads only completed evaluation receipts."""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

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


if __name__ == "__main__":
    unittest.main()
