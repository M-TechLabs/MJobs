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
        "actual_billed_cost_usd": _finite_nonnegative(record.get("actual_billed_cost_usd")),
        "actual_billed_cost_provenance": record.get("actual_billed_cost_provenance") if record.get("actual_billed_cost_provenance") in {
            "PROVIDER_REPORTED_USAGE_COST", "UNAVAILABLE", "NOT_SENT"
        } else "UNAVAILABLE",
        "provider_request_id": _optional_id(record.get("provider_request_id")),
        "latency_ms": _finite_nonnegative(record.get("latency_ms")) or 0.0,
    })


def _nonnegative_int(value):
    return value if type(value) is int and value >= 0 else None


def _finite_nonnegative(value):
    import math
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _optional_id(value):
    if not isinstance(value, str) or not value:
        return None
    return value if _DIMENSION.fullmatch(value) else None


def combine_cost_bases(bases):
    """Merge estimate bases. Any unknown part makes the whole basis unknown."""
    present = set(bases) - {"NO_RECORDED_PROVIDER_ATTEMPT"}
    if not present:
        return "NO_RECORDED_PROVIDER_ATTEMPT"
    if "UNAVAILABLE" in present:
        return "UNAVAILABLE"
    return present.pop() if len(present) == 1 else "MIXED_PRICE_TABLE_AND_LOCAL_ZERO"


def cost_provenance_fields(basis, *, actual_billed_cost_usd=None,
                           actual_billed_cost_provenance=None):
    """Keep estimated cost basis separate from provider-billed cost provenance."""
    if actual_billed_cost_provenance is None:
        actual_billed_cost_usd = None
        actual_billed_cost_provenance = (
            basis if basis == "NO_RECORDED_PROVIDER_ATTEMPT" else "UNAVAILABLE"
        )
    return {
        "estimated_cost_basis": basis,
        "actual_billed_cost_usd": actual_billed_cost_usd,
        "actual_billed_cost_provenance": actual_billed_cost_provenance,
    }


def billed_cost_fields(sent_attempts, *, unrecorded=False):
    """Sum only verified provider-billed costs; any unknown part stays unavailable."""
    if unrecorded or not sent_attempts:
        return {
            "actual_billed_cost_usd": None,
            "actual_billed_cost_provenance": (
                "UNAVAILABLE" if unrecorded else "NO_RECORDED_PROVIDER_ATTEMPT"
            ),
        }
    values = []
    for row in sent_attempts:
        value = _finite_nonnegative(row.get("actual_billed_cost_usd"))
        if value is None or row.get("actual_billed_cost_provenance") != "PROVIDER_REPORTED_USAGE_COST":
            return {
                "actual_billed_cost_usd": None,
                "actual_billed_cost_provenance": "UNAVAILABLE",
            }
        values.append(value)
    return {
        "actual_billed_cost_usd": round(sum(values), 6),
        "actual_billed_cost_provenance": "PROVIDER_REPORTED_USAGE_COST",
    }


def combine_billed_costs(projected_rows):
    """Combine per-run billed costs; incomplete or unrecorded runs make the total unknown."""
    rows = list(projected_rows)
    unrecorded = any(row.get("unrecorded_calls") for row in rows)
    sent_rows = [row for row in rows if row.get("sent_attempt_count", 0) > 0]
    if unrecorded or not sent_rows:
        return {
            "actual_billed_cost_usd": None,
            "actual_billed_cost_provenance": (
                "UNAVAILABLE" if unrecorded else "NO_RECORDED_PROVIDER_ATTEMPT"
            ),
        }
    values = []
    for row in sent_rows:
        value = _finite_nonnegative(row.get("actual_billed_cost_usd"))
        if value is None or row.get("actual_billed_cost_provenance") != "PROVIDER_REPORTED_USAGE_COST":
            return {
                "actual_billed_cost_usd": None,
                "actual_billed_cost_provenance": "UNAVAILABLE",
            }
        values.append(value)
    return {
        "actual_billed_cost_usd": round(sum(values), 6),
        "actual_billed_cost_provenance": "PROVIDER_REPORTED_USAGE_COST",
    }


def _attempt_cost_basis(row):
    basis = row.get("cost_provenance")
    if row.get("estimated_cost_usd") is None or basis not in {"PRICE_TABLE_ESTIMATE", "LOCAL_ZERO"}:
        return "UNAVAILABLE"
    return basis


def project_usage_receipts(candidate_states):
    """Return a bounded aggregate; unknown values remain explicitly incomplete."""
    attempts = []
    # None means the run has no durable batch at all; {} means no candidates.
    unrecorded = candidate_states is None
    for state in (candidate_states or {}).values():
        receipt = state.get("usage_receipt") if isinstance(state, dict) else None
        # A started or completed call without a receipt is unknown, not absent.
        if isinstance(state, dict) and state.get("state") in ("CALL_STARTED", "COMPLETED") and not receipt:
            unrecorded = True
        if isinstance(receipt, list):
            attempts.extend(receipt[:_MAX_ATTEMPTS])
    attempts = attempts[:75 * _MAX_ATTEMPTS]
    sent = [row for row in attempts if row.get("request_sent") is True]
    prompt_values = [row.get("prompt_tokens") for row in sent]
    completion_values = [row.get("completion_tokens") for row in sent]
    cost_values = [row.get("estimated_cost_usd") for row in sent]
    cost_known = not unrecorded and all(value is not None for value in cost_values)
    tokens_known = not unrecorded and bool(sent) and all(
        p is not None and c is not None for p, c in zip(prompt_values, completion_values))
    empty = "INCOMPLETE" if unrecorded or sent else "NOT_SENT"
    basis = combine_cost_bases(
        [_attempt_cost_basis(row) for row in sent] + (["UNAVAILABLE"] if unrecorded else [])
    )
    billed = billed_cost_fields(sent, unrecorded=unrecorded)
    return {
        **cost_provenance_fields(
            basis,
            actual_billed_cost_usd=billed["actual_billed_cost_usd"],
            actual_billed_cost_provenance=billed["actual_billed_cost_provenance"],
        ),
        "coverage": "COMPLETED_EVALUATION_ATTEMPTS_ONLY",
        "uncertain_calls_included": False,
        # Counts cover recorded receipts only when this is true.
        "unrecorded_calls": unrecorded,
        "attempt_count": len(attempts),
        "sent_attempt_count": len(sent),
        "fallback_attempt_count": sum(row.get("fallback") is True for row in sent),
        "prompt_tokens": sum(prompt_values) if tokens_known else None,
        "completion_tokens": sum(completion_values) if tokens_known else None,
        "token_provenance": "COMPLETE" if tokens_known else empty,
        "estimated_cost_usd": round(sum(cost_values), 6) if cost_known and sent else None,
        "cost_provenance": "COMPLETE" if cost_known and sent else empty,
        "providers": sorted({row["provider"] for row in sent})[:8],
        "models": sorted({row["model"] for row in sent})[:8],
        "latency_ms": round(sum(row["latency_ms"] for row in attempts), 2),
    }
