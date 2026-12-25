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
from services.ai.usage_receipt import reconcile_provider_invoices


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


class ProviderInvoiceReconciliationUnitTests(unittest.TestCase):
    """Synthetic invoices cover currency, tax, credits, aggregate and failure paths."""

    def _engine_with_usage(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        engine.record_attempt(
            task="job_scoring", provider="openai-compatible", model="gpt-4o",
            latency_ms=5, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
            billed_cost_usd=6.25, provider_request_id="req-invoice-1",
        )
        engine.record_attempt(
            task="job_scoring", provider="openai-compatible", model="gpt-4o",
            latency_ms=5, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
            billed_cost_usd=3.75, provider_request_id="req-invoice-2",
        )
        return engine

    def _invoice(self, **overrides):
        invoice = {
            "invoice_id": "INV-2026-0001",
            "provider": "openai-compatible",
            "currency": "USD",
            "lines": [
                {
                    "amount": 6.25,
                    "provider_request_ids": ["req-invoice-1"],
                    "description": "private invoice line text",
                },
                {
                    "amount": 3.75,
                    "provider_request_ids": ["req-invoice-2"],
                },
            ],
            "subtotal": 10.0,
            "tax": 0.80,
            "credits": 0.50,
            "total": 10.30,
        }
        invoice.update(overrides)
        return invoice

    def test_usd_aggregate_invoice_with_tax_and_credits_reconciles_without_mutation(self):
        engine = self._engine_with_usage()
        summary = engine.reconcile_provider_invoices([self._invoice()])

        self.assertEqual(summary["status"], "RECONCILED")
        self.assertIsNone(summary["reason_code"])
        self.assertEqual(summary["invoice_count"], 1)
        self.assertEqual(summary["actual_cost_usd"], 10.30)
        self.assertEqual(summary["actual_cost_provenance"], "PROVIDER_INVOICE_TOTAL")
        self.assertEqual(summary["subtotal_usd"], 10.0)
        self.assertEqual(summary["tax_usd"], 0.8)
        self.assertEqual(summary["credits_usd"], 0.5)
        self.assertEqual(summary["total_usd"], 10.3)
        self.assertEqual(summary["reported_usage_cost_usd"], 10.0)
        self.assertEqual(summary["reconciliation_variance_usd"], 0.0)

        invoice = summary["invoices"][0]
        self.assertEqual(invoice["status"], "RECONCILED")
        self.assertEqual(invoice["currency"], "USD")
        self.assertEqual(invoice["currency_provenance"], "USD_NATIVE")
        self.assertIsNone(invoice["exchange_rate_to_usd"])
        self.assertEqual(invoice["actual_cost_usd"], 10.30)
        self.assertEqual(invoice["actual_cost_provenance"], "PROVIDER_INVOICE_TOTAL")
        self.assertEqual(invoice["matched_attempt_count"], 2)
        self.assertEqual(invoice["line_count"], 2)
        self.assertEqual(invoice["unmatched_request_ids"], [])
        self.assertNotIn("private invoice line text", repr(summary))

        # Invoice provenance is aggregate-only: it never overwrites attempt-level
        # provider usage.cost or process-local budget estimates.
        attempts = engine.get_summary()["recent_attempts"]
        self.assertEqual(attempts[0]["actual_billed_cost_usd"], 6.25)
        self.assertEqual(attempts[0]["actual_billed_cost_provenance"],
                         "PROVIDER_REPORTED_USAGE_COST")
        self.assertEqual(engine.get_summary()["actual_billed_cost_usd"], 10.0)
        self.assertEqual(engine.get_summary()["total_cost_usd"], 0.005)

    def test_aggregate_only_invoice_without_line_ids_reconciles_against_provider_usage(self):
        engine = self._engine_with_usage()
        invoice = self._invoice(lines=None)
        summary = engine.reconcile_provider_invoices([invoice])
        self.assertEqual(summary["status"], "RECONCILED")
        recon = summary["invoices"][0]
        self.assertEqual(recon["matched_attempt_count"], 2)
        self.assertEqual(recon["reported_usage_cost_usd"], 10.0)
        self.assertEqual(recon["actual_cost_usd"], 10.3)

    def test_usage_subtotal_variance_is_explicit_and_not_hidden(self):
        engine = self._engine_with_usage()
        invoice = self._invoice(
            subtotal=10.50, tax=0.80, credits=0.50, total=10.80, lines=None,
        )
        summary = engine.reconcile_provider_invoices([invoice])
        self.assertEqual(summary["status"], "VARIANCE")
        self.assertEqual(summary["reason_code"], "USAGE_SUBTOTAL_VARIANCE")
        self.assertEqual(summary["actual_cost_usd"], 10.8)
        self.assertEqual(summary["actual_cost_provenance"], "PROVIDER_INVOICE_TOTAL")
        self.assertEqual(summary["reported_usage_cost_usd"], 10.0)
        self.assertEqual(summary["reconciliation_variance_usd"], 0.5)
        self.assertEqual(summary["invoices"][0]["status"], "VARIANCE")

    def test_missing_usage_or_unmatched_requests_still_preserve_known_invoice_total(self):
        engine = LLMTelemetryEngine(budget_ceiling_usd=None)
        engine.record_attempt(
            task="job_scoring", provider="openai-compatible", model="gpt-4o",
            latency_ms=5, status="SUCCESS", prompt_tokens=1000, completion_tokens=0,
            provider_request_id="req-without-cost",
        )
        unavailable = engine.reconcile_provider_invoices([self._invoice(
            lines=None,
        )])
        self.assertEqual(unavailable["status"], "INCOMPLETE")
        row = unavailable["invoices"][0]
        self.assertEqual(row["status"], "USAGE_UNAVAILABLE")
        self.assertEqual(row["reason_code"], "USAGE_UNAVAILABLE")
        self.assertEqual(row["actual_cost_usd"], 10.30)
        self.assertEqual(row["actual_cost_provenance"], "PROVIDER_INVOICE_TOTAL")
        self.assertIsNone(row["reported_usage_cost_usd"])
        self.assertIsNone(row["reconciliation_variance_usd"])

        unmatched = engine.reconcile_provider_invoices([
            self._invoice(lines=[{
                "amount": 10.0, "provider_request_ids": ["req-missing"],
            }], subtotal=10.0),
        ])
        row = unmatched["invoices"][0]
        self.assertEqual(row["status"], "UNMATCHED_REQUEST_IDS")
        self.assertEqual(row["unmatched_request_ids"], ["req-missing"])
        self.assertEqual(row["actual_cost_usd"], 10.30)
        self.assertIsNone(row["reported_usage_cost_usd"])

        no_usage = engine.reconcile_provider_invoices([self._invoice(
            provider="anthropic", currency="USD", lines=None,
        )])
        row = no_usage["invoices"][0]
        self.assertEqual(row["status"], "NO_RECORDED_USAGE")
        self.assertEqual(row["matched_attempt_count"], 0)
        self.assertEqual(row["actual_cost_usd"], 10.30)
        self.assertIsNone(row["reported_usage_cost_usd"])

    def test_non_usd_invoices_are_marked_not_converted_and_never_summed_into_usd(self):
        engine = self._engine_with_usage()
        eur_invoice = self._invoice(
            invoice_id="INV-EUR-1", provider="anthropic", currency="EUR", lines=None,
            subtotal=10.0, tax=1.0, credits=0.5, total=10.5,
        )
        for extra in ({}, {"exchange_rate_to_usd": 1.1}):
            with self.subTest(supplied_rate=bool(extra)):
                summary = engine.reconcile_provider_invoices([
                    {**eur_invoice, **extra},
                ])
                self.assertEqual(summary["status"], "INCOMPLETE")
                self.assertEqual(summary["reason_code"], "NON_USD_NOT_CONVERTED")
                self.assertEqual(summary["invoice_count"], 1)
                self.assertEqual(summary["not_converted_invoice_count"], 1)
                self.assertIsNone(summary["actual_cost_usd"])
                self.assertEqual(summary["actual_cost_provenance"], "UNAVAILABLE")
                self.assertIsNone(summary["subtotal_usd"])
                self.assertIsNone(summary["tax_usd"])
                self.assertIsNone(summary["credits_usd"])
                self.assertIsNone(summary["total_usd"])
                row = summary["invoices"][0]
                self.assertEqual(row["status"], "NOT_CONVERTED")
                self.assertEqual(row["reason_code"], "NON_USD_NOT_CONVERTED")
                self.assertEqual(row["currency"], "EUR")
                self.assertEqual(row["currency_provenance"], "NOT_CONVERTED")
                self.assertIsNone(row["exchange_rate_to_usd"])
                self.assertIsNone(row["subtotal_usd"])
                self.assertIsNone(row["tax_usd"])
                self.assertIsNone(row["credits_usd"])
                self.assertIsNone(row["total_usd"])
                self.assertIsNone(row["actual_cost_usd"])
                self.assertEqual(row["actual_cost_provenance"], "UNAVAILABLE")

        mixed = engine.reconcile_provider_invoices([
            self._invoice(),
            {
                **eur_invoice,
                "tax": 500.0,
                "credits": 0.0,
                "total": 510.0,
                "exchange_rate_to_usd": 1.1,
            },
        ])
        self.assertEqual(mixed["status"], "INCOMPLETE")
        self.assertEqual(mixed["reason_code"], "NON_USD_NOT_CONVERTED")
        self.assertEqual(mixed["invoice_count"], 2)
        self.assertEqual(mixed["not_converted_invoice_count"], 1)
        # Only the USD invoice contributes to USD totals; foreign total, tax and
        # credits are excluded even when an exchange rate is supplied.
        self.assertEqual(mixed["actual_cost_usd"], 10.30)
        self.assertEqual(mixed["actual_cost_provenance"], "PROVIDER_INVOICE_TOTAL")
        self.assertEqual(mixed["subtotal_usd"], 10.0)
        self.assertEqual(mixed["tax_usd"], 0.8)
        self.assertEqual(mixed["credits_usd"], 0.5)
        self.assertEqual(mixed["total_usd"], 10.3)
        self.assertEqual(mixed["reported_usage_cost_usd"], 10.0)
        self.assertEqual(mixed["reconciliation_variance_usd"], 0.0)
        self.assertEqual(
            [row["status"] for row in mixed["invoices"]],
            ["RECONCILED", "NOT_CONVERTED"],
        )

    def test_malformed_invoices_fail_closed_and_never_echo_untrusted_text(self):
        engine = self._engine_with_usage()
        canary = "PRIVATE INVOICE CANARY dylan@example.invalid"
        cases = [
            (self._invoice(subtotal=10.0, tax=0.8, credits=0.5, total=10.0),
             "TOTAL_MISMATCH"),
            (self._invoice(tax=-0.1), "INVALID_TAX"),
            (self._invoice(credits=float("nan")), "INVALID_CREDITS"),
            (self._invoice(total=float("inf")), "INVALID_TOTAL"),
            (self._invoice(subtotal=9.0), "LINE_SUBTOTAL_MISMATCH"),
            (self._invoice(currency="US"), "INVALID_CURRENCY"),
            (self._invoice(currency="EUR", total=10.0), "TOTAL_MISMATCH"),
            (self._invoice(provider="bad provider"), "INVALID_PROVIDER"),
            (self._invoice(invoice_id=canary), "INVALID_INVOICE_ID"),
            (self._invoice(lines="not-a-list"), "INVALID_LINES"),
            (self._invoice(lines=[{"amount": 10.0, "provider_request_ids": [canary]}],
                           subtotal=10.0), "INVALID_REQUEST_ID"),
            ({k: v for k, v in self._invoice(lines=None).items() if k != "subtotal"},
             "MISSING_SUBTOTAL"),
            (self._invoice(period_start="2026-12-01"), "INVALID_PERIOD"),
            (self._invoice(period_start="2026-12-31", period_end="2026-12-01"),
             "INVALID_PERIOD"),
        ]
        for invoice, reason in cases:
            with self.subTest(reason=reason):
                summary = engine.reconcile_provider_invoices([invoice])
                row = summary["invoices"][0]
                self.assertEqual(row["status"], "INVALID_INVOICE")
                self.assertEqual(row["reason_code"], reason)
                self.assertIsNone(row["actual_cost_usd"])
                self.assertEqual(row["actual_cost_provenance"], "UNAVAILABLE")
                self.assertEqual(summary["actual_cost_provenance"], "UNAVAILABLE")
                self.assertNotIn(canary, repr(summary))

        non_dict = engine.reconcile_provider_invoices(["not-a-dict"])
        self.assertEqual(non_dict["invoices"][0]["status"], "INVALID_INVOICE")

    def test_duplicate_invoice_blocks_aggregate_actual_cost_and_empty_is_distinct(self):
        engine = self._engine_with_usage()
        duplicate = engine.reconcile_provider_invoices([
            self._invoice(), self._invoice(),
        ])
        self.assertEqual(duplicate["status"], "INCOMPLETE")
        self.assertEqual(duplicate["invoice_count"], 2)
        self.assertEqual(duplicate["invoices"][0]["status"], "RECONCILED")
        self.assertEqual(duplicate["invoices"][1]["status"], "DUPLICATE_INVOICE")
        self.assertIsNone(duplicate["invoices"][1]["actual_cost_usd"])
        self.assertIsNone(duplicate["actual_cost_usd"])
        self.assertEqual(duplicate["actual_cost_provenance"], "UNAVAILABLE")

        empty = engine.reconcile_provider_invoices([])
        self.assertEqual(empty["status"], "NO_INVOICES")
        self.assertEqual(empty["invoice_count"], 0)
        self.assertEqual(empty["not_converted_invoice_count"], 0)
        self.assertIsNone(empty["actual_cost_usd"])
        self.assertEqual(empty["actual_cost_provenance"],
                         "NO_RECORDED_PROVIDER_INVOICE")

        with self.assertRaises(ValueError):
            engine.reconcile_provider_invoices([self._invoice()] * 101)
        with self.assertRaises(ValueError):
            engine.reconcile_provider_invoices([self._invoice()], tolerance_usd=-1)
        with self.assertRaises(ValueError):
            reconcile_provider_invoices("not-a-list", [])

    def test_period_filter_and_undated_usage_fail_closed(self):
        dated_engine = self._engine_with_usage()
        newest = dated_engine.get_summary()["recent_attempts"][0]["timestamp_utc"][:10]
        reconciled = dated_engine.reconcile_provider_invoices([
            self._invoice(period_start=newest, period_end=newest, lines=None),
        ])
        self.assertEqual(reconciled["status"], "RECONCILED")
        outside = dated_engine.reconcile_provider_invoices([
            self._invoice(period_start="2000-01-01", period_end="2000-01-02", lines=None),
        ])
        self.assertEqual(outside["invoices"][0]["status"], "NO_RECORDED_USAGE")

        undated = reconcile_provider_invoices(
            [self._invoice(period_start=newest, period_end=newest, lines=None)],
            [{
                "provider": "openai-compatible",
                "request_sent": True,
                "actual_billed_cost_usd": 10.0,
                "actual_billed_cost_provenance": "PROVIDER_REPORTED_USAGE_COST",
            }],
        )
        row = undated["invoices"][0]
        self.assertEqual(row["status"], "USAGE_UNAVAILABLE")
        self.assertEqual(row["reason_code"], "UNDATED_USAGE")
        self.assertEqual(row["actual_cost_usd"], 10.30)


if __name__ == "__main__":
    unittest.main()
