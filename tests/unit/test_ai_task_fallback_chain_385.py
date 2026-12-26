"""Runtime provider fallback chain safety and telemetry for MJ-REF-015."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import Field

from services.ai.providers import (
    AIProviderDisabled, AIProviderError, AIProviderNotSentError, ProviderCapabilities,
)
from services.ai.providers.local_endpoint import LocalEndpointProvider
from services.ai.providers.openai_compatible import OpenAICompatibleProvider
from services.ai.structured_output import StrictAIResult
from services.ai.tasks import (
    AITaskConfiguration, AITaskRouter, FALLBACK_CHAINS_ENV,
    load_fallback_chains_from_env,
)
from services.ai.telemetry import LLMTelemetryEngine
from services.ai.usage_receipt import capture_usage_receipt, project_usage_receipts


class _SyntheticResult(StrictAIResult):
    verdict: str = Field(min_length=1, max_length=32)


class _FakeProvider:
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

    def __init__(self, *, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


class TaskFallbackChainTests(unittest.TestCase):
    def _configuration(self):
        return AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai-compatible", "model": "gpt-4o"},
        })

    def test_not_sent_rate_limit_falls_back_to_next_provider_and_records_reason(self):
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            provider_request_rate_limits={"openai-compatible": 1},
            rate_window_seconds=60,
        )
        with engine.acquire_slot("openai-compatible"):
            engine.mark_request_sent()

        primary_transport = []
        provider_requests = []

        def forbidden_primary_factory(**kwargs):
            primary_transport.append(kwargs)
            raise AssertionError("rate-limited primary transport must not be constructed")

        primary = OpenAICompatibleProvider(client_factory=forbidden_primary_factory)
        fallback = LocalEndpointProvider(
            base_url="http://127.0.0.1:8080/v1",
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(lambda request: provider_requests.append(request) or httpx.Response(
                    200, json={
                        "choices": [{"message": {"content": "synthetic fallback output"}}],
                        "usage": {"prompt_tokens": 4, "completion_tokens": 2},
                    },
                )),
                **kwargs,
            ),
        )
        created = []

        def factory(name):
            created.append(name)
            return {"openai-compatible": primary, "local": fallback}[name]

        router = AITaskRouter(
            self._configuration(),
            provider_factory=factory,
            fallback_chains={"job_scoring": [
                {"provider": "local", "model": "synthetic-local"},
            ]},
        )
        with patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine",
            return_value=engine,
        ), capture_usage_receipt() as receipt:
            result = router.generate(task="job_scoring", prompt="synthetic prompt", timeout_seconds=1)

        self.assertEqual(result, "synthetic fallback output")
        self.assertEqual(created, ["openai-compatible", "local"])
        self.assertEqual(primary_transport, [])
        self.assertEqual(len(provider_requests), 1)
        summary = engine.get_summary()
        self.assertEqual(summary["total_calls"], 2)
        primary_attempt, fallback_attempt = summary["recent_attempts"]
        self.assertEqual(primary_attempt["status"], "RATE_LIMITED")
        self.assertFalse(primary_attempt["request_sent"])
        self.assertIsNone(primary_attempt["fallback_reason"])
        self.assertEqual(fallback_attempt["status"], "SUCCESS")
        self.assertTrue(fallback_attempt["request_sent"])
        self.assertEqual(fallback_attempt["fallback_reason"], "FALLBACK_AI_PROVIDER_RATE_LIMIT")
        projected = project_usage_receipts({"job": {"usage_receipt": receipt}})
        self.assertEqual(projected["sent_attempt_count"], 1)
        self.assertEqual(projected["fallback_attempt_count"], 1)
        self.assertEqual(projected["providers"], ["local"])
        self.assertEqual(
            router.get_task_summary()["job_scoring"]["provider_fallback_chain"],
            [{"provider": "local", "model": "synthetic-local"}],
        )

    def test_structured_fallback_runs_only_after_not_sent_transient_error(self):
        primary = _FakeProvider(
            error=AIProviderNotSentError("AI_PROVIDER_TIMEOUT"),
        )
        fallback = _FakeProvider(result=json.dumps({"verdict": "ok"}))
        router = AITaskRouter(
            self._configuration(),
            provider_factory=lambda name: {
                "openai-compatible": primary, "local": fallback,
            }[name],
            fallback_chains={"job_scoring": [
                {"provider": "local", "model": "synthetic-local"},
            ]},
        )
        result = router.generate_structured(
            task="job_scoring",
            prompt="synthetic prompt",
            timeout_seconds=1,
            result_model=_SyntheticResult,
        )
        self.assertEqual(result.verdict, "ok")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)
        self.assertEqual(fallback.calls[0]["model"], "synthetic-local")

    def test_no_fallback_after_sent_failure_budget_stop_or_cancellation(self):
        cases = (
            AIProviderError("AI_PROVIDER_HTTP_ERROR"),
            AIProviderNotSentError("AI_PROVIDER_BUDGET_EXCEEDED"),
            AIProviderNotSentError("AI_PROVIDER_CANCELLED"),
            AIProviderNotSentError("AI_PROVIDER_REQUEST_INVALID"),
            AIProviderNotSentError("AI_PROVIDER_CONFIGURATION_INVALID"),
        )
        for error in cases:
            with self.subTest(error=getattr(error, "code", type(error).__name__)):
                primary = _FakeProvider(error=error)
                fallback = _FakeProvider(result="must not run")
                router = AITaskRouter(
                    self._configuration(),
                    provider_factory=lambda name: {
                        "openai-compatible": primary, "local": fallback,
                    }[name],
                    fallback_chains={"job_scoring": [
                        {"provider": "local", "model": "synthetic-local"},
                    ]},
                )
                with self.assertRaises(AIProviderError) as raised:
                    router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
                self.assertEqual(raised.exception.code, error.code)
                self.assertEqual(fallback.calls, [])

    def test_disabled_primary_never_falls_back(self):
        factory_calls = []
        router = AITaskRouter(
            AITaskConfiguration.default(),
            provider_factory=lambda name: factory_calls.append(name) or _FakeProvider(),
        )
        with self.assertRaises(AIProviderDisabled):
            router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(factory_calls, [])

    def test_invalid_fallback_chains_fail_closed_without_echoing_values(self):
        configuration = self._configuration()
        invalid_chains = (
            {"unknown-task": [{"provider": "local", "model": "m"}]},
            {"job_scoring": "not-a-chain"},
            {"job_scoring": [{"provider": "disabled", "model": None}]},
            {"job_scoring": [{"provider": "local", "model": "m"},
                             {"provider": "local", "model": "m"}]},
            {"job_scoring": [{"provider": "openai-compatible", "model": "gpt-4o"}]},
            {"job_scoring": [{"provider": "local", "model": "m"}] * 5},
            {"job_scoring": [{"provider": "local", "model": "sk-private-secret"}]},
        )
        for chains in invalid_chains:
            with self.subTest(chains=chains):
                with self.assertRaises(ValueError) as raised:
                    AITaskRouter(configuration, fallback_chains=chains)
                self.assertIn(str(raised.exception), {
                    "AI_TASK_UNSUPPORTED", "AI_TASK_CONFIG_INVALID", "AI_MODEL_ID_INVALID",
                })
                self.assertNotIn("sk-private-secret", str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            AITaskRouter(
                AITaskConfiguration.default(),
                fallback_chains={"job_scoring": [{"provider": "local", "model": "m"}]},
            )
        self.assertEqual(str(raised.exception), "AI_TASK_CONFIG_INVALID")

    def test_env_fallback_chains_unset_or_blank_returns_empty(self):
        configuration = self._configuration()
        for env in ({}, {FALLBACK_CHAINS_ENV: ""}, {FALLBACK_CHAINS_ENV: "   "}):
            with self.subTest(env=env):
                self.assertEqual(load_fallback_chains_from_env(configuration, env=env), {})

    def test_env_fallback_chains_wire_into_router_and_record_fallback(self):
        raw = json.dumps({"job_scoring": [{"provider": "local", "model": "synthetic-local"}]})
        primary = _FakeProvider(error=AIProviderNotSentError("AI_PROVIDER_RATE_LIMIT"))
        fallback = _FakeProvider(result="env fallback ok")
        with patch.dict("os.environ", {FALLBACK_CHAINS_ENV: raw}, clear=False):
            router = AITaskRouter(
                self._configuration(),
                provider_factory=lambda name: {
                    "openai-compatible": primary, "local": fallback,
                }[name],
            )
        result = router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(result, "env fallback ok")
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.calls), 1)
        self.assertEqual(
            router.get_task_summary()["job_scoring"]["provider_fallback_chain"],
            [{"provider": "local", "model": "synthetic-local"}],
        )

    def test_explicit_empty_fallback_chains_overrides_env(self):
        raw = json.dumps({"job_scoring": [{"provider": "local", "model": "synthetic-local"}]})
        primary = _FakeProvider(error=AIProviderNotSentError("AI_PROVIDER_RATE_LIMIT"))
        fallback = _FakeProvider(result="must not run")
        with patch.dict("os.environ", {FALLBACK_CHAINS_ENV: raw}, clear=False):
            router = AITaskRouter(
                self._configuration(),
                provider_factory=lambda name: {
                    "openai-compatible": primary, "local": fallback,
                }[name],
                fallback_chains={},
            )
        with self.assertRaises(AIProviderNotSentError) as raised:
            router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(raised.exception.code, "AI_PROVIDER_RATE_LIMIT")
        self.assertEqual(fallback.calls, [])
        self.assertEqual(router.get_task_summary()["job_scoring"]["provider_fallback_chain"], [])

    def test_env_fallback_chains_ignore_disabled_task_without_enabling_it(self):
        raw = json.dumps({"job_scoring": [{"provider": "local", "model": "synthetic-local"}]})
        factory_calls = []
        with patch.dict("os.environ", {FALLBACK_CHAINS_ENV: raw}, clear=False):
            router = AITaskRouter(
                AITaskConfiguration.default(),
                provider_factory=lambda name: factory_calls.append(name) or _FakeProvider(),
            )
        self.assertEqual(router.get_task_summary()["job_scoring"]["provider_fallback_chain"], [])
        with self.assertRaises(AIProviderDisabled):
            router.generate(task="job_scoring", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(factory_calls, [])

    def test_invalid_env_fallback_chains_fail_closed_without_echoing_values(self):
        configuration = self._configuration()
        invalid_values = (
            "{not-json",
            "[]",
            json.dumps({"unknown-task": [{"provider": "local", "model": "m"}]}),
            json.dumps({"job_scoring": "not-a-list"}),
            json.dumps({"job_scoring": [{"provider": "disabled", "model": None}]}),
            json.dumps({"job_scoring": [{"provider": "local", "model": "m"}] * 2}),
            json.dumps({"job_scoring": [{"provider": "openai-compatible", "model": "gpt-4o"}]}),
            json.dumps({"job_scoring": [{"provider": "local", "model": "m"}] * 5}),
            json.dumps({"job_scoring": [{"provider": "local", "model": "sk-private-secret"}]}),
        )
        for raw in invalid_values:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as raised:
                    load_fallback_chains_from_env(configuration, env={FALLBACK_CHAINS_ENV: raw})
                self.assertIn(str(raised.exception), {
                    "AI_TASK_UNSUPPORTED", "AI_TASK_CONFIG_INVALID", "AI_MODEL_ID_INVALID",
                })
                self.assertNotIn("sk-private-secret", str(raised.exception))

    def test_durable_evaluation_disables_env_fallback_for_saved_key_binding(self):
        from services.ai import durable_evaluation

        configuration = AITaskConfiguration.from_mapping({
            "job_scoring": {"provider": "openai", "model": "gpt-4o-mini"},
        })
        snapshot = {
            "evaluator_version": durable_evaluation.EVALUATOR_VERSION,
            "configuration": configuration.to_dict(),
            "candidates": [{"job_id": "j1", "deterministic_score": 80,
                            "title": "Engineer", "company": "Acme", "description": "Build"}],
            "profile_version": 1,
            "job_fingerprints": {},
        }
        digest = durable_evaluation._digest(snapshot)
        operation = {
            "id": "op-1", "entity_id": "p-1",
            "params": {"snapshot_digest": digest},
        }
        seen_router_kwargs = []

        class _MockResult:
            def mappings(self):
                return self

            def one(self):
                return {"snapshot": snapshot}

        class _MockConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, *args, **kwargs):
                return _MockResult()

        class _MockStore:
            class engine:
                @staticmethod
                def connect():
                    return _MockConn()

        class _StopLoop(Exception):
            pass

        class _Check:
            @staticmethod
            def remaining_seconds():
                raise _StopLoop()

        def _fake_router(cfg, **kwargs):
            seen_router_kwargs.append(kwargs)
            return AITaskRouter(cfg, **kwargs)

        raw = json.dumps({"job_scoring": [{"provider": "local", "model": "synthetic-local"}]})
        with (
            patch.dict("os.environ", {FALLBACK_CHAINS_ENV: raw}, clear=False),
            patch("services.ai.provider_credentials.bound_provider_factory",
                  return_value=lambda name: _FakeProvider()),
            patch.object(durable_evaluation, "AITaskRouter", side_effect=_fake_router),
        ):
            with self.assertRaises(_StopLoop):
                durable_evaluation.evaluate_for_operation(_MockStore(), operation, _Check())
        self.assertEqual(seen_router_kwargs[0]["fallback_chains"], {})

        seen_router_kwargs.clear()
        with (
            patch.dict("os.environ", {FALLBACK_CHAINS_ENV: raw}, clear=False),
            patch("services.ai.provider_credentials.bound_provider_factory", return_value=None),
            patch.object(durable_evaluation, "AITaskRouter", side_effect=_fake_router),
        ):
            with self.assertRaises(_StopLoop):
                durable_evaluation.evaluate_for_operation(_MockStore(), operation, _Check())
        self.assertNotIn("fallback_chains", seen_router_kwargs[0])


if __name__ == "__main__":
    unittest.main()
