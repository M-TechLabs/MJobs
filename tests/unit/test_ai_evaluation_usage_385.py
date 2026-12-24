"""Profile-bound AI evaluation usage receipts, kept separate from global telemetry."""
import json
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from services.ai.usage_receipt import capture_usage_receipt, project_usage_receipts
from services.ai.telemetry import LLMTelemetryEngine
from tests.integration import test_durable_ai_evaluation as durable


class UsageProjectionTests(unittest.TestCase):
    def test_unknown_usage_and_explicit_zero_are_distinct(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        with capture_usage_receipt():
            engine.record_attempt(task="job_scoring", provider="openai-compatible", model="gpt-4o",
                                  latency_ms=1, status="SUCCESS", prompt_tokens=0, completion_tokens=0)
        # Receipt capture is context-local and reset after the context exits.
        known_receipt = []
        with capture_usage_receipt() as known_receipt:
            engine.record_attempt(task="job_scoring", provider="openai-compatible", model="gpt-4o",
                                  latency_ms=1, status="SUCCESS", prompt_tokens=0, completion_tokens=0)
        known = project_usage_receipts({"job": {"usage_receipt": known_receipt}})
        self.assertEqual(known["prompt_tokens"], 0)
        self.assertEqual(known["token_provenance"], "COMPLETE")
        unknown_receipt = []
        with capture_usage_receipt() as unknown_receipt:
            engine.record_attempt(task="job_scoring", provider="openai-compatible", model="alias",
                                  latency_ms=1, status="SUCCESS")
        unknown = project_usage_receipts({"job": {"usage_receipt": unknown_receipt}})
        self.assertIsNone(unknown["prompt_tokens"])
        self.assertEqual(unknown["cost_provenance"], "INCOMPLETE")


class CostProvenanceTests(unittest.TestCase):
    """Local estimate, unrecorded billed cost and no attempt stay distinct."""

    def _state(self, *attempts):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        with capture_usage_receipt() as receipt:
            for attempt in attempts:
                engine.record_attempt(task="job_scoring", latency_ms=1, status="SUCCESS", **attempt)
        return {"state": "COMPLETED", "usage_receipt": receipt}

    def _assert_fields(self, states, basis, billed="UNAVAILABLE"):
        result = project_usage_receipts(states)
        self.assertEqual(result["estimated_cost_basis"], basis)
        self.assertEqual(result["actual_billed_cost_provenance"], billed)
        self.assertIsNone(result["actual_billed_cost_usd"])
        return result

    PRICED = {"provider": "openai-compatible", "model": "gpt-4o",
              "prompt_tokens": 1000, "completion_tokens": 0}
    LOCAL = {"provider": "ollama", "model": "synthetic", "prompt_tokens": 1, "completion_tokens": 1}
    UNPRICED = {"provider": "openai-compatible", "model": "alias",
                "prompt_tokens": 1, "completion_tokens": 1}

    def test_estimate_bases_never_claim_a_billed_cost(self):
        priced = self._assert_fields({"a": self._state(self.PRICED)}, "PRICE_TABLE_ESTIMATE")
        self.assertEqual(priced["estimated_cost_usd"], 0.0025)
        local = self._assert_fields({"a": self._state(self.LOCAL)}, "LOCAL_ZERO")
        self.assertEqual(local["estimated_cost_usd"], 0)
        self._assert_fields({"a": self._state(self.PRICED), "b": self._state(self.LOCAL)},
                            "MIXED_PRICE_TABLE_AND_LOCAL_ZERO")
        self._assert_fields({"a": self._state(self.PRICED, self.UNPRICED)}, "UNAVAILABLE")

    def test_no_recorded_attempt_is_distinct_from_unknown_cost(self):
        none = "NO_RECORDED_PROVIDER_ATTEMPT"
        self._assert_fields({}, none, none)
        self._assert_fields({"a": {"state": "PENDING"}, "b": {"state": "NOT_SENT"}}, none, none)
        unsent = self._state({**self.PRICED, "request_sent": False})
        unsent["state"] = "NOT_SENT"
        self._assert_fields({"a": unsent}, none, none)
        for state in ({"state": "CALL_STARTED"}, {"state": "COMPLETED"},
                      {"state": "COMPLETED", "usage_receipt": []}):
            for states in ({"a": state}, {"a": self._state(self.PRICED), "b": state}):
                self._assert_unrecorded(self._assert_fields(states, "UNAVAILABLE"))
        self._assert_unrecorded(self._assert_fields(None, "UNAVAILABLE"))

    def _assert_unrecorded(self, result):
        self.assertTrue(result["unrecorded_calls"])
        for field in ("token_provenance", "cost_provenance"):
            self.assertEqual(result[field], "INCOMPLETE")
        for field in ("prompt_tokens", "completion_tokens", "estimated_cost_usd"):
            self.assertIsNone(result[field])


class ProfileBoundEvaluationUsageTests(unittest.TestCase):
    """Reuse the existing private SQLite/API harness but add no inherited tests."""

    def setUp(self):
        self.harness = durable.DurableAIEvaluationTests(methodName="runTest")
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        h = self.harness
        h.store.save_ai_task_settings("fixture", {
            "job_scoring": {"provider": "openai-compatible", "model": "gpt-4o"}
        })
        self.requests = []
        self.response_status = 200
        self.response_body = {
            "choices": [{"message": {"content": json.dumps({
                "category": "STRONG", "rationale": "Synthetic result.", "job_evidence": []
            })}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }
        self.provider = OpenAICompatibleProvider(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(lambda req: self.requests.append(req) or httpx.Response(self.response_status, json=self.response_body)),
                **kwargs,
            )
        )

        class Router:
            def __init__(self, configuration):
                self.router = AITaskRouter(configuration, provider_factory=lambda _name: self_provider)

            def generate_structured(self, **kwargs):
                return self.router.generate_structured(**kwargs)

        self_provider = self.provider
        self.router_factory = Router

    def test_profile_operation_receipt_survives_history_replay_and_restart(self):
        h = self.harness
        queued = h.queue()
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        h.router = self.router_factory
        with patch.dict("os.environ", {"MJOBS_DATABASE_URL": h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}), \
             patch("services.ai.durable_evaluation.AITaskRouter", self.router_factory):
            first = h.run_worker(operation_id)
            self.assertEqual(first["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 1)
        history = h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        usage = history[0]["usage"]
        self.assertEqual(usage["attempt_count"], 1)
        self.assertEqual(usage["coverage"], "COMPLETED_EVALUATION_ATTEMPTS_ONLY")
        self.assertFalse(usage["uncertain_calls_included"])
        self.assertEqual(usage["prompt_tokens"], 0)
        self.assertEqual(usage["completion_tokens"], 0)
        self.assertEqual(usage["cost_provenance"], "COMPLETE")
        self.assertEqual(h.client.get("/profiles/other/ai-cost-plan/evaluations").json()["runs"], [])
        self.assertNotIn("synthetic private sentinel", json.dumps(history))

        replay = h.queue()
        self.assertEqual(replay.json()["operation_id"], operation_id)
        with patch.dict("os.environ", {"MJOBS_DATABASE_URL": h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}), \
             patch("services.ai.durable_evaluation.AITaskRouter", self.router_factory):
            h.run_worker(operation_id)
        self.assertEqual(len(self.requests), 1)

        h.client.close()
        h.store.engine.dispose()
        from packages.persistence.store import Store
        h.store = Store(h.url)
        h.client = h.new_client()
        after_restart = h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        self.assertEqual(after_restart[0]["usage"], usage)

    def test_missing_provider_usage_is_persisted_as_incomplete(self):
        h = self.harness
        self.response_body.pop("usage")
        queued = h.queue()
        operation_id = queued.json()["operation_id"]
        h.router = self.router_factory
        with patch.dict("os.environ", {"MJOBS_DATABASE_URL": h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            result = h.run_worker(operation_id)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 1)
        usage = h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"][0]["usage"]
        self.assertIsNone(usage["prompt_tokens"])
        self.assertEqual(usage["token_provenance"], "INCOMPLETE")
        self.assertIsNone(usage["estimated_cost_usd"])
        self.assertEqual(usage["cost_provenance"], "INCOMPLETE")

    def test_failed_sent_attempt_remains_uncertain_and_is_not_replayed_or_added_to_history(self):
        h = self.harness
        self.response_status = 503
        queued = h.queue()
        operation_id = queued.json()["operation_id"]
        h.router = self.router_factory
        with patch.dict("os.environ", {"MJOBS_DATABASE_URL": h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            failed = h.run_worker(operation_id)
            self.assertEqual(failed["status"], "BLOCKED")
        self.assertEqual(len(self.requests), 1)
        with h.store.engine.connect() as connection:
            checkpoint = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()
        candidate_state = next(iter(checkpoint.values()))
        self.assertEqual(candidate_state["state"], "CALL_STARTED")
        self.assertNotIn("usage_receipt", candidate_state)
        status = h.client.get(f"/profiles/fixture/ai-cost-plan/operations/{operation_id}")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["state"], "BLOCKED")
        self.assertNotIn("result", status.json())
        self.assertEqual(h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"], [])
        self.assertEqual(h.client.get("/profiles/other/ai-cost-plan/evaluations").json()["runs"], [])
        replay = h.queue()
        self.assertEqual(replay.json()["operation_id"], operation_id)
        with patch.dict("os.environ", {"MJOBS_DATABASE_URL": h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}):
            h.run_worker(operation_id)
        self.assertEqual(len(self.requests), 1)
