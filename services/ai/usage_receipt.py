"""Request-scoped, sanitized provider usage receipt capture."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re


_CURRENT = ContextVar("mjobs_ai_usage_receipt", default=None)
_DIMENSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}\Z")
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_MAX_ATTEMPTS = 16
_MAX_INVOICES = 100
_MAX_INVOICE_LINES = 200
_MAX_LINE_REQUEST_IDS = 64
_MAX_REQUEST_IDS = 256
_MAX_INVOICE_USD = 1_000_000_000.0
_MAX_EXCHANGE_RATE = Decimal("1000000000")
_MICRO_USD = Decimal("0.000001")
_INVOICE_TOLERANCE = Decimal("0.000001")
INVOICE_ACTUAL_COST_PROVENANCE = "PROVIDER_INVOICE_TOTAL"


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


def _sanitized_attempt(record):
    """Keep only fixed provider metadata fields; never prompt text or PII."""
    if "fallback" in record:
        fallback = record.get("fallback") is True
    else:
        fallback = isinstance(record.get("fallback_reason"), str) and bool(record.get("fallback_reason"))
    return {
        "provider": _dimension(record.get("provider")),
        "model": _dimension(record.get("model")),
        "status": record.get("status") if record.get("status") in {
            "SUCCESS", "FAILED", "RATE_LIMITED", "FALLBACK", "BUDGET_STOP"
        } else "FAILED",
        "fallback": fallback,
        "request_sent": record.get("request_sent") is True,
        "prompt_tokens": _nonnegative_int(record.get("prompt_tokens")),
        "completion_tokens": _nonnegative_int(record.get("completion_tokens")),
        "estimated_cost_usd": _finite_nonnegative(
            record.get("estimated_cost_usd", record.get("estimated_cost"))
        ),
        "cost_provenance": record.get("cost_provenance") if record.get("cost_provenance") in {
            "PRICE_TABLE_ESTIMATE", "LOCAL_ZERO", "UNAVAILABLE", "NOT_SENT"
        } else "UNAVAILABLE",
        "actual_billed_cost_usd": _finite_nonnegative(record.get("actual_billed_cost_usd")),
        "actual_billed_cost_provenance": record.get("actual_billed_cost_provenance") if record.get("actual_billed_cost_provenance") in {
            "PROVIDER_REPORTED_USAGE_COST", "UNAVAILABLE", "NOT_SENT"
        } else "UNAVAILABLE",
        "provider_request_id": _optional_id(record.get("provider_request_id")),
        "latency_ms": _finite_nonnegative(record.get("latency_ms")) or 0.0,
        "error_code": record.get("error_code") if (
            isinstance(record.get("error_code"), str)
            and _ERROR_CODE.fullmatch(record.get("error_code"))
        ) else None,
    }


def capture_attempt(record):
    attempts = _CURRENT.get()
    if attempts is None or len(attempts) >= _MAX_ATTEMPTS:
        return
    if not isinstance(record, dict):
        return
    attempts.append(_sanitized_attempt(record))


def sanitize_usage_receipt(attempts):
    """Return a bounded, fixed-shape copy safe for durable logging/readback."""
    if not isinstance(attempts, (list, tuple)):
        return []
    return [
        _sanitized_attempt(record)
        for record in attempts[:_MAX_ATTEMPTS]
        if isinstance(record, dict)
    ]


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


def _invoice_dimension(value, *, casefold=False):
    if not isinstance(value, str) or not _DIMENSION.fullmatch(value):
        return None
    return value.casefold() if casefold else value


def _invoice_decimal(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0 or amount > Decimal(str(_MAX_INVOICE_USD)):
        return None
    return amount


def _invoice_rate(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not rate.is_finite() or rate <= 0 or rate > _MAX_EXCHANGE_RATE:
        return None
    return rate


def _round_usd(value):
    return value.quantize(_MICRO_USD, rounding=ROUND_HALF_UP)


def _usd_float(value):
    return float(_round_usd(value)) if value is not None else None


def _invoice_tolerance(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("AI_INVOICE_TOLERANCE_INVALID")
    try:
        tolerance = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("AI_INVOICE_TOLERANCE_INVALID") from None
    if not tolerance.is_finite() or tolerance < 0 or tolerance > Decimal("1"):
        raise ValueError("AI_INVOICE_TOLERANCE_INVALID")
    return tolerance


def _invoice_report_base(invoice_id, provider, currency):
    return {
        "status": "INVALID_INVOICE",
        "reason_code": None,
        "invoice_id": invoice_id,
        "provider": provider,
        "currency": currency,
        "currency_provenance": "UNAVAILABLE",
        "exchange_rate_to_usd": None,
        "subtotal_usd": None,
        "tax_usd": None,
        "credits_usd": None,
        "total_usd": None,
        "actual_cost_usd": None,
        "actual_cost_provenance": "UNAVAILABLE",
        "reported_usage_cost_usd": None,
        "reconciliation_variance_usd": None,
        "matched_attempt_count": 0,
        "unmatched_request_ids": [],
        "line_count": 0,
    }


def _invalid_invoice(report, reason_code):
    report["status"] = "INVALID_INVOICE"
    report["reason_code"] = reason_code
    return report


def _attempt_date(attempt):
    timestamp = attempt.get("timestamp_utc")
    if not isinstance(timestamp, str) or len(timestamp) < 10:
        return None
    try:
        return date.fromisoformat(timestamp[:10])
    except ValueError:
        return None


def _reconcile_invoice_usage(
    report,
    *,
    subtotal_usd,
    requested_ids,
    period,
    attempts,
    tolerance,
):
    expected_ids = tuple(dict.fromkeys(requested_ids))
    provider = report["provider"]
    candidates = [
        attempt for attempt in attempts
        if isinstance(attempt, dict)
        and isinstance(attempt.get("provider"), str)
        and attempt["provider"].casefold() == provider
        and attempt.get("request_sent") is True
    ]
    if period is not None:
        period_start, period_end = period
        dated = []
        for attempt in candidates:
            attempt_day = _attempt_date(attempt)
            if attempt_day is None:
                report["status"] = "USAGE_UNAVAILABLE"
                report["reason_code"] = "UNDATED_USAGE"
                return report
            if period_start <= attempt_day <= period_end:
                dated.append(attempt)
        candidates = dated

    if expected_ids:
        by_request_id = {}
        for attempt in candidates:
            request_id = _optional_id(attempt.get("provider_request_id"))
            if request_id is not None:
                by_request_id.setdefault(request_id, []).append(attempt)
        missing = sorted(
            request_id for request_id in expected_ids if request_id not in by_request_id
        )
        if missing:
            report["status"] = "UNMATCHED_REQUEST_IDS"
            report["reason_code"] = "UNMATCHED_REQUEST_IDS"
            report["unmatched_request_ids"] = missing[:32]
            return report
        matched = [
            attempt for request_id in expected_ids
            for attempt in by_request_id[request_id]
        ]
    else:
        matched = candidates

    if not matched:
        report["status"] = "NO_RECORDED_USAGE"
        report["reason_code"] = "NO_RECORDED_USAGE"
        return report

    values = []
    for attempt in matched:
        value = _finite_nonnegative(attempt.get("actual_billed_cost_usd"))
        if (
            value is None
            or attempt.get("actual_billed_cost_provenance")
            != "PROVIDER_REPORTED_USAGE_COST"
        ):
            report["status"] = "USAGE_UNAVAILABLE"
            report["reason_code"] = "USAGE_UNAVAILABLE"
            return report
        values.append(Decimal(str(value)))

    reported = sum(values, Decimal("0"))
    variance = subtotal_usd - reported
    report["matched_attempt_count"] = len(matched)
    report["reported_usage_cost_usd"] = _usd_float(reported)
    report["reconciliation_variance_usd"] = _usd_float(variance)
    if abs(variance) <= tolerance:
        report["status"] = "RECONCILED"
        report["reason_code"] = None
    else:
        report["status"] = "VARIANCE"
        report["reason_code"] = "USAGE_SUBTOTAL_VARIANCE"
    return report


def reconcile_provider_invoice(invoice, attempts, *, tolerance_usd=0.000001):
    """Reconcile one provider invoice against recorded usage without inventing FX/tax policy.

    Amounts are reported in USD. USD invoices are native; other currencies require
    an explicit positive ``exchange_rate_to_usd`` and are converted at micro-USD
    precision with ``EXPLICIT_EXCHANGE_RATE`` provenance. ``credits`` are a
    nonnegative deduction and the invoice must satisfy ``subtotal + tax - credits
    == total``. Tax and credits stay separate from usage subtotal reconciliation
    and are never allocated to individual attempts or budget scopes.
    """
    tolerance = _invoice_tolerance(tolerance_usd)
    if not isinstance(invoice, dict):
        return _invalid_invoice(
            _invoice_report_base(None, None, None), "INVALID_INVOICE"
        )
    report = _invoice_report_base(
        _invoice_dimension(invoice.get("invoice_id")),
        _invoice_dimension(invoice.get("provider"), casefold=True),
        None,
    )
    if report["invoice_id"] is None:
        return _invalid_invoice(report, "INVALID_INVOICE_ID")
    if report["provider"] is None:
        return _invalid_invoice(report, "INVALID_PROVIDER")

    currency = invoice.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
        return _invalid_invoice(report, "INVALID_CURRENCY")
    report["currency"] = currency.strip().upper()

    period = None
    has_start = invoice.get("period_start") is not None
    has_end = invoice.get("period_end") is not None
    if has_start or has_end:
        if not has_start or not has_end:
            return _invalid_invoice(report, "INVALID_PERIOD")
        try:
            if (
                not isinstance(invoice.get("period_start"), str)
                or not isinstance(invoice.get("period_end"), str)
            ):
                raise ValueError
            period_start = date.fromisoformat(invoice["period_start"])
            period_end = date.fromisoformat(invoice["period_end"])
            if period_start > period_end:
                raise ValueError
        except ValueError:
            return _invalid_invoice(report, "INVALID_PERIOD")
        period = (period_start, period_end)

    lines = invoice.get("lines")
    line_sum = Decimal("0")
    requested_ids = []
    if lines is not None:
        if not isinstance(lines, list) or len(lines) > _MAX_INVOICE_LINES:
            return _invalid_invoice(report, "INVALID_LINES")
        for line in lines:
            if not isinstance(line, dict):
                return _invalid_invoice(report, "INVALID_LINES")
            amount = _invoice_decimal(line.get("amount"))
            if amount is None:
                return _invalid_invoice(report, "INVALID_AMOUNT")
            line_sum += amount
            line_ids = line.get("provider_request_ids")
            if line_ids is not None:
                if not isinstance(line_ids, list) or len(line_ids) > _MAX_LINE_REQUEST_IDS:
                    return _invalid_invoice(report, "INVALID_REQUEST_ID")
                for request_id in line_ids:
                    safe_id = _optional_id(request_id)
                    if safe_id is None:
                        return _invalid_invoice(report, "INVALID_REQUEST_ID")
                    requested_ids.append(safe_id)
                    if len(requested_ids) > _MAX_REQUEST_IDS:
                        return _invalid_invoice(report, "INVALID_REQUEST_ID")
        report["line_count"] = len(lines)

    raw_subtotal = invoice.get("subtotal")
    if raw_subtotal is None:
        if not lines:
            return _invalid_invoice(report, "MISSING_SUBTOTAL")
        subtotal = line_sum
    else:
        subtotal = _invoice_decimal(raw_subtotal)
        if subtotal is None:
            return _invalid_invoice(report, "INVALID_AMOUNT")
        if lines and abs(subtotal - line_sum) > _INVOICE_TOLERANCE:
            return _invalid_invoice(report, "LINE_SUBTOTAL_MISMATCH")

    raw_tax = invoice["tax"] if "tax" in invoice else 0
    raw_credits = invoice["credits"] if "credits" in invoice else 0
    tax = _invoice_decimal(raw_tax)
    if tax is None:
        return _invalid_invoice(report, "INVALID_TAX")
    credits = _invoice_decimal(raw_credits)
    if credits is None:
        return _invalid_invoice(report, "INVALID_CREDITS")
    total = _invoice_decimal(invoice.get("total"))
    if total is None:
        return _invalid_invoice(report, "INVALID_TOTAL")
    if abs((subtotal + tax - credits) - total) > _INVOICE_TOLERANCE:
        return _invalid_invoice(report, "TOTAL_MISMATCH")

    if report["currency"] == "USD":
        conversion = Decimal("1")
        report["currency_provenance"] = "USD_NATIVE"
        report["exchange_rate_to_usd"] = None
    else:
        raw_rate = invoice.get("exchange_rate_to_usd")
        if raw_rate is None:
            report["status"] = "CURRENCY_CONVERSION_REQUIRED"
            report["reason_code"] = "EXCHANGE_RATE_REQUIRED"
            return report
        conversion = _invoice_rate(raw_rate)
        if conversion is None:
            return _invalid_invoice(report, "INVALID_EXCHANGE_RATE")
        report["currency_provenance"] = "EXPLICIT_EXCHANGE_RATE"
        report["exchange_rate_to_usd"] = float(conversion)

    subtotal_usd = _round_usd(subtotal * conversion)
    tax_usd = _round_usd(tax * conversion)
    credits_usd = _round_usd(credits * conversion)
    total_usd = _round_usd(total * conversion)
    report.update({
        "subtotal_usd": _usd_float(subtotal_usd),
        "tax_usd": _usd_float(tax_usd),
        "credits_usd": _usd_float(credits_usd),
        "total_usd": _usd_float(total_usd),
        "actual_cost_usd": _usd_float(total_usd),
        "actual_cost_provenance": INVOICE_ACTUAL_COST_PROVENANCE,
    })
    return _reconcile_invoice_usage(
        report,
        subtotal_usd=subtotal_usd,
        requested_ids=requested_ids,
        period=period,
        attempts=attempts,
        tolerance=tolerance,
    )


def _sum_usd_columns(reports, keys):
    totals = {key: Decimal("0") for key in keys}
    for row in reports:
        for key in keys:
            value = row.get(key)
            if value is None:
                return {key: None for key in keys}
            totals[key] += Decimal(str(value))
    return {key: _usd_float(totals[key]) for key in keys}


def reconcile_provider_invoices(invoices, attempts, *, tolerance_usd=0.000001):
    """Aggregate bounded provider invoice reconciliation for a recorded attempt scope."""
    tolerance = _invoice_tolerance(tolerance_usd)
    if not isinstance(invoices, (list, tuple)):
        raise ValueError("AI_INVOICE_LIST_INVALID")
    if len(invoices) > _MAX_INVOICES:
        raise ValueError("AI_INVOICE_LIMIT_INVALID")
    attempts = list(attempts) if isinstance(attempts, (list, tuple)) else []
    reports = []
    seen = set()
    for invoice in invoices:
        if isinstance(invoice, dict):
            invoice_id = _invoice_dimension(invoice.get("invoice_id"))
            provider = _invoice_dimension(invoice.get("provider"), casefold=True)
            key = (provider, invoice_id)
            if invoice_id is not None and provider is not None and key in seen:
                report = _invoice_report_base(invoice_id, provider, None)
                currency = invoice.get("currency")
                if isinstance(currency, str) and re.fullmatch(r"[A-Za-z]{3}", currency.strip()):
                    report["currency"] = currency.strip().upper()
                report["status"] = "DUPLICATE_INVOICE"
                report["reason_code"] = "DUPLICATE_INVOICE"
                reports.append(report)
                continue
            if invoice_id is not None and provider is not None:
                seen.add(key)
        reports.append(
            reconcile_provider_invoice(invoice, attempts, tolerance_usd=float(tolerance))
        )

    if not reports:
        return {
            "status": "NO_INVOICES",
            "reason_code": "NO_INVOICES",
            "invoice_count": 0,
            "actual_cost_usd": None,
            "actual_cost_provenance": "NO_RECORDED_PROVIDER_INVOICE",
            "subtotal_usd": None,
            "tax_usd": None,
            "credits_usd": None,
            "total_usd": None,
            "reported_usage_cost_usd": None,
            "reconciliation_variance_usd": None,
            "invoices": [],
        }

    actual_keys = ("subtotal_usd", "tax_usd", "credits_usd", "total_usd", "actual_cost_usd")
    all_actual_known = all(row["actual_cost_usd"] is not None for row in reports)
    sums = _sum_usd_columns(reports, actual_keys) if all_actual_known else {
        key: None for key in (*actual_keys, "reported_usage_cost_usd", "reconciliation_variance_usd")
    }
    if all_actual_known:
        usage_sums = _sum_usd_columns(
            reports, ("reported_usage_cost_usd", "reconciliation_variance_usd")
        )
        sums.update(usage_sums)
    all_usage_known = all(
        row["reported_usage_cost_usd"] is not None
        and row["reconciliation_variance_usd"] is not None
        for row in reports
    )
    incomplete = (
        not all_actual_known
        or not all_usage_known
        or any(row["status"] not in {"RECONCILED", "VARIANCE"} for row in reports)
    )
    if incomplete:
        status = "INCOMPLETE"
        reason_code = "INVOICE_RECONCILIATION_INCOMPLETE"
    elif any(row["status"] == "VARIANCE" for row in reports):
        status = "VARIANCE"
        reason_code = "USAGE_SUBTOTAL_VARIANCE"
    else:
        status = "RECONCILED"
        reason_code = None
    return {
        "status": status,
        "reason_code": reason_code,
        "invoice_count": len(reports),
        "actual_cost_usd": sums["actual_cost_usd"],
        "actual_cost_provenance": (
            INVOICE_ACTUAL_COST_PROVENANCE if all_actual_known else "UNAVAILABLE"
        ),
        "subtotal_usd": sums["subtotal_usd"],
        "tax_usd": sums["tax_usd"],
        "credits_usd": sums["credits_usd"],
        "total_usd": sums["total_usd"],
        "reported_usage_cost_usd": sums["reported_usage_cost_usd"],
        "reconciliation_variance_usd": sums["reconciliation_variance_usd"],
        "invoices": reports,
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
