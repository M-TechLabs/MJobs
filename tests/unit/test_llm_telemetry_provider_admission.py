"""Production provider admission and usage provenance for MJ-REF-015."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from services.ai.providers import AIProviderError, AzureOpenAIProvider, OpenAICompatibleProvider
from services.ai.telemetry import AIBudgetExceededError, AIRequestRateLimitError, LLMTelemetryEngine


class ProviderTelemetryAdmissionTests(unittest.TestCase):
    def _cases(self):
        return (
            (OpenAICompatibleProvider, "services.ai.providers.openai_compatible"),
            (AzureOpenAIProvider, "services.ai.providers.azure_openai"),
        )

    def test_rate_cap_is_applied_before_provider_transport_and_window_resets(self):
        requests = []
        now = [10.0]
        engine = LLMTelemetryEngine(
            global_request_rate_limit=3,
            provider_request_rate_limits={"openai-compatible": 1},
            rate_window_seconds=5,
            budget_ceiling_usd=None,
        )
        provider = OpenAICompatibleProvider(client_factory=lambda **kw: httpx.Client(
            transport=httpx.MockTransport(
                lambda req: requests.append(req) or httpx.Response(200, json={
                    "choices": [{"message": {"content": "ok"}}]
                })
            ), **kw
        ))
        fake_time = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _seconds: None, time=time.time)
        with patch("services.ai.telemetry.time", fake_time), patch(
            "services.ai.providers.openai_compatible.get_default_telemetry_engine", return_value=engine
        ):
            self.assertEqual(provider.generate(task="score", model="gpt-4o", prompt="safe", timeout_seconds=1), "ok")
            with self.assertRaises(AIProviderError) as error:
                provider.generate(task="score", model="gpt-4o", prompt="safe", timeout_seconds=1)
            self.assertEqual(error.exception.code, "AI_PROVIDER_RATE_LIMIT")
            self.assertEqual(len(requests), 1)
            now[0] += 5
            self.assertEqual(provider.generate(task="score", model="gpt-4o", prompt="safe", timeout_seconds=1), "ok")
        self.assertEqual(len(requests), 2)
        rejected = engine.get_summary()["recent_attempts"][1]
        self.assertEqual(rejected["status"], "RATE_LIMITED")
        self.assertFalse(rejected["request_sent"])

    def test_global_rate_cap_allows_independent_provider_until_global_limit(self):
        now = [1.0]
        engine = LLMTelemetryEngine(global_request_rate_limit=1, rate_window_seconds=10, budget_ceiling_usd=None)
        fake_time = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _seconds: None, time=time.time)
        with patch("services.ai.telemetry.time", fake_time):
            with engine.acquire_slot("one"):
                engine.mark_request_sent()
            with self.assertRaises(AIRequestRateLimitError) as error:
                with engine.acquire_slot("two"):
                    pass
        self.assertEqual(str(error.exception), "AI_PROVIDER_RATE_LIMIT")

    def test_rate_limited_providers_do_not_construct_or_send_transport(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.name):
                engine = LLMTelemetryEngine(
                    provider_request_rate_limits={provider_type.name: 1},
                    rate_window_seconds=30,
                    budget_ceiling_usd=None,
                )
                transport_calls = []
                provider = provider_type(client_factory=lambda **kwargs: transport_calls.append(kwargs))
                with engine.acquire_slot(provider_type.name):
                    engine.mark_request_sent()
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with self.assertRaises(AIProviderError) as error:
                        provider.generate(
                            task="scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=1
                        )
                self.assertEqual(error.exception.code, "AI_PROVIDER_RATE_LIMIT")
                self.assertEqual(transport_calls, [])

    def test_task_provider_budget_warning_independence_and_unknown_cost_stop(self):
        engine = LLMTelemetryEngine(
            task_budget_ceilings_usd={"scoring": 1.0},
            provider_budget_ceilings_usd={"openai-compatible": 0.5},
            budget_warning_threshold=0.2,
            budget_ceiling_usd=None,
        )
        engine.record_attempt(task="scoring", provider="openai-compatible", model="gpt-4o",
                              latency_ms=1, status="SUCCESS", prompt_tokens=100_000,
                              completion_tokens=0)
        self.assertTrue(engine.budget_warning_triggered_for(task="scoring", provider="other"))
        # Task ceiling is independent: another provider may proceed.
        with engine.acquire_slot("other", "scoring"):
            pass
        # Unknown cost under a provider cap blocks further spending instead of
        # treating unavailable metadata as a zero-dollar call.
        engine.record_attempt(task="other", provider="openai-compatible", model="unknown-alias",
                              latency_ms=1, status="SUCCESS", prompt_tokens=1, completion_tokens=1)
        with self.assertRaises(AIBudgetExceededError):
            with engine.acquire_slot("openai-compatible", "other"):
                pass

    def test_exhausted_task_budget_stops_real_provider_call_before_transport(self):
        sent = []
        engine = LLMTelemetryEngine(
            task_budget_ceilings_usd={"scoring": 0.1},
            budget_warning_threshold=0.5,
            budget_ceiling_usd=None,
        )
        provider = OpenAICompatibleProvider(client_factory=lambda **kw: httpx.Client(
            transport=httpx.MockTransport(lambda req: sent.append(req) or httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 100_000, "completion_tokens": 0},
            })), **kw
        ))
        with patch("services.ai.providers.openai_compatible.get_default_telemetry_engine", return_value=engine):
            self.assertEqual(provider.generate(task="scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=1), "ok")
            self.assertTrue(engine.budget_warning_triggered_for(task="scoring", provider=provider.name))
            with self.assertRaises(AIProviderError) as error:
                provider.generate(task="scoring", model="gpt-4o", prompt="synthetic", timeout_seconds=1)
        self.assertEqual(error.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
        self.assertEqual(len(sent), 1)
        self.assertEqual(engine.get_summary()["total_cost_usd"], 0.25)
        summary = engine.get_summary()
        self.assertTrue(summary["by_task"]["scoring"]["budget_warning_triggered"])
        self.assertEqual(summary["by_task"]["scoring"]["budget_spend_usd"], 0.25)
        self.assertEqual(summary["by_task"]["scoring"]["budget_cost_status"], "KNOWN")

    def test_summary_exposes_scoped_warning_boundaries_unknown_and_disabled(self):
        engine = LLMTelemetryEngine(
            task_budget_ceilings_usd={"task-a": 1.0},
            provider_budget_ceilings_usd={"provider-a": 1.0},
            budget_warning_threshold=0.5,
            budget_ceiling_usd=None,
        )
        engine.record_attempt(task="task-a", provider="provider-a", model="gpt-4o",
                              latency_ms=1, status="SUCCESS", prompt_tokens=100_000, completion_tokens=0)
        below = engine.get_summary()
        self.assertFalse(below["budget_warning_triggered"])
        self.assertFalse(below["by_task"]["task-a"]["budget_warning_triggered"])
        engine.record_attempt(task="task-a", provider="provider-a", model="gpt-4o",
                              latency_ms=1, status="SUCCESS", prompt_tokens=100_000, completion_tokens=0)
        at_threshold = engine.get_summary()
        self.assertTrue(at_threshold["by_task"]["task-a"]["budget_warning_triggered"])
        self.assertTrue(at_threshold["by_provider"]["provider-a"]["budget_warning_triggered"])
        engine.record_attempt(task="task-a", provider="provider-a", model="gpt-4o",
                              latency_ms=1, status="SUCCESS", prompt_tokens=100_000, completion_tokens=0)
        self.assertEqual(engine.get_summary()["by_task"]["task-a"]["budget_spend_usd"], 0.75)
        engine.record_attempt(task="unrelated", provider="unrelated", model="gpt-4o",
                              latency_ms=1, status="SUCCESS", prompt_tokens=300_000, completion_tokens=0)
        over = engine.get_summary()
        self.assertIsNone(over["by_task"]["unrelated"]["budget_ceiling_usd"])
        self.assertFalse(over["by_task"]["unrelated"]["budget_warning_triggered"])
        self.assertTrue(over["by_task"]["task-a"]["budget_warning_triggered"])
        unknown = LLMTelemetryEngine(task_budget_ceilings_usd={"task-a": 2}, budget_ceiling_usd=None)
        unknown.record_attempt(task="task-a", provider="provider-a", model="alias-private",
                               latency_ms=1, status="SUCCESS", prompt_tokens=1, completion_tokens=1)
        report = unknown.get_summary()["by_task"]["task-a"]
        self.assertEqual(report["budget_spend_usd"], 0.0)
        self.assertEqual(report["budget_cost_status"], "UNKNOWN")
        disabled = LLMTelemetryEngine(budget_ceiling_usd=None).get_summary()
        self.assertFalse(disabled["budget_warning_triggered"])

    def test_overlapping_admitted_calls_can_overshoot_until_spend_is_recorded(self):
        import threading
        engine = LLMTelemetryEngine(
            task_budget_ceilings_usd={"scoring": 0.1}, budget_ceiling_usd=None
        )
        barrier = threading.Barrier(2)
        failures = []

        def admitted_call():
            try:
                with engine.acquire_slot("p", "scoring"):
                    engine.mark_request_sent()
                    barrier.wait(timeout=2)
            except Exception as error:
                failures.append(error)

        workers = [threading.Thread(target=admitted_call) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
        self.assertEqual(failures, [])
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        for _ in range(2):
            engine.record_attempt(task="scoring", provider="p", model="gpt-4o",
                                  latency_ms=1, status="SUCCESS", prompt_tokens=100_000,
                                  completion_tokens=0)
        report = engine.get_summary()
        self.assertEqual(report["by_task"]["scoring"]["budget_spend_usd"], 0.5)
        with self.assertRaises(AIBudgetExceededError):
            with engine.acquire_slot("p", "scoring"):
                pass
        restarted = LLMTelemetryEngine(task_budget_ceilings_usd={"scoring": 0.1}, budget_ceiling_usd=None)
        self.assertEqual(restarted.get_summary()["by_task"]["scoring"]["budget_spend_usd"], 0.0)

    def test_provider_cap_blocks_transport_and_records_rejection(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                requests = []
                engine = LLMTelemetryEngine(
                    global_concurrency_limit=2,
                    provider_concurrency_limits={provider_type.name: 1},
                    budget_ceiling_usd=None,
                )
                provider = provider_type(
                    client_factory=lambda **kw: httpx.Client(
                        transport=httpx.MockTransport(
                            lambda req: requests.append(req) or httpx.Response(200, json={})
                        ), **kw
                    )
                )
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with engine.acquire_slot(provider.name):
                        with self.assertRaises(AIProviderError) as error:
                            provider.generate(
                                task="scoring", model="gpt-4o", prompt="test",
                                timeout_seconds=0.03,
                            )
                self.assertEqual(error.exception.code, "AI_PROVIDER_CONCURRENCY_LIMIT")
                self.assertEqual(requests, [])
                attempt = engine.get_summary()["recent_attempts"][-1]
                self.assertEqual(attempt["status"], "RATE_LIMITED")
                self.assertEqual(attempt["error_code"], "AI_PROVIDER_CONCURRENCY_LIMIT")
                self.assertFalse(attempt["request_sent"])
                self.assertEqual(attempt["usage_provenance"], "NOT_SENT")
                self.assertEqual(attempt["estimated_cost"], 0.0)
                self.assertEqual(engine.get_summary()["unknown_cost_calls"], 0)

    def test_budget_stop_blocks_transport(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                requests = []
                engine = LLMTelemetryEngine(budget_ceiling_usd=0)
                provider = provider_type(
                    client_factory=lambda **kw: httpx.Client(
                        transport=httpx.MockTransport(
                            lambda req: requests.append(req) or httpx.Response(200, json={})
                        ), **kw
                    )
                )
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with self.assertRaises(AIProviderError) as error:
                        provider.generate(task="scoring", model="gpt-4o", prompt="test", timeout_seconds=1)
                self.assertEqual(error.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")
                self.assertEqual(requests, [])
                self.assertEqual(engine.get_summary()["recent_attempts"][-1]["status"], "BUDGET_STOP")

    def test_missing_usage_is_unknown_and_failure_is_recorded(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                engine = LLMTelemetryEngine(budget_ceiling_usd=None)
                responses = [
                    httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
                    httpx.Response(503, text="unavailable"),
                ]
                provider = provider_type(
                    client_factory=lambda **kw: httpx.Client(
                        transport=httpx.MockTransport(lambda req: responses.pop(0)), **kw
                    )
                )
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    self.assertEqual(
                        provider.generate(task="scoring", model="gpt-4o", prompt="test", timeout_seconds=1),
                        "ok",
                    )
                    with self.assertRaises(AIProviderError):
                        provider.generate(task="scoring", model="gpt-4o", prompt="test", timeout_seconds=1)
                summary = engine.get_summary()
                self.assertEqual(summary["successful_calls"], 1)
                self.assertEqual(summary["failed_calls"], 1)
                self.assertEqual(summary["unknown_usage_calls"], 2)
                self.assertEqual(summary["unknown_cost_calls"], 2)
                self.assertIsNone(summary["recent_attempts"][0]["prompt_tokens"])
                self.assertEqual(summary["recent_attempts"][0]["cost_provenance"], "UNAVAILABLE")
                self.assertEqual(summary["recent_attempts"][1]["error_code"], "AI_PROVIDER_HTTP_ERROR")

    def test_client_construction_failure_is_recorded_as_not_sent(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                engine = LLMTelemetryEngine(budget_ceiling_usd=None)

                def fail_to_construct_client(**_kwargs):
                    raise RuntimeError("client construction failed")

                provider = provider_type(client_factory=fail_to_construct_client)
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with self.assertRaises(AIProviderError) as error:
                        provider.generate(
                            task="scoring",
                            model="gpt-4o",
                            prompt="test",
                            timeout_seconds=1,
                        )

                self.assertEqual(error.exception.code, "AI_PROVIDER_UNAVAILABLE")
                summary = engine.get_summary()
                attempt = summary["recent_attempts"][-1]
                self.assertFalse(attempt["request_sent"])
                self.assertEqual(attempt["usage_provenance"], "NOT_SENT")
                self.assertEqual(attempt["estimated_cost"], 0.0)
                self.assertEqual(attempt["error_code"], "AI_PROVIDER_UNAVAILABLE")
                self.assertEqual(summary["active_concurrency"], 0)

    def test_cancellation_observer_exception_after_admission_records_not_sent_failure(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                engine = LLMTelemetryEngine(budget_ceiling_usd=None)

                class RaisingObserver:
                    def __init__(self):
                        self.calls = 0

                    def is_set(self):
                        self.calls += 1
                        if self.calls == 4:
                            raise RuntimeError("observer failed after admission")
                        return False

                provider = provider_type(
                    client_factory=lambda **kw: httpx.Client(
                        transport=httpx.MockTransport(
                            lambda _request: httpx.Response(200, json={})
                        ),
                        **kw,
                    )
                )
                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with self.assertRaises(AIProviderError) as error:
                        provider.generate(
                            task="scoring",
                            model="gpt-4o",
                            prompt="test",
                            timeout_seconds=1,
                            cancellation_event=RaisingObserver(),
                        )

                self.assertEqual(error.exception.code, "AI_PROVIDER_UNAVAILABLE")
                summary = engine.get_summary()
                attempt = summary["recent_attempts"][-1]
                self.assertFalse(attempt["request_sent"])
                self.assertEqual(attempt["usage_provenance"], "NOT_SENT")
                self.assertEqual(summary["active_concurrency"], 0)
                with engine.acquire_slot(provider_type.name):
                    self.assertEqual(engine.get_summary()["active_concurrency"], 1)

    def test_invalid_content_settles_reported_usage_before_slot_release(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                requests = []
                engine = LLMTelemetryEngine(budget_ceiling_usd=2.5)
                responses = [
                    httpx.Response(
                        200,
                        json={
                            "choices": [{"message": {"content": ""}}],
                            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
                        },
                    ),
                    httpx.Response(
                        200,
                        json={"choices": [{"message": {"content": "should not be requested"}}]},
                    ),
                ]
                provider = provider_type(
                    client_factory=lambda **kw: httpx.Client(
                        transport=httpx.MockTransport(
                            lambda request: requests.append(request) or responses.pop(0)
                        ),
                        **kw,
                    )
                )

                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with self.assertRaises(AIProviderError) as invalid:
                        provider.generate(
                            task="scoring",
                            model="gpt-4o",
                            prompt="test",
                            timeout_seconds=1,
                        )
                    self.assertEqual(invalid.exception.code, "AI_PROVIDER_RESPONSE_INVALID")

                    with self.assertRaises(AIProviderError) as stopped:
                        provider.generate(
                            task="scoring",
                            model="gpt-4o",
                            prompt="test",
                            timeout_seconds=1,
                        )
                    self.assertEqual(stopped.exception.code, "AI_PROVIDER_BUDGET_EXCEEDED")

                summary = engine.get_summary()
                self.assertEqual(len(requests), 1)
                self.assertEqual(summary["total_cost_usd"], 2.5)
                self.assertEqual(summary["unknown_cost_calls"], 0)
                failed_attempt = summary["recent_attempts"][0]
                self.assertEqual(failed_attempt["status"], "FAILED")
                self.assertEqual(failed_attempt["error_code"], "AI_PROVIDER_RESPONSE_INVALID")
                self.assertEqual(failed_attempt["prompt_tokens"], 1_000_000)
                self.assertEqual(failed_attempt["estimated_cost"], 2.5)
                self.assertEqual(summary["active_concurrency"], 0)

    def test_cancel_while_queued_does_not_send_or_leak_slot(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                requests = []
                cancel = threading.Event()
                engine = LLMTelemetryEngine(global_concurrency_limit=1, budget_ceiling_usd=None)
                provider = provider_type(client_factory=lambda **kw: httpx.Client(
                    transport=httpx.MockTransport(
                        lambda req: requests.append(req) or httpx.Response(200, json={})
                    ), **kw
                ))
                errors = []

                def queued_call():
                    try:
                        provider.generate(
                            task="scoring", model="gpt-4o", prompt="test",
                            timeout_seconds=30, cancellation_event=cancel,
                        )
                    except AIProviderError as error:
                        errors.append(error.code)

                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    with engine.acquire_slot(provider.name):
                        worker = threading.Thread(target=queued_call)
                        worker.start()
                        time.sleep(0.03)
                        cancel.set()
                        worker.join(timeout=10)
                        self.assertFalse(worker.is_alive())
                        self.assertEqual(engine.get_summary()["active_concurrency"], 1)
                self.assertEqual(errors, ["AI_PROVIDER_CANCELLED"])
                self.assertEqual(requests, [])
                summary = engine.get_summary()
                self.assertEqual(summary["active_concurrency"], 0)
                self.assertFalse(summary["recent_attempts"][-1]["request_sent"])
                self.assertEqual(summary["unknown_usage_calls"], 0)

    def test_queued_call_observes_budget_recorded_before_slot_release(self):
        for provider_type, module in self._cases():
            with self.subTest(provider=provider_type.__name__):
                entered = threading.Event()
                release = threading.Event()
                requests = []
                errors = []
                engine = LLMTelemetryEngine(
                    global_concurrency_limit=1, budget_ceiling_usd=2.5
                )

                def handler(request):
                    requests.append(request)
                    entered.set()
                    release.wait(1)
                    return httpx.Response(200, json={
                        "choices": [{"message": {"content": "ok"}}],
                        "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0},
                    })

                provider = provider_type(client_factory=lambda **kw: httpx.Client(
                    transport=httpx.MockTransport(handler), **kw
                ))

                def first_call():
                    try:
                        provider.generate(
                            task="scoring", model="gpt-4o", prompt="test",
                            timeout_seconds=2,
                        )
                    except AIProviderError as error:
                        errors.append(error.code)

                with patch(f"{module}.get_default_telemetry_engine", return_value=engine):
                    worker = threading.Thread(target=first_call)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(1))
                        second = threading.Thread(target=lambda: self._capture_second(provider, errors))
                        second.start()
                        time.sleep(0.03)
                    finally:
                        release.set()
                        worker.join(timeout=2)
                        second.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertFalse(second.is_alive())
                self.assertEqual(errors, ["AI_PROVIDER_BUDGET_EXCEEDED"])
                self.assertEqual(len(requests), 1)
                summary = engine.get_summary()
                self.assertEqual(summary["total_cost_usd"], 2.5)
                self.assertEqual(summary["active_concurrency"], 0)
                self.assertEqual(summary["unknown_cost_calls"], 0)

    @staticmethod
    def _capture_second(provider, errors):
        try:
            provider.generate(task="scoring", model="gpt-4o", prompt="test", timeout_seconds=2)
        except AIProviderError as error:
            errors.append(error.code)


if __name__ == "__main__":
    unittest.main()
