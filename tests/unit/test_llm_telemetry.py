"""Unit tests for LLM Telemetry, Cost & Concurrency (MJ-REF-015)."""
import threading
import time
import unittest

from services.ai.telemetry import (
    AIBudgetExceededError,
    AIAdmissionObserverError,
    AIConcurrencyLimitError,
    LLMTelemetryEngine,
    calculate_token_cost,
    get_default_telemetry_engine,
)


class LLMTelemetryUnitTests(unittest.TestCase):
    def test_calculate_token_cost_pricing_models(self):
        # 1. GPT-4o: $2.50/M prompt, $10.00/M completion
        cost_gpt4o = calculate_token_cost("gpt-4o", 10_000, 2_000)
        # 10k * 2.50 / 1M = 0.025, 2k * 10 / 1M = 0.02 -> 0.045
        self.assertAlmostEqual(cost_gpt4o, 0.045, places=4)

        # 2. Claude-3-5-Sonnet: $3.00/M prompt, $15.00/M completion
        cost_claude = calculate_token_cost("claude-3-5-sonnet", 10_000, 1_000)
        # 10k * 3 / 1M = 0.03, 1k * 15 / 1M = 0.015 -> 0.045
        self.assertAlmostEqual(cost_claude, 0.045, places=4)

        # 3. Ollama / Local: $0.00 always
        cost_ollama = calculate_token_cost("ollama/llama3", 50_000, 20_000)
        self.assertEqual(cost_ollama, 0.0)
        self.assertEqual(calculate_token_cost("custom-model", 50_000, 20_000, provider="local"), 0.0)
        self.assertIsNone(calculate_token_cost("ollama/llama3", 50_000, 20_000, provider="openai-compatible"))

        # Unknown pricing cannot support a cost estimate.
        self.assertIsNone(calculate_token_cost("custom-model", 10_000, 1_000))
        self.assertAlmostEqual(calculate_token_cost("gpt-4o-mini", 10_000, 1_000), 0.0021)
        self.assertIsNone(calculate_token_cost("gpt-4o", None, 1_000))

    def test_record_attempt_and_fallback_chain(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=10.0)

        # Attempt 1: primary provider rate limited
        att1 = engine.record_attempt(
            task="job_scoring",
            provider="openai",
            model="gpt-4o",
            latency_ms=120.5,
            status="RATE_LIMITED",
            prompt_tokens=1500,
            completion_tokens=0,
            error_code="RATE_LIMIT_429",
            fallback_reason="RATE_LIMIT_FALLBACK",
        )

        self.assertEqual(att1["status"], "RATE_LIMITED")
        self.assertEqual(att1["error_code"], "RATE_LIMIT_429")
        self.assertEqual(att1["fallback_reason"], "RATE_LIMIT_FALLBACK")

        # Attempt 2: fallback provider succeeded
        att2 = engine.record_attempt(
            task="job_scoring",
            provider="anthropic",
            model="claude-3-5-sonnet",
            latency_ms=450.2,
            status="SUCCESS",
            prompt_tokens=1500,
            completion_tokens=300,
        )

        self.assertEqual(att2["status"], "SUCCESS")
        self.assertGreater(att2["estimated_cost"], 0.0)

        # Verify summary reflects both attempts
        summary = engine.get_summary()
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["successful_calls"], 1)
        self.assertEqual(summary["failed_calls"], 1)
        self.assertEqual(summary["total_tokens"], 3300)

        # Check by_provider grouping
        self.assertIn("openai", summary["by_provider"])
        self.assertIn("anthropic", summary["by_provider"])
        self.assertEqual(summary["by_provider"]["openai"]["error_rate"], 1.0)
        self.assertEqual(summary["by_provider"]["anthropic"]["error_rate"], 0.0)

    def test_concurrency_limits_enforced(self):
        engine = LLMTelemetryEngine(
            global_concurrency_limit=2,
            provider_concurrency_limits={"ollama": 1},
        )

        # 1. Test per-provider limit (ollama cap = 1)
        with engine.acquire_slot("ollama", "task1"):
            # Second attempt on ollama must fail with timeout/saturation
            with self.assertRaises(AIConcurrencyLimitError):
                with engine.acquire_slot("ollama", "task2", timeout_seconds=0.05):
                    pass

        # 2. Test slot release enables subsequent acquisition
        with engine.acquire_slot("ollama", "task3"):
            summary = engine.get_summary()
            self.assertEqual(summary["active_concurrency"], 1)

    def test_global_cap_blocks_another_provider_while_active(self):
        engine = LLMTelemetryEngine(global_concurrency_limit=1, budget_ceiling_usd=None)
        entered = threading.Event()
        release = threading.Event()

        def hold_slot():
            with engine.acquire_slot("openai", timeout_seconds=1):
                entered.set()
                release.wait(1)

        worker = threading.Thread(target=hold_slot)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with self.assertRaises(AIConcurrencyLimitError) as error:
                with engine.acquire_slot("azure-openai", timeout_seconds=0.03):
                    pass
            self.assertEqual(error.exception.current_active, 1)
            self.assertEqual(error.exception.limit, 1)
        finally:
            release.set()
            worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(engine.get_summary()["active_concurrency"], 0)

    def test_missing_usage_and_unknown_price_are_explicit(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        missing = engine.record_attempt(
            task="scoring", provider="openai", model="gpt-4o",
            latency_ms=2, status="SUCCESS",
        )
        self.assertIsNone(missing["prompt_tokens"])
        self.assertIsNone(missing["estimated_cost"])
        self.assertEqual(missing["usage_provenance"], "UNAVAILABLE")
        partial = engine.record_attempt(
            task="scoring", provider="openai", model="gpt-4o",
            latency_ms=2, status="SUCCESS", prompt_tokens=10,
        )
        self.assertEqual(partial["usage_provenance"], "PARTIAL")
        self.assertIsNone(partial["total_tokens"])
        unknown_model = engine.record_attempt(
            task="scoring", provider="openai", model="deployment-alias",
            latency_ms=2, status="SUCCESS", prompt_tokens=10, completion_tokens=5,
        )
        self.assertEqual(unknown_model["usage_provenance"], "PROVIDER_REPORTED")
        self.assertEqual(unknown_model["cost_provenance"], "UNAVAILABLE")
        self.assertIsNone(unknown_model["estimated_cost"])
        summary = engine.get_summary()
        self.assertEqual(summary["unknown_usage_calls"], 2)
        self.assertEqual(summary["unknown_cost_calls"], 3)
        self.assertEqual(summary["total_prompt_tokens"], 20)
        self.assertEqual(summary["total_tokens"], 25)  # Known lower bound includes partial prompt usage.
        self.assertEqual(summary["by_provider"]["openai"]["total_tokens"], 25)
        self.assertEqual(summary["by_task"]["scoring"]["total_tokens"], 25)

    def test_attempt_telemetry_discards_free_form_prompt_text(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        canary = "PRIVATE CANDIDATE PROMPT dylan@example.invalid"
        attempt = engine.record_attempt(
            task="scoring", provider="openai", model=canary,
            latency_ms=2, status="FAILED", error_code=canary,
            fallback_reason=canary,
        )

        self.assertEqual(attempt["model"], "unknown")
        self.assertIsNone(attempt["error_code"])
        self.assertIsNone(attempt["fallback_reason"])
        self.assertNotIn(canary, repr(engine.get_summary()))

    def test_default_engine_has_no_implicit_budget_stop(self):
        self.assertIsNone(get_default_telemetry_engine().get_summary()["budget_ceiling_usd"])

    def test_unsent_rate_reservation_rolls_back_but_sent_failure_consumes_limit(self):
        engine = LLMTelemetryEngine(
            global_request_rate_limit=1, rate_window_seconds=10, budget_ceiling_usd=None
        )
        with engine.acquire_slot("synthetic"):
            pass
        with engine.acquire_slot("synthetic"):
            engine.mark_request_sent()
        with self.assertRaises(Exception) as error:
            with engine.acquire_slot("other"):
                pass
        self.assertEqual(str(error.exception), "AI_PROVIDER_RATE_LIMIT")

    def test_cancellation_observer_exceptions_do_not_leak_admission_slots(self):
        class RaisingObserver:
            def __init__(self, raise_on_call):
                self.calls = 0
                self.raise_on_call = raise_on_call

            def is_set(self):
                self.calls += 1
                if self.calls == self.raise_on_call:
                    raise RuntimeError("observer failed")
                return False

        for raise_on_call in (1, 3):
            with self.subTest(raise_on_call=raise_on_call):
                engine = LLMTelemetryEngine(global_concurrency_limit=1, budget_ceiling_usd=None)
                observer = RaisingObserver(raise_on_call)
                with self.assertRaisesRegex(AIAdmissionObserverError, "AI_ADMISSION_OBSERVER_UNAVAILABLE"):
                    with engine.acquire_slot("openai", cancellation_event=observer):
                        self.fail("observer exception should prevent the slot body")

                self.assertEqual(engine.get_summary()["active_concurrency"], 0)
                with engine.acquire_slot("openai"):
                    self.assertEqual(engine.get_summary()["active_concurrency"], 1)
                self.assertEqual(engine.get_summary()["active_concurrency"], 0)

    def test_cancellation_observer_runs_outside_lock_and_deadline_is_rechecked(self):
        observer_entered = threading.Event()
        release_observer = threading.Event()
        summary_finished = threading.Event()
        admitted = threading.Event()
        errors = []

        class BlockingObserver:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                if self.calls == 2:
                    observer_entered.set()
                    release_observer.wait(timeout=30)
                return False

        engine = LLMTelemetryEngine(global_concurrency_limit=1, budget_ceiling_usd=None)

        def acquire():
            try:
                with engine.acquire_slot(
                    "openai",
                    timeout_seconds=1,
                    cancellation_event=BlockingObserver(),
                ):
                    admitted.set()
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=acquire)
        worker.start()
        self.assertTrue(observer_entered.wait(timeout=10))

        def read_summary():
            engine.get_summary()
            summary_finished.set()

        reader = threading.Thread(target=read_summary)
        reader.start()
        try:
            summary_unblocked = summary_finished.wait(timeout=10)
            time.sleep(1.1)  # outlast the 1 s admission deadline
        finally:
            release_observer.set()
            worker.join(timeout=10)
            reader.join(timeout=10)

        self.assertTrue(summary_unblocked, "observer must not hold the telemetry lock")
        self.assertFalse(worker.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertFalse(admitted.is_set(), "a blocked observer must not admit after the deadline")
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AIConcurrencyLimitError)
        self.assertEqual(engine.get_summary()["active_concurrency"], 0)

    def test_not_sent_attempt_has_known_zero_usage_and_cost(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        attempt = engine.record_attempt(
            task="scoring", provider="openai", model="unknown-deployment",
            latency_ms=1, status="BUDGET_STOP", request_sent=False,
        )
        self.assertFalse(attempt["request_sent"])
        self.assertEqual(attempt["usage_provenance"], "NOT_SENT")
        self.assertEqual(attempt["cost_provenance"], "NOT_SENT")
        self.assertEqual(attempt["total_tokens"], 0)
        self.assertEqual(attempt["estimated_cost"], 0.0)
        summary = engine.get_summary()
        self.assertEqual(summary["unknown_usage_calls"], 0)
        self.assertEqual(summary["unknown_cost_calls"], 0)

    def test_budget_ceiling_and_warning_trigger(self):
        # Set a low budget of $0.05
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=0.05,
            budget_warning_threshold=0.8,
        )

        # Record a call costing $0.042 (84% of budget)
        engine.record_attempt(
            task="resume_tailoring",
            provider="openai",
            model="gpt-4o",
            latency_ms=800,
            status="SUCCESS",
            prompt_tokens=12_000,
            completion_tokens=1_200,
        )

        summary = engine.get_summary()
        self.assertTrue(summary["budget_warning_triggered"])
        self.assertLess(summary["budget_remaining_usd"], 0.01)

        # Push past ceiling
        engine.record_attempt(
            task="resume_tailoring",
            provider="openai",
            model="gpt-4o",
            latency_ms=500,
            status="SUCCESS",
            prompt_tokens=10_000,
            completion_tokens=1_000,
        )

        # Next acquisition must be blocked by budget ceiling
        with self.assertRaises(AIBudgetExceededError):
            with engine.acquire_slot("openai", "resume_tailoring"):
                pass

    def test_budget_gates_project_only_canonical_names_without_spend_or_warning_bits(self):
        engine = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            budget_warning_threshold=0.5,
            task_budget_ceilings_usd={"job_scoring": 1.0, "custom-secret-task": 2.0},
            provider_budget_ceilings_usd={
                "openai-compatible": 0.5,
                "azure": 4.0,
                "azure-openai": 1.5,
                "custom-vendor": 3.0,
            },
        )
        engine.record_attempt(
            task="job_scoring",
            provider="openai-compatible",
            model="gpt-4o",
            latency_ms=10,
            status="SUCCESS",
            prompt_tokens=200_000,
            completion_tokens=0,
        )

        gates = engine.get_budget_gates()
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
        serialized = repr(gates)
        self.assertNotIn("custom-secret-task", serialized)
        self.assertNotIn("custom-vendor", serialized)
        self.assertNotIn("'provider': 'azure'", serialized)
        self.assertNotIn("process_local_warning_triggered", serialized)
        self.assertNotIn("warning_triggered", serialized)
        self.assertNotIn("budget_spend_usd", serialized)
        self.assertNotIn("total_cost_usd", serialized)

        alias_only = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            provider_budget_ceilings_usd={"azure": 2.5},
        )
        self.assertEqual(alias_only.get_budget_gates()["provider_ceilings"], [])

    def test_budget_gates_distinguish_shared_admission_and_invalid_threshold(self):
        shared_only = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            shared_admission_required=True,
        )
        self.assertEqual(
            shared_only.get_budget_gates()["enforcement_scope"],
            "SHARED_CONCURRENCY_AND_RATE_ONLY",
        )

        shared_with_local_cap = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            task_budget_ceilings_usd={"job_scoring": 1.0},
            shared_admission_required=True,
        )
        self.assertEqual(
            shared_with_local_cap.get_budget_gates()["enforcement_scope"],
            "SHARED_ADMISSION_BLOCKS_LOCAL_BUDGETS",
        )

        invalid_threshold = LLMTelemetryEngine(
            budget_ceiling_usd=None,
            budget_warning_threshold=float("nan"),
            task_budget_ceilings_usd={"job_scoring": 1.0},
        )
        gates = invalid_threshold.get_budget_gates()
        self.assertEqual(gates["status"], "UNAVAILABLE")
        self.assertEqual(gates["enforcement_scope"], "UNAVAILABLE")
        self.assertEqual(gates["task_ceilings"], [])
        self.assertEqual(gates["provider_ceilings"], [])


if __name__ == "__main__":
    unittest.main()
