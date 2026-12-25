"""Failed or non-completed AI evaluation attempts are durably persisted (#385)."""
import json
import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.durable_evaluation import ATTEMPT_AUDIT_ACTION
from services.ai.providers import OpenAICompatibleProvider
from services.ai.tasks import AITaskRouter
from services.ai.telemetry import AIConcurrencyLimitError, LLMTelemetryEngine
from services.ai.usage_receipt import sanitize_usage_receipt
from tests.integration import test_durable_ai_evaluation as durable


class NonCompletedAttemptPersistenceTests(unittest.TestCase):
    """Reuse the private SQLite harness; add only the failed-attempt slice tests."""

    def setUp(self):
        self.h = durable.DurableAIEvaluationTests(methodName="runTest")
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.h.store.save_ai_task_settings("fixture", {
            "job_scoring": {"provider": "openai-compatible", "model": "gpt-4o"}
        })
        self.requests = []
        self.response_status = 200
        self.response_body = {
            "id": "resp-synthetic-0001",
            "choices": [{"message": {"content": json.dumps({
                "category": "STRONG", "rationale": "Synthetic result.", "job_evidence": []
            })}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }
        provider = OpenAICompatibleProvider(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(
                    lambda req: self.requests.append(req)
                    or httpx.Response(self.response_status, json=self.response_body)
                ),
                **kwargs,
            )
        )

        class Router:
            def __init__(self, configuration):
                self.router = AITaskRouter(configuration, provider_factory=lambda _name: provider)

            def generate_structured(self, **kwargs):
                return self.router.generate_structured(**kwargs)

        self.router_factory = Router

    def _queue(self, request_id="failed-attempt-0001"):
        response = self.h.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": request_id},
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def _run(self, operation_id, router=None, extra_env=None):
        env = {"MJOBS_DATABASE_URL": self.h.url, "MJOBS_OPERATION_MODE": "PERSONAL"}
        if extra_env:
            env.update(extra_env)
        self.h.router = router or self.router_factory
        with patch.dict(os.environ, env):
            return self.h.run_worker(operation_id)

    def _records(self, operation_id, store=None):
        store = store or self.h.store
        with store.engine.connect() as connection:
            return list(connection.execute(
                select(m.audit.c.payload).where(
                    m.audit.c.entity_id == operation_id,
                    m.audit.c.action == ATTEMPT_AUDIT_ACTION,
                ).order_by(m.audit.c.timestamp, m.audit.c.id)
            ).scalars())

    def _checkpoint(self, operation_id):
        with self.h.store.engine.connect() as connection:
            return connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                m.ai_evaluation_batches.c.id == operation_id,
                m.ai_evaluation_batches.c.profile_id == "fixture",
            )).scalar_one()

    @staticmethod
    def _assert_private(payloads):
        dumped = json.dumps(payloads)
        for secret in (
            "synthetic private sentinel", "Infrastructure engineer", "Synthetic Company",
            "alex@example.test", "Alex Fixture", "synthetic-secret-value",
        ):
            assert secret not in dumped, f"sensitive content persisted: {secret}"

    def test_failed_sent_attempt_is_persisted_sanitized_and_never_replayed(self):
        self.response_status = 503
        operation_id = self._queue()
        result = self._run(operation_id)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(len(self.requests), 1)
        self.assertIn("synthetic private sentinel", self.requests[0].content.decode())

        records = self._records(operation_id)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(set(record), {
            "candidate_id", "attempt", "outcome", "error_code", "usage_receipt",
        })
        checkpoint = self._checkpoint(operation_id)
        self.assertEqual(record["candidate_id"], next(iter(checkpoint)))
        self.assertEqual(record["attempt"], 1)
        self.assertEqual(record["outcome"], "CALL_STARTED_FAILED")
        self.assertEqual(record["error_code"], "AI_STRUCTURED_PROVIDER_FAILED")
        self.assertEqual(len(record["usage_receipt"]), 1)
        attempt = record["usage_receipt"][0]
        self.assertEqual(attempt["provider"], "openai-compatible")
        self.assertEqual(attempt["model"], "gpt-4o")
        self.assertEqual(attempt["status"], "FAILED")
        self.assertFalse(attempt["fallback"])
        self.assertTrue(attempt["request_sent"])
        self.assertIsNone(attempt["prompt_tokens"])
        self.assertIsNone(attempt["completion_tokens"])
        self.assertIsNone(attempt["estimated_cost_usd"])
        self.assertEqual(attempt["cost_provenance"], "UNAVAILABLE")
        self.assertEqual(attempt["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertEqual(attempt["error_code"], "AI_PROVIDER_HTTP_ERROR")
        self.assertGreaterEqual(attempt["latency_ms"], 0.0)
        self._assert_private(records)

        # No-replay/uncertainty semantics and completed-run isolation are unchanged.
        candidate = next(iter(checkpoint.values()))
        self.assertEqual(candidate["state"], "CALL_STARTED")
        self.assertNotIn("usage_receipt", candidate)
        self.assertEqual(self.h.store.ai_evaluation_history("fixture"), [])

        reopened = Store(self.h.url)
        try:
            self.assertEqual(self._records(operation_id, reopened), records)
        finally:
            reopened.engine.dispose()

        replay = self._queue()
        self.assertEqual(replay, operation_id)
        self._run(operation_id)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self._records(operation_id)), 1)

    def test_not_sent_attempt_persists_receipt_and_keeps_bounded_retry(self):
        class DenyingEngine(LLMTelemetryEngine):
            def acquire_slot(self, provider, task="general", **kwargs):
                raise AIConcurrencyLimitError("Synthetic saturation.", provider, 1, 1)

        operation_id = self._queue()
        with patch("services.ai.providers.openai_compatible.get_default_telemetry_engine",
                   return_value=DenyingEngine(budget_ceiling_usd=None)):
            first = self._run(operation_id)
        self.assertEqual(first["status"], "QUEUED")
        self.assertEqual(self.requests, [])

        records = self._records(operation_id)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["outcome"], "NOT_SENT")
        self.assertEqual(record["error_code"], "AI_PROVIDER_CONCURRENCY_LIMIT")
        self.assertEqual(len(record["usage_receipt"]), 1)
        attempt = record["usage_receipt"][0]
        self.assertEqual(attempt["provider"], "openai-compatible")
        self.assertEqual(attempt["model"], "gpt-4o")
        self.assertEqual(attempt["status"], "RATE_LIMITED")
        self.assertFalse(attempt["request_sent"])
        self.assertEqual(attempt["prompt_tokens"], 0)
        self.assertEqual(attempt["completion_tokens"], 0)
        self.assertEqual(attempt["cost_provenance"], "NOT_SENT")
        self.assertEqual(attempt["error_code"], "AI_PROVIDER_CONCURRENCY_LIMIT")
        self._assert_private(records)
        # The exact NOT_SENT replay-proof checkpoint shape is preserved.
        self.assertEqual(next(iter(self._checkpoint(operation_id).values())), {
            "state": "NOT_SENT", "attempt": 1,
            "error_code": "AI_PROVIDER_CONCURRENCY_LIMIT",
        })

        reopened = Store(self.h.url)
        try:
            self.assertEqual(self._records(operation_id, reopened), records)
        finally:
            reopened.engine.dispose()

        with self.h.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id
            ).values(next_attempt_at="2000-01-01T00:00:00+00:00"))
        second = self._run(operation_id)
        self.assertEqual(second["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 1)
        completed = next(iter(self._checkpoint(operation_id).values()))
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertEqual(len(completed["usage_receipt"]), 1)
        self.assertEqual(len(self._records(operation_id)), 1)
        history = self.h.client.get("/profiles/fixture/ai-cost-plan/evaluations").json()["runs"]
        self.assertEqual(history[0]["usage"]["attempt_count"], 1)

    def test_structured_output_failure_persists_successful_provider_attempt(self):
        self.response_body = {
            "id": "resp-synthetic-0002",
            "choices": [{"message": {"content": "not-json synthetic private sentinel"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }
        operation_id = self._queue()
        result = self._run(operation_id)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(len(self.requests), 1)

        records = self._records(operation_id)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["outcome"], "CALL_STARTED_FAILED")
        self.assertEqual(record["error_code"], "AI_STRUCTURED_OUTPUT_INVALID")
        attempt = record["usage_receipt"][0]
        self.assertEqual(attempt["status"], "SUCCESS")
        self.assertTrue(attempt["request_sent"])
        self.assertEqual(attempt["prompt_tokens"], 120)
        self.assertEqual(attempt["completion_tokens"], 30)
        self.assertEqual(attempt["estimated_cost_usd"], 0.0006)
        self.assertEqual(attempt["cost_provenance"], "PRICE_TABLE_ESTIMATE")
        self.assertEqual(attempt["provider_request_id"], "resp-synthetic-0002")
        self.assertIsNone(attempt["error_code"])
        self._assert_private(records)
        self.assertEqual(self._checkpoint(operation_id)[record["candidate_id"]]["state"], "CALL_STARTED")
        self.assertEqual(self.h.store.ai_evaluation_history("fixture"), [])
        self._run(operation_id)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self._records(operation_id)), 1)

    def test_untyped_exception_text_is_never_persisted(self):
        from services.ai.durable_evaluation import DurableEvaluationError

        for index, error in enumerate((
            DurableEvaluationError("Authorization: Bearer synthetic-secret-value"),
            ValueError("alex@example.test synthetic private sentinel"),
        )):
            class FailingRouter:
                def __init__(self, _configuration):
                    pass

                def generate_structured(self, **_kwargs):
                    raise error

            operation_id = self._queue(f"untyped-failure-{index:04d}")
            result = self._run(operation_id, router=FailingRouter)
            self.assertNotEqual(result["status"], "COMPLETED")
            records = self._records(operation_id)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["outcome"], "CALL_STARTED_FAILED")
            self.assertEqual(records[0]["error_code"], "AI_EVALUATION_FAILED")
            self.assertEqual(records[0]["usage_receipt"], [])
            self._assert_private(records)

    def test_stale_recovered_operation_does_not_write_attempt_history(self):
        from services.ai.providers import AIProviderError
        from workers.operations import recover_expired

        operation_id = self._queue("stale-failed-attempt-0001")
        store = self.h.store

        class StaleFailingRouter:
            def __init__(self, _configuration):
                pass

            def generate_structured(self, **_kwargs):
                with store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation_id
                    ).values(lease_expires_at="2000-01-01T00:00:00+00:00"))
                recover_expired(store)
                raise AIProviderError("AI_PROVIDER_TIMEOUT")

        result = self._run(operation_id, router=StaleFailingRouter)
        self.assertEqual(result["status"], "OWNERSHIP_EXPIRED")
        self.assertEqual(self._records(operation_id), [])


