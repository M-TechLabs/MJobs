"""Integration tests for GET /ai-telemetry/summary (Refs #385)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.ai_usage_aggregate import create_ai_usage_aggregate_router
import services.ai.telemetry as ai_telemetry


class _DummyStore:
    def profile(self, profile_id: str):
        raise NotImplementedError


class AITelemetrySummaryEndpointTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(create_ai_usage_aggregate_router(_DummyStore()))
        self.client = TestClient(app)

    def test_summary_exposes_live_spend_concurrency_billed_cost_without_pii(self):
        with patch.dict(os.environ, {
            "MJOBS_AI_CONCURRENCY_GLOBAL": "6",
            "MJOBS_AI_PROVIDER_BUDGETS_USD": '{"openai-compatible": 0.5}',
            "MJOBS_AI_BUDGET_WARNING_THRESHOLD": "0.5",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            engine = ai_telemetry.get_default_telemetry_engine()
            engine.record_attempt(
                task="job_scoring",
                provider="openai-compatible",
                model="gpt-4o",
                latency_ms=42,
                status="SUCCESS",
                prompt_tokens=1000,
                completion_tokens=200,
                billed_cost_usd=0.0123,
            )
            response = self.client.get("/ai-telemetry/summary")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "AVAILABLE")
        self.assertEqual(payload["enforcement_scope"], "PROCESS_LOCAL_ONLY")
        self.assertEqual(payload["global_concurrency_limit"], 6)
        self.assertEqual(payload["total_calls"], 1)
        self.assertEqual(payload["successful_calls"], 1)
        self.assertEqual(payload["total_tokens"], 1200)
        self.assertAlmostEqual(payload["actual_billed_cost_usd"], 0.0123, places=6)
        self.assertEqual(
            payload["actual_billed_cost_provenance"],
            "PROVIDER_REPORTED_USAGE_COST",
        )
        self.assertIn("openai-compatible", payload["by_provider"])
        self.assertIn("job_scoring", payload["by_task"])
        self.assertEqual(len(payload["recent_attempts"]), 1)
        dumped = json.dumps(payload)
        self.assertNotIn("prompt_text", dumped)
        self.assertNotIn("response_text", dumped)

    def test_invalid_env_config_degrades_summary_safely_without_leaking_value(self):
        with patch.dict(os.environ, {
            "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS": "secret-invalid-json-sentinel",
        }, clear=False), patch.object(ai_telemetry, "_DEFAULT_ENGINE", None):
            response = self.client.get("/ai-telemetry/summary")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "UNAVAILABLE")
        self.assertEqual(payload["enforcement_scope"], "UNAVAILABLE")
        self.assertEqual(payload["total_calls"], 0)
        self.assertIsNone(payload["actual_billed_cost_usd"])
        self.assertEqual(payload["actual_billed_cost_provenance"], "UNAVAILABLE")
        self.assertNotIn("secret-invalid-json-sentinel", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
