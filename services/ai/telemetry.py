"""LLM Token, Cost, Provider-Attempt, and Concurrency Telemetry (MJ-REF-015).

Acceptance criteria:
1. Record provider/model, attempts/fallbacks, latency, prompt/output token counts,
   and estimated/actual cost provenance.
2. Add global and per-provider concurrency/rate caps.
3. Expose aggregate cost/usage analytics without logging prompt PII.
4. Allow configurable budget warnings/stops by task/provider.
5. Thread-safe operations, fallback chains, missing metadata handling.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
from math import ceil, isfinite
import os
import threading
import time
import re
from uuid import uuid4
from typing import Callable, Generator, Iterable, Literal, Mapping, TypedDict

from services.ai.shared_admission import (
    MAX_BUDGET_MICROS, AdmissionBudget, AdmissionLimitScope, SharedAdmissionAuthority,
    SharedAdmissionLease, SharedAdmissionRejected, SharedAdmissionUnavailableError,
    SharedBudgetRejected,
)


_LOGGER = logging.getLogger("mjobs.ai.budget")
_MAX_REPORTED_BILLED_COST_USD = 1_000_000.0
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_ATTEMPT_FALLBACK_REASON: ContextVar[str | None] = ContextVar(
    "mjobs_ai_attempt_fallback_reason", default=None
)


@contextmanager
def fallback_attempt_context(reason: str | None = None) -> Generator[None, None, None]:
    """Attach a bounded fallback reason to attempts recorded on this thread."""
    token = _ATTEMPT_FALLBACK_REASON.set(reason)
    try:
        yield
    finally:
        _ATTEMPT_FALLBACK_REASON.reset(token)


MODEL_PRICING_PER_MILLION: dict[str, tuple[float, float]] = {
    # model: (prompt_cost_per_million_tokens, completion_cost_per_million_tokens)
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4-turbo": (10.00, 30.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-3-opus": (15.00, 75.00),
    "gemini-1.5-pro": (1.25, 5.00),
    "gemini-1.5-flash": (0.075, 0.30),
}

def calculate_token_cost(
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    *,
    provider: str | None = None,
) -> float | None:
    """Estimate only when both token counts and a matching price are known."""
    if prompt_tokens is None or completion_tokens is None:
        return None
    clean_model = (model or "").casefold().strip()
    clean_provider = (provider or "").casefold().strip()
    if clean_provider in {"ollama", "local"} or (not clean_provider and clean_model.startswith("ollama/")):
        pricing = (0.0, 0.0)
    else:
        # Deployment aliases and dated variants may have different prices.
        pricing = MODEL_PRICING_PER_MILLION.get(clean_model)
    if pricing is None:
        return None
    try:
        cost = (
            max(0, prompt_tokens) * pricing[0] / 1_000_000
            + max(0, completion_tokens) * pricing[1] / 1_000_000
        )
    except OverflowError:
        return None
    if not isfinite(cost):
        return None
    return round(cost, 6)


def estimate_attempt_liability_usd(
    model: str | None,
    prompt: str,
    *,
    provider: str | None = None,
    max_output_tokens: int,
) -> float | None:
    """Conservative per-attempt cost upper bound for shared budget holds.

    Prompt tokens are bounded by UTF-8 bytes plus protocol overhead, and the
    completion bound comes from the provider request's output token cap. An
    unpriced remote model returns None so callers fail closed under a budget.
    """
    if not isinstance(prompt, str) or type(max_output_tokens) is not int or max_output_tokens < 1:
        return None
    prompt_bound = len(prompt.encode("utf-8")) + 256
    completion_bound = max_output_tokens + 256
    return calculate_token_cost(
        model, prompt_bound, completion_bound, provider=provider
    )


class AIBudgetExceededError(RuntimeError):
    """Raised when an AI task or session exceeds its configured budget ceiling."""

    def __init__(self, message: str, current_cost: float, budget_limit: float) -> None:
        super().__init__(message)
        self.current_cost = current_cost
        self.budget_limit = budget_limit


class AIAdmissionCancelledError(RuntimeError):
    """Raised when a queued request is cancelled before admission."""


class AIAdmissionObserverError(RuntimeError):
    """A cancellation observer failed without disclosing its private details."""

    def __init__(self) -> None:
        super().__init__("AI_ADMISSION_OBSERVER_UNAVAILABLE")


class AISharedAdmissionUnavailableError(RuntimeError):
    """Shared admission was required but could not be proven available."""

    def __init__(self) -> None:
        super().__init__("AI_SHARED_ADMISSION_UNAVAILABLE")


class AIConcurrencyLimitError(RuntimeError):
    """Raised when concurrency limits for a provider or global session are saturated."""

    def __init__(self, message: str, provider: str, current_active: int, limit: int) -> None:
        super().__init__(message)
        self.provider = provider
        self.current_active = current_active
        self.limit = limit


class AIRequestRateLimitError(RuntimeError):
    """Raised when a provider or global request window is exhausted."""

    def __init__(self, provider: str, limit: int) -> None:
        super().__init__("AI_PROVIDER_RATE_LIMIT")
        self.provider = provider
        self.limit = limit


class AttemptRecord(TypedDict):
    attempt_id: str
    task: str
    provider: str
    model: str
    latency_ms: float
    status: Literal["SUCCESS", "FAILED", "RATE_LIMITED", "FALLBACK", "BUDGET_STOP"]
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    estimated_cost: float | None
    usage_provenance: Literal["PROVIDER_REPORTED", "PARTIAL", "UNAVAILABLE", "NOT_SENT"]
    cost_provenance: Literal["PRICE_TABLE_ESTIMATE", "LOCAL_ZERO", "UNAVAILABLE", "NOT_SENT"]
    actual_billed_cost_usd: float | None
    actual_billed_cost_provenance: Literal[
        "PROVIDER_REPORTED_USAGE_COST", "UNAVAILABLE", "NOT_SENT"
    ]
    provider_request_id: str | None
    budget_settlement_status: Literal[
        "NOT_APPLICABLE", "REFUNDED", "SETTLED", "UNCERTAIN", "OVER_LIABILITY"
    ]
    reserved_liability_usd: float | None
    request_sent: bool
    fallback_reason: str | None
    error_code: str | None
    timestamp_utc: str


class TaskUsageSummary(TypedDict):
    total_calls: int
    successful_calls: int
    failed_calls: int
    total_prompt_tokens: int
    total_completion_tokens: int
    total_tokens: int
    total_cost_usd: float
    unknown_usage_calls: int
    unknown_cost_calls: int
    avg_latency_ms: float
    budget_ceiling_usd: float | None
    budget_spend_usd: float
    budget_warning_triggered: bool
    budget_cost_status: Literal["KNOWN", "UNKNOWN"]


class ProviderTelemetryReport(TypedDict):
    provider: str
    active_concurrency: int
    concurrency_limit: int
    total_calls: int
    total_tokens: int
    total_cost_usd: float
    unknown_usage_calls: int
    unknown_cost_calls: int
    error_rate: float
    budget_ceiling_usd: float | None
    budget_spend_usd: float
    budget_warning_triggered: bool
    budget_cost_status: Literal["KNOWN", "UNKNOWN"]


class AggregateTelemetryReport(TypedDict):
    total_calls: int
    successful_calls: int
    failed_calls: int
    active_concurrency: int
    global_concurrency_limit: int
    total_prompt_tokens: int
    total_completion_tokens: int
    total_tokens: int
    total_cost_usd: float
    actual_billed_cost_usd: float | None
    actual_billed_cost_provenance: Literal[
        "PROVIDER_REPORTED_USAGE_COST", "UNAVAILABLE", "NO_RECORDED_PROVIDER_ATTEMPT"
    ]
    unknown_usage_calls: int
    unknown_cost_calls: int
    budget_ceiling_usd: float | None
    budget_remaining_usd: float | None
    budget_warning_triggered: bool
    by_provider: dict[str, ProviderTelemetryReport]
    by_task: dict[str, TaskUsageSummary]
    recent_attempts: list[AttemptRecord]


class ProviderInvoiceReconciliationReport(TypedDict):
    status: Literal[
        "RECONCILED", "VARIANCE", "NOT_CONVERTED", "NO_RECORDED_USAGE",
        "USAGE_UNAVAILABLE", "UNMATCHED_REQUEST_IDS", "INVALID_INVOICE",
        "DUPLICATE_INVOICE",
    ]
    reason_code: str | None
    invoice_id: str | None
    provider: str | None
    currency: str | None
    currency_provenance: Literal["USD_NATIVE", "NOT_CONVERTED", "UNAVAILABLE"]
    exchange_rate_to_usd: float | None
    subtotal_usd: float | None
    tax_usd: float | None
    credits_usd: float | None
    total_usd: float | None
    actual_cost_usd: float | None
    actual_cost_provenance: Literal["PROVIDER_INVOICE_TOTAL", "UNAVAILABLE"]
    reported_usage_cost_usd: float | None
    reconciliation_variance_usd: float | None
    matched_attempt_count: int
    unmatched_request_ids: list[str]
    line_count: int


class ProviderInvoiceReconciliationSummary(TypedDict):
    status: Literal["NO_INVOICES", "RECONCILED", "VARIANCE", "INCOMPLETE"]
    reason_code: str | None
    invoice_count: int
    not_converted_invoice_count: int
    actual_cost_usd: float | None
    actual_cost_provenance: Literal[
        "PROVIDER_INVOICE_TOTAL", "UNAVAILABLE", "NO_RECORDED_PROVIDER_INVOICE"
    ]
    subtotal_usd: float | None
    tax_usd: float | None
    credits_usd: float | None
    total_usd: float | None
    reported_usage_cost_usd: float | None
    reconciliation_variance_usd: float | None
    invoices: list[ProviderInvoiceReconciliationReport]


class LLMTelemetryEngine:
    """Thread-safe telemetry engine tracking attempts, tokens, costs, and concurrency."""

    def __init__(
        self,
        *,
        global_concurrency_limit: int = 8,
        provider_concurrency_limits: Mapping[str, int] | None = None,
        global_request_rate_limit: int | None = None,
        provider_request_rate_limits: Mapping[str, int] | None = None,
        rate_window_seconds: float = 60.0,
        budget_ceiling_usd: float | None = 10.0,
        budget_warning_threshold: float = 0.8,
        task_budget_ceilings_usd: Mapping[str, float] | None = None,
        provider_budget_ceilings_usd: Mapping[str, float] | None = None,
        shared_admission: SharedAdmissionAuthority | None = None,
        shared_admission_required: bool = False,
        workspace_id: str = "workspace",
        budget_warning_listener: Callable[[Mapping[str, object]], None] | None = None,
    ) -> None:
        self.global_concurrency_limit = max(1, int(global_concurrency_limit))
        self.provider_concurrency_limits = {
            k.casefold(): max(1, int(v)) for k, v in (provider_concurrency_limits or {}).items()
        }
        self.global_request_rate_limit = global_request_rate_limit
        self.provider_request_rate_limits = {
            k.casefold(): max(1, int(v)) for k, v in (provider_request_rate_limits or {}).items()
        }
        self.rate_window_seconds = max(0.001, float(rate_window_seconds))
        self._rate_window_started = 0.0
        self._global_rate_count = 0
        self._provider_rate_counts: dict[str, int] = {}
        self._global_rate_reserved = 0
        self._provider_rate_reserved: dict[str, int] = {}
        self._rate_reservation = threading.local()
        self.budget_ceiling_usd = budget_ceiling_usd
        self.budget_warning_threshold = budget_warning_threshold
        self.task_budget_ceilings_usd = self._validated_budgets(task_budget_ceilings_usd or {})
        self.provider_budget_ceilings_usd = self._validated_budgets(provider_budget_ceilings_usd or {})
        if type(shared_admission_required) is not bool:
            raise ValueError("Invalid shared AI admission setting")
        if not isinstance(workspace_id, str) or not workspace_id.strip() or len(workspace_id) > 128:
            raise ValueError("Invalid shared AI admission setting")
        self.shared_admission = shared_admission
        self.shared_admission_required = shared_admission_required
        self.workspace_id = workspace_id.strip()
        if budget_warning_listener is not None and not callable(budget_warning_listener):
            raise ValueError("Invalid AI budget warning listener")
        self.budget_warning_listener = budget_warning_listener

        self._lock = threading.Lock()
        self._active_global: int = 0
        self._active_by_provider: dict[str, int] = {}
        self._attempts: list[AttemptRecord] = []
        self._total_cost_usd: float = 0.0
        self._task_costs: dict[str, float] = {}
        self._provider_costs: dict[str, float] = {}
        self._unknown_cost_tasks: set[str] = set()
        self._unknown_cost_providers: set[str] = set()
        self._warned_scopes: set[tuple[str, str, str]] = set()

    @staticmethod
    def _safe_dimension(value: str) -> str:
        normalized = value.casefold().strip()
        if len(normalized) <= 64 and re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", normalized):
            return normalized
        return "other"

    @staticmethod
    def _safe_attempt_code(value: str | None) -> str | None:
        """Keep bounded machine codes while excluding arbitrary provider text."""
        if not isinstance(value, str):
            return None
        normalized = value.strip().upper()
        return normalized if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", normalized) else None

    @staticmethod
    def _safe_model(value: str) -> str:
        """Retain ordinary model identifiers, never arbitrary prose or prompts."""
        if not isinstance(value, str):
            return "unknown"
        normalized = value.strip()
        if len(normalized) <= 128 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*", normalized):
            return normalized
        return "unknown"

    @staticmethod
    def _safe_request_id(value: str | None) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = value.strip()
        return normalized if _REQUEST_ID.fullmatch(normalized) else None

    def _has_configured_budgets(self) -> bool:
        return bool(
            self.budget_ceiling_usd is not None
            or self.task_budget_ceilings_usd
            or self.provider_budget_ceilings_usd
        )

    def _shared_budget_active(self) -> bool:
        return self.shared_admission is not None and self._has_configured_budgets()

    def _shared_budget_read_supported(self) -> bool:
        return self.shared_admission is not None and callable(
            getattr(self.shared_admission, "read_budget_totals", None)
        )

    @staticmethod
    def _usd_to_micros(value: float) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Invalid AI budget configuration")
        amount = float(value)
        if not isfinite(amount) or amount < 0:
            raise ValueError("Invalid AI budget configuration")
        micros = max(1, ceil(amount * 1_000_000))
        if micros > MAX_BUDGET_MICROS:
            raise ValueError("AI budget exceeds shared ledger limits")
        return micros

    def _build_shared_budget(
        self, task_key: str, provider_key: str, liability_usd: float | None
    ) -> AdmissionBudget | None:
        workspace_ceiling = self.budget_ceiling_usd
        provider_ceiling = self.provider_budget_ceilings_usd.get(provider_key)
        task_ceiling = self.task_budget_ceilings_usd.get(task_key)
        ceilings = [
            value for value in (workspace_ceiling, provider_ceiling, task_ceiling)
            if value is not None
        ]
        if not ceilings:
            return None
        try:
            workspace_micros = (
                self._usd_to_micros(workspace_ceiling)
                if workspace_ceiling is not None else None
            )
            provider_micros = (
                self._usd_to_micros(provider_ceiling)
                if provider_ceiling is not None else None
            )
            task_micros = (
                self._usd_to_micros(task_ceiling)
                if task_ceiling is not None else None
            )
        except ValueError:
            raise AIBudgetExceededError(
                "AI shared budget configuration is not representable",
                current_cost=0.0,
                budget_limit=float(min(ceilings)),
            ) from None
        if liability_usd is None:
            # Without a bounded per-attempt maximum, a shared ceiling cannot be
            # safely reserved. Fail closed instead of treating it as zero.
            raise AIBudgetExceededError(
                "AI attempt maximum cost is unknown for shared budget",
                current_cost=0.0,
                budget_limit=float(min(ceilings)),
            )
        try:
            liability_micros = self._usd_to_micros(liability_usd)
        except ValueError:
            raise AIBudgetExceededError(
                "AI attempt maximum cost is invalid for shared budget",
                current_cost=0.0,
                budget_limit=float(min(ceilings)),
            ) from None
        return AdmissionBudget(
            liability_micros=liability_micros,
            workspace_ceiling_micros=workspace_micros,
            provider_ceiling_micros=provider_micros,
            task=task_key if task_micros is not None else None,
            task_ceiling_micros=task_micros,
        )

    def _read_shared_budget_totals(
        self, task_key: str | None, provider_key: str
    ) -> dict[str, dict[str, object]] | None:
        reader = getattr(self.shared_admission, "read_budget_totals", None)
        if not callable(reader):
            return None
        try:
            totals = reader(
                workspace_id=self.workspace_id,
                provider=provider_key,
                task=task_key,
            )
        except Exception:
            return None
        if not isinstance(totals, dict):
            return None
        return totals

    @staticmethod
    def _validated_budgets(values: Mapping[str, float]) -> dict[str, float]:
        result = {}
        for name, ceiling in values.items():
            if not isinstance(name, str) or not name.strip() or isinstance(ceiling, bool):
                raise ValueError("Invalid AI budget configuration")
            try:
                amount = float(ceiling)
            except (TypeError, ValueError):
                raise ValueError("Invalid AI budget configuration") from None
            if not isfinite(amount) or amount <= 0:
                raise ValueError("Invalid AI budget configuration")
            safe_name = LLMTelemetryEngine._safe_dimension(name)
            if safe_name == "other":
                raise ValueError("Invalid AI budget configuration")
            result[safe_name] = amount
        return result

    def _check_budget(self, task: str, provider: str) -> None:
        # With shared budgets the durable ledger is authoritative: it rejects
        # unresolved uncertain/over_liability scopes on acquire, and an explicit
        # operator disposition can then unblock without restarting this process.
        shared_budget = self._shared_budget_active()
        task_key = task.casefold().strip()
        provider_key = provider.casefold().strip()
        for scope, ceiling, spent, uncertain in (
            ("task", self.task_budget_ceilings_usd.get(task_key),
             self._task_costs.get(task_key, 0.0),
             task_key in self._unknown_cost_tasks and not shared_budget),
            ("provider", self.provider_budget_ceilings_usd.get(provider_key),
             self._provider_costs.get(provider_key, 0.0),
             provider_key in self._unknown_cost_providers and not shared_budget),
        ):
            if ceiling is not None and (spent >= ceiling or uncertain):
                raise AIBudgetExceededError(f"AI {scope} budget exhausted", spent, ceiling)

    def budget_warning_triggered_for(self, *, task: str, provider: str) -> bool:
        task_key = self._safe_dimension(str(task))
        provider_key = self._safe_dimension(str(provider))
        if self._shared_budget_active():
            totals = self._read_shared_budget_totals(task_key, provider_key)
            if totals is None:
                # Fail closed: a warning gate cannot be proven untriggered.
                return True
            task_ceiling = self.task_budget_ceilings_usd.get(task_key)
            provider_ceiling = self.provider_budget_ceilings_usd.get(provider_key)
            task_totals = totals.get("task", {})
            provider_totals = totals.get("provider", {})
            if task_totals.get("blocked") or provider_totals.get("blocked"):
                return True
            task_spend = task_totals.get("committed_micros", 0) / 1_000_000
            provider_spend = provider_totals.get("committed_micros", 0) / 1_000_000
            return (
                task_ceiling is not None
                and task_spend >= task_ceiling * self.budget_warning_threshold
            ) or (
                provider_ceiling is not None
                and provider_spend >= provider_ceiling * self.budget_warning_threshold
            )
        with self._lock:
            return (
                task_key in self.task_budget_ceilings_usd
                and self._task_costs.get(task_key, 0.0)
                    >= self.task_budget_ceilings_usd[task_key] * self.budget_warning_threshold
            ) or (
                provider_key in self.provider_budget_ceilings_usd
                and self._provider_costs.get(provider_key, 0.0)
                    >= self.provider_budget_ceilings_usd[provider_key] * self.budget_warning_threshold
            )

    @contextmanager
    def acquire_slot(
        self,
        provider: str,
        task: str = "general",
        *,
        timeout_seconds: float = 5.0,
        cancellation_event: threading.Event | None = None,
        liability_usd: float | None = None,
    ) -> Generator[None, None, None]:
        """Acquire a process-local slot subject to concurrency, budget and deadline gates.

        Caller-owned observers may perform I/O or inspect this engine. Never run
        them under the accounting lock, and recheck time after they return. This
        prevents late admission; it cannot preempt a blocked synchronous observer.
        """
        p_norm = provider.casefold().strip()
        deadline = time.monotonic() + timeout_seconds
        if self.shared_admission_required and self.shared_admission is None:
            raise AISharedAdmissionUnavailableError()
        task_key = self._safe_dimension(str(task))
        provider_key = self._safe_dimension(str(provider))
        shared_budget = None
        if self.shared_admission is not None and self._has_configured_budgets():
            shared_budget = self._build_shared_budget(task_key, provider_key, liability_usd)

        def check_cancellation() -> None:
            if cancellation_event is None:
                return
            try:
                cancelled = bool(cancellation_event.is_set())
            except Exception:
                raise AIAdmissionObserverError() from None
            if cancelled:
                raise AIAdmissionCancelledError()

        acquired = False
        shared_lease: SharedAdmissionLease | None = None
        try:
            check_cancellation()
            with self._lock:
                if self.budget_ceiling_usd is not None and self._total_cost_usd >= self.budget_ceiling_usd:
                    raise AIBudgetExceededError(
                        f"AI budget ceiling (${self.budget_ceiling_usd:.2f}) reached. Task '{task}' halted.",
                        current_cost=self._total_cost_usd,
                        budget_limit=self.budget_ceiling_usd,
                    )
                self._check_budget(task, p_norm)

            while time.monotonic() < deadline:
                check_cancellation()
                with self._lock:
                    # Both the observer and lock acquisition can consume the
                    # remaining wait. Check again before changing any counters.
                    if time.monotonic() >= deadline:
                        break
                    if self.budget_ceiling_usd is not None and self._total_cost_usd >= self.budget_ceiling_usd:
                        raise AIBudgetExceededError(
                            f"AI budget ceiling (${self.budget_ceiling_usd:.2f}) reached. Task '{task}' halted.",
                            current_cost=self._total_cost_usd,
                            budget_limit=self.budget_ceiling_usd,
                        )
                    self._check_budget(task, p_norm)
                    now = time.monotonic()
                    if now - self._rate_window_started >= self.rate_window_seconds:
                        self._rate_window_started = now
                        self._global_rate_count = 0
                        self._provider_rate_counts.clear()
                    provider_rate_limit = self.provider_request_rate_limits.get(p_norm)
                    if provider_rate_limit is not None and self._provider_rate_counts.get(p_norm, 0) + self._provider_rate_reserved.get(p_norm, 0) >= provider_rate_limit:
                        raise AIRequestRateLimitError(provider, provider_rate_limit)
                    if self.global_request_rate_limit is not None and self._global_rate_count + self._global_rate_reserved >= self.global_request_rate_limit:
                        raise AIRequestRateLimitError("global", self.global_request_rate_limit)
                    provider_limit = self.provider_concurrency_limits.get(p_norm, self.global_concurrency_limit)
                    provider_active = self._active_by_provider.get(p_norm, 0)
                    if self._active_global < self.global_concurrency_limit and provider_active < provider_limit:
                        self._active_global += 1
                        self._active_by_provider[p_norm] = provider_active + 1
                        self._global_rate_reserved += 1
                        self._provider_rate_reserved[p_norm] = self._provider_rate_reserved.get(p_norm, 0) + 1
                        self._rate_reservation.provider = p_norm
                        self._rate_reservation.pending = True
                        acquired = True

                if acquired:
                    if self.shared_admission is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            acquire_kwargs = {}
                            if shared_budget is not None:
                                acquire_kwargs["budget"] = shared_budget
                            shared_lease = self.shared_admission.acquire(
                                workspace_id=self.workspace_id,
                                provider=p_norm,
                                owner_token=uuid4().hex,
                                timeout_seconds=remaining,
                                # The transport is bounded by this same call budget;
                                # grace permits orderly cleanup while crashes still expire.
                                lease_seconds=max(1.0, remaining + 5.0),
                                limits=(
                                    AdmissionLimitScope(
                                        "workspace", self.global_concurrency_limit,
                                        self.global_request_rate_limit,
                                    ),
                                    AdmissionLimitScope(
                                        "provider",
                                        self.provider_concurrency_limits.get(
                                            p_norm, self.global_concurrency_limit
                                        ),
                                        self.provider_request_rate_limits.get(p_norm),
                                    ),
                                ),
                                rate_window_seconds=self.rate_window_seconds,
                                cancellation_event=cancellation_event,
                                **acquire_kwargs,
                            )
                            self._rate_reservation.shared_lease = shared_lease
                            self._rate_reservation.shared_dispatched = False
                            self._rate_reservation.shared_settled = False
                            self._rate_reservation.shared_budget_active = shared_budget is not None
                            self._rate_reservation.shared_liability_micros = (
                                shared_budget.liability_micros if shared_budget is not None else None
                            )
                        except SharedAdmissionUnavailableError:
                            raise AISharedAdmissionUnavailableError() from None
                        except SharedAdmissionRejected as error:
                            if error.kind == "rate":
                                raise AIRequestRateLimitError(provider, error.limit) from None
                            raise AIConcurrencyLimitError(
                                "Shared provider concurrency limit reached.", provider,
                                error.current, error.limit,
                            ) from None
                        except SharedBudgetRejected as error:
                            raise AIBudgetExceededError(
                                "AI shared budget exhausted",
                                current_cost=error.committed_micros / 1_000_000,
                                budget_limit=error.ceiling_micros / 1_000_000,
                            ) from None
                        except Exception:
                            # Required shared admission can never degrade to local-only.
                            raise AISharedAdmissionUnavailableError() from None
                    # Reservation cleanup already covers observer exceptions,
                    # cancellation, deadline expiry, and the caller's body.
                    check_cancellation()
                    if time.monotonic() < deadline:
                        yield
                        return
                    break
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))

            check_cancellation()
            with self._lock:
                cur_act = self._active_by_provider.get(p_norm, 0)
                lim = self.provider_concurrency_limits.get(p_norm, self.global_concurrency_limit)
                if self._active_global >= self.global_concurrency_limit:
                    cur_act, lim = self._active_global, self.global_concurrency_limit
            raise AIConcurrencyLimitError(
                f"Admission deadline reached for provider '{provider}' ({cur_act}/{lim}).",
                provider=provider,
                current_active=cur_act,
                limit=lim,
            )
        finally:
            if acquired:
                lease_to_release = getattr(self._rate_reservation, "shared_lease", None)
                settled = getattr(self._rate_reservation, "shared_settled", False)
                if lease_to_release is not None and not settled:
                    try:
                        lease_to_release.release()
                    except Exception:
                        # A lost release is recovered by the authority's lease expiry.
                        # Do not hide a provider result or its original failure.
                        pass
                with self._lock:
                    if getattr(self._rate_reservation, "pending", False):
                        self._global_rate_reserved = max(0, self._global_rate_reserved - 1)
                        self._provider_rate_reserved[p_norm] = max(0, self._provider_rate_reserved.get(p_norm, 1) - 1)
                        self._rate_reservation.pending = False
                    self._active_global = max(0, self._active_global - 1)
                    self._active_by_provider[p_norm] = max(0, self._active_by_provider.get(p_norm, 1) - 1)
                    self._rate_reservation.shared_lease = None
                    self._rate_reservation.shared_dispatched = False
                    self._rate_reservation.shared_settled = False
                    self._rate_reservation.shared_budget_active = False
                    self._rate_reservation.shared_liability_micros = None

    def mark_request_sent(self) -> None:
        """Commit an admitted rate reservation immediately before transport dispatch."""
        if not getattr(self._rate_reservation, "pending", False):
            return
        provider = self._rate_reservation.provider
        lease = getattr(self._rate_reservation, "shared_lease", None)
        if lease is not None:
            try:
                lease.mark_dispatched()
            except Exception:
                # Never dispatch when shared rate-token commit cannot be proven.
                raise AISharedAdmissionUnavailableError() from None
        self._rate_reservation.shared_dispatched = lease is not None
        with self._lock:
            now = time.monotonic()
            if now - self._rate_window_started >= self.rate_window_seconds:
                self._rate_window_started = now
                self._global_rate_count = 0
                self._provider_rate_counts.clear()
            self._global_rate_reserved = max(0, self._global_rate_reserved - 1)
            self._provider_rate_reserved[provider] = max(0, self._provider_rate_reserved.get(provider, 1) - 1)
            self._global_rate_count += 1
            self._provider_rate_counts[provider] = self._provider_rate_counts.get(provider, 0) + 1
            self._rate_reservation.pending = False

    def record_attempt(
        self,
        *,
        task: str,
        provider: str,
        model: str,
        latency_ms: float,
        status: Literal["SUCCESS", "FAILED", "RATE_LIMITED", "FALLBACK", "BUDGET_STOP"],
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        request_sent: bool = True,
        fallback_reason: str | None = None,
        error_code: str | None = None,
        billed_cost_usd: float | None = None,
        provider_request_id: str | None = None,
    ) -> AttemptRecord:
        """Record an attempt with token, cost, and latency metrics without storing prompt PII."""
        p_tokens = (max(0, int(prompt_tokens)) if prompt_tokens is not None else None) if request_sent else 0
        c_tokens = (max(0, int(completion_tokens)) if completion_tokens is not None else None) if request_sent else 0
        tot_tokens = p_tokens + c_tokens if p_tokens is not None and c_tokens is not None else None
        cost = calculate_token_cost(model, p_tokens, c_tokens, provider=provider) if request_sent else 0.0
        usage_provenance = (
            "NOT_SENT" if not request_sent else "PROVIDER_REPORTED" if p_tokens is not None and c_tokens is not None
            else "UNAVAILABLE" if p_tokens is None and c_tokens is None else "PARTIAL"
        )
        cost_provenance = (
            "NOT_SENT" if not request_sent else "UNAVAILABLE" if cost is None else
            "LOCAL_ZERO" if provider.casefold().strip() in {"ollama", "local"}
            else "PRICE_TABLE_ESTIMATE"
        )
        if not request_sent:
            billed_cost: float | None = 0.0
            billed_provenance = "NOT_SENT"
        elif (
            not isinstance(billed_cost_usd, bool)
            and isinstance(billed_cost_usd, (int, float))
            and isfinite(float(billed_cost_usd))
            and 0.0 <= float(billed_cost_usd) <= _MAX_REPORTED_BILLED_COST_USD
        ):
            billed_cost = round(float(billed_cost_usd), 6)
            billed_provenance = "PROVIDER_REPORTED_USAGE_COST"
        else:
            # An estimate is never promoted to a provider-billed amount.
            billed_cost = None
            billed_provenance = "UNAVAILABLE"
        resolved_fallback = (
            fallback_reason if fallback_reason is not None
            else _ATTEMPT_FALLBACK_REASON.get()
        )

        record: AttemptRecord = {
            "attempt_id": "",
            "task": self._safe_dimension(str(task)),
            "provider": self._safe_dimension(str(provider)),
            "model": self._safe_model(model),
            "latency_ms": round(max(0.0, float(latency_ms)), 2),
            "status": status,
            "prompt_tokens": p_tokens,
            "completion_tokens": c_tokens,
            "total_tokens": tot_tokens,
            "estimated_cost": cost,
            "usage_provenance": usage_provenance,
            "cost_provenance": cost_provenance,
            "actual_billed_cost_usd": billed_cost,
            "actual_billed_cost_provenance": billed_provenance,
            "provider_request_id": self._safe_request_id(provider_request_id),
            "budget_settlement_status": "NOT_APPLICABLE",
            "reserved_liability_usd": None,
            "request_sent": request_sent,
            "fallback_reason": self._safe_attempt_code(resolved_fallback),
            "error_code": self._safe_attempt_code(error_code),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        }

        with self._lock:
            record["attempt_id"] = f"att-{len(self._attempts) + 1}-{int(time.time() * 1000)}"
            self._attempts.append(record)
            self._total_cost_usd = round(self._total_cost_usd + (cost or 0.0), 6)
            task_key = record["task"]
            provider_key = record["provider"]
            if cost is None and request_sent:
                self._unknown_cost_tasks.add(task_key)
                self._unknown_cost_providers.add(provider_key)
            elif cost is not None:
                self._task_costs[task_key] = round(self._task_costs.get(task_key, 0.0) + cost, 6)
                self._provider_costs[provider_key] = round(self._provider_costs.get(provider_key, 0.0) + cost, 6)

        self._settle_shared_budget_record(record, cost, request_sent)

        # Call-scoped receipt listeners are isolated from aggregate engine state.
        from services.ai.usage_receipt import capture_attempt
        capture_attempt(record)

        try:
            self._emit_budget_warnings(record["task"], record["provider"])
        except Exception:
            # Warning delivery is advisory and must not replace the provider result.
            pass

        return record

    def _settle_shared_budget_record(
        self, record: AttemptRecord, estimated_cost: float | None, request_sent: bool
    ) -> None:
        lease = getattr(self._rate_reservation, "shared_lease", None)
        budget_active = getattr(self._rate_reservation, "shared_budget_active", False)
        liability_micros = getattr(self._rate_reservation, "shared_liability_micros", None)
        if not budget_active or lease is None or type(liability_micros) is not int:
            record["budget_settlement_status"] = "NOT_APPLICABLE"
            record["reserved_liability_usd"] = None
            return
        record["reserved_liability_usd"] = round(liability_micros / 1_000_000, 6)
        if not getattr(self._rate_reservation, "shared_dispatched", False):
            record["budget_settlement_status"] = "REFUNDED"
            return
        if not request_sent:
            record["budget_settlement_status"] = "UNCERTAIN"
            self._emit_settlement_warning(
                "AI_BUDGET_UNCERTAIN", record, None, liability_micros)
            return
        if getattr(self._rate_reservation, "shared_settled", False):
            return
        billed = record.get("actual_billed_cost_usd")
        amount = billed if billed is not None else estimated_cost
        if amount is None:
            # Unknown cost keeps the dispatched liability held and blocks the
            # affected budget scope as uncertain; never treat it as zero.
            record["budget_settlement_status"] = "UNCERTAIN"
            self._emit_settlement_warning(
                "AI_BUDGET_UNCERTAIN", record, None, liability_micros)
            return
        try:
            micros = max(0, round(float(amount) * 1_000_000))
        except Exception:
            record["budget_settlement_status"] = "UNCERTAIN"
            self._emit_settlement_warning(
                "AI_BUDGET_UNCERTAIN", record, None, liability_micros)
            return
        over_liability = micros > liability_micros
        if micros > MAX_BUDGET_MICROS:
            # Not representable in the ledger; release marks the scope
            # uncertain and the observed amount remains on the attempt record.
            record["budget_settlement_status"] = "OVER_LIABILITY"
            self._emit_settlement_warning(
                "AI_BUDGET_OVER_LIABILITY", record, micros, liability_micros)
            return
        try:
            lease.settle(micros)
            self._rate_reservation.shared_settled = True
        except Exception:
            # A failed settlement leaves the ledger liability held; fail closed.
            record["budget_settlement_status"] = "UNCERTAIN"
            self._emit_settlement_warning(
                "AI_BUDGET_UNCERTAIN", record, micros, liability_micros)
            return
        if over_liability:
            record["budget_settlement_status"] = "OVER_LIABILITY"
            self._emit_settlement_warning(
                "AI_BUDGET_OVER_LIABILITY", record, micros, liability_micros)
        else:
            record["budget_settlement_status"] = "SETTLED"

    def _emit_settlement_warning(
        self,
        event_name: str,
        record: AttemptRecord,
        observed_micros: int | None,
        liability_micros: int,
    ) -> None:
        event: dict[str, object] = {
            "event": event_name,
            "scope": "attempt",
            "task": record["task"],
            "provider": record["provider"],
            "reserved_liability_usd": round(liability_micros / 1_000_000, 6),
        }
        if observed_micros is not None:
            event["observed_cost_usd"] = round(observed_micros / 1_000_000, 6)
        listener = self.budget_warning_listener
        if listener is not None:
            try:
                listener(event)
            except Exception:
                pass
        elif observed_micros is not None:
            _LOGGER.warning(
                "%s task=%s provider=%s observed_cost_usd=%.6f reserved_liability_usd=%.6f",
                event_name, record["task"], record["provider"],
                observed_micros / 1_000_000, liability_micros / 1_000_000,
            )
        else:
            _LOGGER.warning(
                "%s task=%s provider=%s reserved_liability_usd=%.6f",
                event_name, record["task"], record["provider"],
                liability_micros / 1_000_000,
            )

    def reconcile_provider_invoices(
        self,
        invoices: Iterable[Mapping[str, object]],
        *,
        tolerance_usd: float = 0.000001,
    ) -> ProviderInvoiceReconciliationSummary:
        """Reconcile synthetic/provider invoices against recorded attempt usage.

        Reports US dollars only and does not mutate attempt costs or budget
        spend: USD invoice totals remain invoice-scope provenance, charges billed
        in another currency (including tax and credits) are marked NOT_CONVERTED
        and excluded from USD totals, and unresolved usage comparisons fail closed
        instead of guessing exchange or allocation rules.
        """
        with self._lock:
            attempts = list(self._attempts)
        from services.ai.usage_receipt import reconcile_provider_invoices
        return reconcile_provider_invoices(
            list(invoices), attempts, tolerance_usd=tolerance_usd
        )

    def _emit_budget_warnings(self, task_key: str, provider_key: str) -> None:
        threshold = self.budget_warning_threshold
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not isfinite(float(threshold))
            or not 0 < float(threshold) < 1
        ):
            return
        scopes: list[tuple[str, float]] = []
        if self.budget_ceiling_usd is not None:
            scopes.append(("workspace", self.budget_ceiling_usd))
        if task_key in self.task_budget_ceilings_usd:
            scopes.append(("task", self.task_budget_ceilings_usd[task_key]))
        if provider_key in self.provider_budget_ceilings_usd:
            scopes.append(("provider", self.provider_budget_ceilings_usd[provider_key]))
        if not scopes:
            return
        blocked_scopes: dict[str, bool] = {}
        if self._shared_budget_active():
            totals = self._read_shared_budget_totals(task_key, provider_key)
            if totals is None:
                return
            spends: dict[str, float] = {}
            for scope, _ceiling in scopes:
                scope_totals = totals.get(scope, {})
                spends[scope] = scope_totals.get("committed_micros", 0) / 1_000_000
                blocked_scopes[scope] = bool(scope_totals.get("blocked"))
        else:
            with self._lock:
                spends = {
                    "workspace": self._total_cost_usd,
                    "task": self._task_costs.get(task_key, 0.0),
                    "provider": self._provider_costs.get(provider_key, 0.0),
                }
        for scope, ceiling in scopes:
            spend = spends.get(scope, 0.0)
            blocked = blocked_scopes.get(scope, False)
            if not blocked and spend < ceiling * threshold:
                continue
            marker = (
                scope,
                task_key if scope == "task" else "",
                provider_key if scope == "provider" else "",
            )
            with self._lock:
                if marker in self._warned_scopes:
                    continue
                self._warned_scopes.add(marker)
            event = {
                "event": "AI_BUDGET_WARNING",
                "scope": scope,
                "task": task_key,
                "provider": provider_key,
                "spend_usd": round(spend, 6),
                "ceiling_usd": round(ceiling, 6),
                "warning_threshold_ratio": round(float(threshold), 6),
                "blocked": blocked,
            }
            listener = self.budget_warning_listener
            if listener is not None:
                try:
                    listener(event)
                except Exception:
                    pass
            else:
                _LOGGER.warning(
                    "AI_BUDGET_WARNING scope=%s task=%s provider=%s spend_usd=%.6f ceiling_usd=%.6f",
                    scope, task_key, provider_key, spend, ceiling,
                )

    def get_summary(self) -> AggregateTelemetryReport:
        """Generate privacy-preserving aggregate telemetry report."""
        with self._lock:
            attempts = list(self._attempts)
            active_glob = self._active_global
            active_by_p = dict(self._active_by_provider)
            total_cost = self._total_cost_usd
            task_costs = dict(self._task_costs)
            provider_costs = dict(self._provider_costs)
            unknown_tasks = set(self._unknown_cost_tasks)
            unknown_providers = set(self._unknown_cost_providers)

        total_calls = len(attempts)
        successful = sum(1 for a in attempts if a["status"] == "SUCCESS")
        failed = sum(1 for a in attempts if a["status"] in ("FAILED", "RATE_LIMITED", "BUDGET_STOP"))
        tot_prompt = sum(a["prompt_tokens"] or 0 for a in attempts)
        tot_comp = sum(a["completion_tokens"] or 0 for a in attempts)
        unknown_usage = sum(a["usage_provenance"] not in ("PROVIDER_REPORTED", "NOT_SENT") for a in attempts)
        unknown_cost = sum(a["estimated_cost"] is None for a in attempts)
        tot_tokens = tot_prompt + tot_comp
        sent_attempts = [a for a in attempts if a["request_sent"]]
        if not sent_attempts:
            billed_total = None
            billed_provenance = "NO_RECORDED_PROVIDER_ATTEMPT"
        elif all(a.get("actual_billed_cost_usd") is not None for a in sent_attempts):
            billed_total = round(
                sum(float(a["actual_billed_cost_usd"]) for a in sent_attempts), 6
            )
            billed_provenance = "PROVIDER_REPORTED_USAGE_COST"
        else:
            billed_total = None
            billed_provenance = "UNAVAILABLE"

        warning_triggered = False
        remaining_budget = None
        if self.budget_ceiling_usd is not None:
            budget_spend = total_cost
            if self._shared_budget_active():
                totals = self._read_shared_budget_totals(None, "general")
                if totals is None:
                    warning_triggered = True
                    budget_spend = None
                else:
                    workspace_totals = totals.get("workspace", {})
                    budget_spend = workspace_totals.get("committed_micros", 0) / 1_000_000
                    if workspace_totals.get("blocked"):
                        warning_triggered = True
            if budget_spend is not None:
                remaining_budget = max(0.0, self.budget_ceiling_usd - budget_spend)
                if budget_spend >= (self.budget_ceiling_usd * self.budget_warning_threshold):
                    warning_triggered = True

        # Group by provider
        by_provider: dict[str, ProviderTelemetryReport] = {}
        for a in attempts:
            p = a["provider"]
            if p not in by_provider:
                lim = self.provider_concurrency_limits.get(p.casefold(), self.global_concurrency_limit)
                by_provider[p] = {
                    "provider": p,
                    "active_concurrency": active_by_p.get(p.casefold(), 0),
                    "concurrency_limit": lim,
                    "total_calls": 0,
                    "total_tokens": 0,
                    "total_cost_usd": 0.0,
                    "unknown_usage_calls": 0,
                    "unknown_cost_calls": 0,
                    "error_rate": 0.0,
                    "budget_ceiling_usd": self.provider_budget_ceilings_usd.get(p),
                    "budget_spend_usd": provider_costs.get(p, 0.0),
                    "budget_warning_triggered": self._warning_for(provider_costs.get(p, 0.0), self.provider_budget_ceilings_usd.get(p)),
                    "budget_cost_status": "UNKNOWN" if p in unknown_providers else "KNOWN",
                }
            rep = by_provider[p]
            rep["total_calls"] += 1
            rep["total_tokens"] += (a["prompt_tokens"] or 0) + (a["completion_tokens"] or 0)
            rep["total_cost_usd"] = round(rep["total_cost_usd"] + (a["estimated_cost"] or 0.0), 6)
            rep["unknown_usage_calls"] += a["usage_provenance"] not in ("PROVIDER_REPORTED", "NOT_SENT")
            rep["unknown_cost_calls"] += a["estimated_cost"] is None

        for p, rep in by_provider.items():
            p_attempts = [a for a in attempts if a["provider"] == p]
            p_failed = sum(1 for a in p_attempts if a["status"] != "SUCCESS")
            rep["error_rate"] = round(p_failed / len(p_attempts), 3) if p_attempts else 0.0
        for p, ceiling in self.provider_budget_ceilings_usd.items():
            if p not in by_provider:
                by_provider[p] = {
                    "provider": p, "active_concurrency": active_by_p.get(p, 0),
                    "concurrency_limit": self.provider_concurrency_limits.get(p, self.global_concurrency_limit),
                    "total_calls": 0, "total_tokens": 0, "total_cost_usd": 0.0,
                    "unknown_usage_calls": 0, "unknown_cost_calls": 0, "error_rate": 0.0,
                    "budget_ceiling_usd": ceiling, "budget_spend_usd": provider_costs.get(p, 0.0),
                    "budget_warning_triggered": self._warning_for(provider_costs.get(p, 0.0), ceiling),
                    "budget_cost_status": "UNKNOWN" if p in unknown_providers else "KNOWN",
                }

        # Group by task
        by_task: dict[str, TaskUsageSummary] = {}
        for a in attempts:
            t = a["task"]
            if t not in by_task:
                by_task[t] = {
                    "total_calls": 0,
                    "successful_calls": 0,
                    "failed_calls": 0,
                    "total_prompt_tokens": 0,
                    "total_completion_tokens": 0,
                    "total_tokens": 0,
                    "total_cost_usd": 0.0,
                    "unknown_usage_calls": 0,
                    "unknown_cost_calls": 0,
                    "avg_latency_ms": 0.0,
                    "budget_ceiling_usd": self.task_budget_ceilings_usd.get(t),
                    "budget_spend_usd": task_costs.get(t, 0.0),
                    "budget_warning_triggered": self._warning_for(task_costs.get(t, 0.0), self.task_budget_ceilings_usd.get(t)),
                    "budget_cost_status": "UNKNOWN" if t in unknown_tasks else "KNOWN",
                }
            ts = by_task[t]
            ts["total_calls"] += 1
            if a["status"] == "SUCCESS":
                ts["successful_calls"] += 1
            else:
                ts["failed_calls"] += 1
            ts["total_prompt_tokens"] += a["prompt_tokens"] or 0
            ts["total_completion_tokens"] += a["completion_tokens"] or 0
            ts["total_tokens"] += (a["prompt_tokens"] or 0) + (a["completion_tokens"] or 0)
            ts["total_cost_usd"] = round(ts["total_cost_usd"] + (a["estimated_cost"] or 0.0), 6)
            ts["unknown_usage_calls"] += a["usage_provenance"] not in ("PROVIDER_REPORTED", "NOT_SENT")
            ts["unknown_cost_calls"] += a["estimated_cost"] is None

        for t, ts in by_task.items():
            t_attempts = [a for a in attempts if a["task"] == t]
            ts["avg_latency_ms"] = (
                round(sum(a["latency_ms"] for a in t_attempts) / len(t_attempts), 1)
                if t_attempts
                else 0.0
            )
        for t, ceiling in self.task_budget_ceilings_usd.items():
            if t not in by_task:
                by_task[t] = {
                    "total_calls": 0, "successful_calls": 0, "failed_calls": 0,
                    "total_prompt_tokens": 0, "total_completion_tokens": 0, "total_tokens": 0,
                    "total_cost_usd": 0.0, "unknown_usage_calls": 0, "unknown_cost_calls": 0,
                    "avg_latency_ms": 0.0, "budget_ceiling_usd": ceiling,
                    "budget_spend_usd": task_costs.get(t, 0.0),
                    "budget_warning_triggered": self._warning_for(task_costs.get(t, 0.0), ceiling),
                    "budget_cost_status": "UNKNOWN" if t in unknown_tasks else "KNOWN",
                }

        if self._shared_budget_active():
            for p, rep in by_provider.items():
                ceiling = self.provider_budget_ceilings_usd.get(p)
                if ceiling is None:
                    continue
                totals = self._read_shared_budget_totals(None, p)
                if totals is None:
                    rep["budget_warning_triggered"] = True
                    rep["budget_cost_status"] = "UNKNOWN"
                    continue
                provider_totals = totals.get("provider", {})
                spend = provider_totals.get("committed_micros", 0) / 1_000_000
                blocked = bool(provider_totals.get("blocked"))
                rep["budget_spend_usd"] = round(spend, 6)
                rep["budget_warning_triggered"] = blocked or self._warning_for(spend, ceiling)
                if blocked:
                    rep["budget_cost_status"] = "UNKNOWN"
            for t, ts in by_task.items():
                ceiling = self.task_budget_ceilings_usd.get(t)
                if ceiling is None:
                    continue
                totals = self._read_shared_budget_totals(t, "general")
                if totals is None:
                    ts["budget_warning_triggered"] = True
                    ts["budget_cost_status"] = "UNKNOWN"
                    continue
                task_totals = totals.get("task", {})
                spend = task_totals.get("committed_micros", 0) / 1_000_000
                blocked = bool(task_totals.get("blocked"))
                ts["budget_spend_usd"] = round(spend, 6)
                ts["budget_warning_triggered"] = blocked or self._warning_for(spend, ceiling)
                if blocked:
                    ts["budget_cost_status"] = "UNKNOWN"

        return {
            "total_calls": total_calls,
            "successful_calls": successful,
            "failed_calls": failed,
            "active_concurrency": active_glob,
            "global_concurrency_limit": self.global_concurrency_limit,
            "total_prompt_tokens": tot_prompt,
            "total_completion_tokens": tot_comp,
            "total_tokens": tot_tokens,
            "total_cost_usd": round(total_cost, 6),
            "actual_billed_cost_usd": billed_total,
            "actual_billed_cost_provenance": billed_provenance,
            "unknown_usage_calls": unknown_usage,
            "unknown_cost_calls": unknown_cost,
            "budget_ceiling_usd": self.budget_ceiling_usd,
            "budget_remaining_usd": round(remaining_budget, 4) if remaining_budget is not None else None,
            "budget_warning_triggered": warning_triggered,
            "by_provider": by_provider,
            "by_task": by_task,
            "recent_attempts": attempts[-20:],
        }

    def _warning_for(self, spend: float, ceiling: float | None) -> bool:
        return ceiling is not None and spend >= ceiling * self.budget_warning_threshold

    def _project_budget_gate_entries(
        self,
        *,
        key_name: Literal["task", "provider"],
        allowed_names: Iterable[str],
        ceilings: Mapping[str, float],
        threshold: float,
    ) -> list[dict[str, object]]:
        entries: list[dict[str, object]] = []
        seen: set[str] = set()
        for raw_name in allowed_names:
            if raw_name in seen:
                continue
            seen.add(raw_name)
            ceiling = ceilings.get(raw_name)
            if isinstance(ceiling, bool) or not isinstance(ceiling, (int, float)):
                continue
            if not isfinite(ceiling) or ceiling <= 0:
                continue
            ceiling_usd = float(ceiling)
            warning_gate = round(ceiling_usd * threshold, 6)
            if warning_gate <= 0:
                warning_gate = ceiling_usd * threshold
            entries.append({
                key_name: raw_name,
                "ceiling_usd": ceiling_usd,
                "warning_gate_usd": warning_gate,
            })
        return entries

    def get_budget_gates(
        self,
        *,
        allowed_tasks: Iterable[str] | None = None,
        allowed_providers: Iterable[str] | None = None,
    ) -> dict[str, object]:
        """Project fixed canonical task/provider ceilings and warning gates without live spend or warning bits."""
        if allowed_tasks is None:
            from services.ai.tasks import AI_TASKS
            allowed_tasks = AI_TASKS
        if allowed_providers is None:
            from services.ai.providers import SUPPORTED_PROVIDER_NAMES
            allowed_providers = tuple(
                name for name in SUPPORTED_PROVIDER_NAMES if name not in {"disabled", "azure"}
            )

        shared_enabled = bool(self.shared_admission is not None or self.shared_admission_required)
        raw_threshold = self.budget_warning_threshold
        if (
            isinstance(raw_threshold, bool)
            or not isinstance(raw_threshold, (int, float))
            or not isfinite(raw_threshold)
            or not (0 < float(raw_threshold) < 1)
        ):
            return {
                "status": "UNAVAILABLE",
                "warning_threshold_ratio": None,
                "enforcement_scope": "UNAVAILABLE",
                "shared_admission_enabled": shared_enabled,
                "task_ceilings": [],
                "provider_ceilings": [],
            }

        threshold = float(raw_threshold)
        has_local_budgets = bool(
            self.budget_ceiling_usd is not None
            or self.task_budget_ceilings_usd
            or self.provider_budget_ceilings_usd
        )
        if shared_enabled and has_local_budgets:
            enforcement_scope = (
                "SHARED_ADMISSION_LEDGER_BUDGETS"
                if self._shared_budget_read_supported()
                else "SHARED_ADMISSION_BLOCKS_LOCAL_BUDGETS"
            )
        elif shared_enabled:
            enforcement_scope = "SHARED_CONCURRENCY_AND_RATE_ONLY"
        else:
            enforcement_scope = "PROCESS_LOCAL_ONLY"

        return {
            "status": "AVAILABLE",
            "warning_threshold_ratio": round(threshold, 6),
            "enforcement_scope": enforcement_scope,
            "shared_admission_enabled": shared_enabled,
            "task_ceilings": self._project_budget_gate_entries(
                key_name="task",
                allowed_names=allowed_tasks,
                ceilings=self.task_budget_ceilings_usd,
                threshold=threshold,
            ),
            "provider_ceilings": self._project_budget_gate_entries(
                key_name="provider",
                allowed_names=allowed_providers,
                ceilings=self.provider_budget_ceilings_usd,
                threshold=threshold,
            ),
        }


# Global default telemetry engine instance
_DEFAULT_ENGINE: LLMTelemetryEngine | None = None
_DEFAULT_ENGINE_LOCK = threading.Lock()


def _optional_positive_int(name: str) -> int | None:
    raw = __import__("os").environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"Invalid AI telemetry setting: {name}") from None
    if value < 1:
        raise ValueError(f"Invalid AI telemetry setting: {name}")
    return value


def _budget_settings(name: str) -> dict[str, float]:
    import json
    import os
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError
        return LLMTelemetryEngine._validated_budgets(value)
    except (ValueError, TypeError):
        raise ValueError(f"Invalid AI telemetry setting: {name}") from None


def _validate_shared_admission_database_url(url: str) -> None:
    """Accept only durable database bindings supported by shared admission."""
    from services.ai.shared_admission_store import validate_shared_admission_database_url
    validate_shared_admission_database_url(url)


def _shared_admission_enabled() -> bool:
    raw = os.environ.get("MJOBS_AI_SHARED_ADMISSION_REQUIRED")
    if raw is None:
        return False
    normalized = raw.strip().casefold()
    if normalized in {"0", "false"}:
        return False
    if normalized in {"1", "true"}:
        return True
    raise ValueError("Invalid AI telemetry setting: MJOBS_AI_SHARED_ADMISSION_REQUIRED")


def _default_shared_admission():
    """Build the explicit required authority without opening its database."""
    from packages.persistence.store import Store
    from services.ai.shared_admission_store import SQLAlchemySharedAdmissionAuthority

    database_url = os.environ.get("MJOBS_DATABASE_URL")
    if not database_url or not database_url.strip():
        raise ValueError("Shared AI admission requires MJOBS_DATABASE_URL")
    _validate_shared_admission_database_url(database_url)
    store = Store(database_url)
    return SQLAlchemySharedAdmissionAuthority(store.engine)


def _optional_provider_int_map(name: str) -> dict[str, int]:
    import json
    import os
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError
        result: dict[str, int] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError
            if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                raise ValueError
            result[key.casefold().strip()] = item
        return result
    except (ValueError, TypeError):
        raise ValueError(f"Invalid AI telemetry setting: {name}") from None


def get_default_telemetry_engine() -> LLMTelemetryEngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        with _DEFAULT_ENGINE_LOCK:
            if _DEFAULT_ENGINE is None:
                global_concurrency = _optional_positive_int("MJOBS_AI_CONCURRENCY_GLOBAL")
                provider_concurrency = _optional_provider_int_map(
                    "MJOBS_AI_PROVIDER_CONCURRENCY_LIMITS"
                )
                provider_limits = {}
                for env_name, provider_name in (
                    ("MJOBS_AI_RATE_LIMIT_OLLAMA", "ollama"),
                    ("MJOBS_AI_RATE_LIMIT_OPENAI", "openai"),
                    ("MJOBS_AI_RATE_LIMIT_LOCAL", "local"),
                    ("MJOBS_AI_RATE_LIMIT_OPENAI_COMPATIBLE", "openai-compatible"),
                    ("MJOBS_AI_RATE_LIMIT_AZURE_OPENAI", "azure-openai"),
                ):
                    limit = _optional_positive_int(env_name)
                    if limit is not None:
                        provider_limits[provider_name] = limit
                raw_window = os.environ.get("MJOBS_AI_RATE_WINDOW_SECONDS", "60")
                try:
                    window = float(raw_window)
                except ValueError:
                    raise ValueError("Invalid AI telemetry setting: MJOBS_AI_RATE_WINDOW_SECONDS") from None
                if not isfinite(window) or window <= 0:
                    raise ValueError("Invalid AI telemetry setting: MJOBS_AI_RATE_WINDOW_SECONDS")
                raw_warning = os.environ.get("MJOBS_AI_BUDGET_WARNING_THRESHOLD", "0.8")
                try:
                    warning = float(raw_warning)
                except ValueError:
                    raise ValueError("Invalid AI telemetry setting: MJOBS_AI_BUDGET_WARNING_THRESHOLD") from None
                if not isfinite(warning) or not 0 < warning < 1:
                    raise ValueError("Invalid AI telemetry setting: MJOBS_AI_BUDGET_WARNING_THRESHOLD")
                shared_admission = None
                shared_required = _shared_admission_enabled()
                if shared_required:
                    shared_admission = _default_shared_admission()
                _DEFAULT_ENGINE = LLMTelemetryEngine(
                    global_concurrency_limit=global_concurrency if global_concurrency is not None else 8,
                    provider_concurrency_limits=provider_concurrency,
                    budget_ceiling_usd=None,
                    global_request_rate_limit=_optional_positive_int("MJOBS_AI_RATE_LIMIT_GLOBAL"),
                    provider_request_rate_limits=provider_limits,
                    rate_window_seconds=window,
                    task_budget_ceilings_usd=_budget_settings("MJOBS_AI_TASK_BUDGETS_USD"),
                    provider_budget_ceilings_usd=_budget_settings("MJOBS_AI_PROVIDER_BUDGETS_USD"),
                    budget_warning_threshold=warning,
                    shared_admission=shared_admission,
                    shared_admission_required=shared_required,
                )
    return _DEFAULT_ENGINE


def _reset_default_engine_after_fork() -> None:
    """Discard inherited telemetry state and detach an inherited DB pool in RQ children."""
    global _DEFAULT_ENGINE, _DEFAULT_ENGINE_LOCK
    inherited = _DEFAULT_ENGINE
    _DEFAULT_ENGINE = None
    _DEFAULT_ENGINE_LOCK = threading.Lock()
    if inherited is not None and inherited.shared_admission is not None:
        engine = getattr(inherited.shared_admission, "engine", None)
        if engine is not None:
            try:
                engine.dispose(close=False)
            except Exception:
                # The child's next explicit setup remains fail-closed.
                pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_default_engine_after_fork)
