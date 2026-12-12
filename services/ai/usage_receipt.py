"""Request-scoped, sanitized provider usage receipt capture."""
from contextlib import contextmanager
from contextvars import ContextVar
import re


_CURRENT = ContextVar("mjobs_ai_usage_receipt", default=None)
_DIMENSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}\Z")
_MAX_ATTEMPTS = 16


def _dimension(value):
    if not isinstance(value, str) or not _DIMENSION.fullmatch(value):
        return "unknown"
    return value[:128]


@contextmanager
def capture_usage_receipt():
    """Capture only fixed provider metadata for calls made in this context."""
    attempts = []
    token = _CURRENT.set(attempts)
    try:
        yield attempts
    finally:
        _CURRENT.reset(token)


def capture_attempt(record):
    attempts = _CURRENT.get()
    if attempts is None or len(attempts) >= _MAX_ATTEMPTS:
        return
    attempts.append({
        "provider": _dimension(record.get("provider")),
        "model": _dimension(record.get("model")),
        "status": record.get("status") if record.get("status") in {
            "SUCCESS", "FAILED", "RATE_LIMITED", "FALLBACK", "BUDGET_STOP"
        } else "FAILED",
        "fallback": isinstance(record.get("fallback_reason"), str) and bool(record.get("fallback_reason")),
        "request_sent": record.get("request_sent") is True,
        "prompt_tokens": _nonnegative_int(record.get("prompt_tokens")),
        "completion_tokens": _nonnegative_int(record.get("completion_tokens")),
        "estimated_cost_usd": _finite_nonnegative(record.get("estimated_cost")),
        "cost_provenance": record.get("cost_provenance") if record.get("cost_provenance") in {
            "PRICE_TABLE_ESTIMATE", "LOCAL_ZERO", "UNAVAILABLE", "NOT_SENT"
        } else "UNAVAILABLE",
        "latency_ms": _finite_nonnegative(record.get("latency_ms")) or 0.0,
    })


def _nonnegative_int(value):
    return value if type(value) is int and value >= 0 else None


def _finite_nonnegative(value):
    import math
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def project_usage_receipts(candidate_states):
    """Return a bounded aggregate; unknown values remain explicitly incomplete."""
    attempts = []
    for state in candidate_states.values():
        receipt = state.get("usage_receipt") if isinstance(state, dict) else None
        if isinstance(receipt, list):
            attempts.extend(receipt[:_MAX_ATTEMPTS])
    attempts = attempts[:75 * _MAX_ATTEMPTS]
    sent = [row for row in attempts if row.get("request_sent") is True]
    prompt_values = [row.get("prompt_tokens") for row in sent]
    completion_values = [row.get("completion_tokens") for row in sent]
    cost_values = [row.get("estimated_cost_usd") for row in sent]
    cost_known = all(value is not None for value in cost_values)
    tokens_known = bool(sent) and all(p is not None and c is not None for p, c in zip(prompt_values, completion_values))
    return {
        "coverage": "COMPLETED_EVALUATION_ATTEMPTS_ONLY",
        "uncertain_calls_included": False,
        "attempt_count": len(attempts),
        "sent_attempt_count": len(sent),
        "fallback_attempt_count": sum(row.get("fallback") is True for row in sent),
        "prompt_tokens": sum(prompt_values) if tokens_known else None,
        "completion_tokens": sum(completion_values) if tokens_known else None,
        "token_provenance": "COMPLETE" if tokens_known else "NOT_SENT" if not sent else "INCOMPLETE",
        "estimated_cost_usd": round(sum(cost_values), 6) if cost_known and sent else None,
        "cost_provenance": "COMPLETE" if cost_known and sent else "NOT_SENT" if not sent else "INCOMPLETE",
        "providers": sorted({row["provider"] for row in sent})[:8],
        "models": sorted({row["model"] for row in sent})[:8],
        "latency_ms": round(sum(row["latency_ms"] for row in attempts), 2),
    }