class ReceiptSanitizerTests(unittest.TestCase):
    def test_sanitizer_keeps_fixed_fields_only_and_bounds_the_list(self):
        receipt = sanitize_usage_receipt([
            {
                "provider": "openai-compatible",
                "model": "gpt-4o",
                "status": "FAILED",
                "request_sent": True,
                "latency_ms": 12.5,
                "error_code": "AI_PROVIDER_TIMEOUT",
                "prompt": "synthetic private sentinel",
                "email": "alex@example.test",
            },
            {"error_code": "Authorization: Bearer synthetic-secret-value"},
        ] + [{"provider": "ollama", "model": "synthetic"}] * 20)
        self.assertEqual(len(receipt), 16)
        self.assertEqual(sanitize_usage_receipt(["not-a-dict", None, 3]), [])
        self.assertEqual(sanitize_usage_receipt(None), [])
        self.assertEqual(set(receipt[0]), {
            "provider", "model", "status", "fallback", "request_sent",
            "prompt_tokens", "completion_tokens", "estimated_cost_usd",
            "cost_provenance", "actual_billed_cost_usd",
            "actual_billed_cost_provenance", "provider_request_id",
            "latency_ms", "error_code",
        })
        self.assertEqual(receipt[0]["error_code"], "AI_PROVIDER_TIMEOUT")
        self.assertIsNone(receipt[1]["error_code"])
        dumped = json.dumps(receipt)
        for secret in (
            "synthetic private sentinel", "alex@example.test",
            "synthetic-secret-value", "Authorization",
        ):
            self.assertNotIn(secret, dumped)


if __name__ == "__main__":
    unittest.main()
