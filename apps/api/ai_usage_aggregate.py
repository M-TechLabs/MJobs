"""Profile-scoped aggregate of durable completed AI evaluation usage."""

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.ai import telemetry as ai_telemetry
from services.ai.providers import SUPPORTED_PROVIDER_NAMES
from services.ai.tasks import AI_TASKS
from services.ai.usage_receipt import (
    combine_billed_costs, combine_cost_bases, cost_provenance_fields,
    project_usage_receipts,
)


_KNOWN_AI_PROVIDERS = tuple(
    name for name in SUPPORTED_PROVIDER_NAMES if name not in {"disabled", "azure"}
)


def _unavailable_budget_gates() -> dict:
    return {
        "status": "UNAVAILABLE",
        "warning_threshold_ratio": None,
        "enforcement_scope": "UNAVAILABLE",
        "shared_admission_enabled": False,
        "task_ceilings": [],
        "provider_ceilings": [],
    }


def _project_budget_gates() -> dict:
    """Read nonsecret configured task/provider warning gates without exposing cross-profile spend."""
    try:
        engine = ai_telemetry.get_default_telemetry_engine()
    except ValueError:
        return _unavailable_budget_gates()
    return engine.get_budget_gates(
        allowed_tasks=AI_TASKS,
        allowed_providers=_KNOWN_AI_PROVIDERS,
    )


def aggregate_completed_usage(store, profile_id: str, limit: int = 100) -> dict:
    """Summarize the newest completed evaluation receipts for one profile."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("AI_USAGE_AGGREGATE_LIMIT_INVALID")
    store.profile(profile_id)
    with store.engine.connect() as connection:
        run_ids = list(connection.execute(
            select(m.ai_evaluation_runs.c.id)
            .where(m.ai_evaluation_runs.c.profile_id == profile_id)
            .order_by(m.ai_evaluation_runs.c.created_at.desc(), m.ai_evaluation_runs.c.id.desc())
            .limit(limit + 1)
        ).scalars())
        has_more = len(run_ids) > limit
        run_ids = run_ids[:limit]
        batches = {}
        if run_ids:
            batches = {row["id"]: row["candidate_states"] for row in connection.execute(
                select(m.ai_evaluation_batches.c.id, m.ai_evaluation_batches.c.candidate_states)
                .where(m.ai_evaluation_batches.c.profile_id == profile_id,
                       m.ai_evaluation_batches.c.id.in_(run_ids))
            ).mappings()}

    projected = [project_usage_receipts(batches.get(run_id)) for run_id in run_ids]
    unrecorded = any(row["unrecorded_calls"] for row in projected)
    sent = sum(row["sent_attempt_count"] for row in projected)
    attempts = sum(row["attempt_count"] for row in projected)
    token_incomplete = any(row["token_provenance"] == "INCOMPLETE" for row in projected)
    cost_incomplete = any(row["cost_provenance"] == "INCOMPLETE" for row in projected)
    token_complete = sent > 0 and not token_incomplete
    cost_complete = sent > 0 and not cost_incomplete
    billed = combine_billed_costs(projected)
    return {
        "profile_id": profile_id,
        "coverage": "LATEST_COMPLETED_EVALUATION_RUNS",
        "run_limit": limit,
        "run_count": len(run_ids),
        "has_more_runs": has_more,
        "uncertain_calls_included": False,
        "unrecorded_calls": unrecorded,
        "attempt_count": attempts,
        "sent_attempt_count": sent,
        "fallback_attempt_count": sum(row["fallback_attempt_count"] for row in projected),
        "prompt_tokens": sum(row["prompt_tokens"] for row in projected if row["sent_attempt_count"] and row["prompt_tokens"] is not None) if token_complete else None,
        "completion_tokens": sum(row["completion_tokens"] for row in projected if row["sent_attempt_count"] and row["completion_tokens"] is not None) if token_complete else None,
        "token_provenance": "COMPLETE" if token_complete else "INCOMPLETE" if token_incomplete else "NOT_SENT",
        "estimated_cost_usd": round(sum(row["estimated_cost_usd"] for row in projected if row["sent_attempt_count"] and row["estimated_cost_usd"] is not None), 6) if cost_complete else None,
        "cost_provenance": "COMPLETE" if cost_complete else "INCOMPLETE" if cost_incomplete else "NOT_SENT",
        "providers": sorted({value for row in projected for value in row["providers"]})[:8],
        "models": sorted({value for row in projected for value in row["models"]})[:8],
        **cost_provenance_fields(
            combine_cost_bases(row["estimated_cost_basis"] for row in projected),
            actual_billed_cost_usd=billed["actual_billed_cost_usd"],
            actual_billed_cost_provenance=billed["actual_billed_cost_provenance"],
        ),
        "budget_gates": _project_budget_gates(),
    }


def project_telemetry_summary() -> dict:
    """Return non-PII live telemetry totals, concurrency, and budget warnings."""
    try:
        engine = ai_telemetry.get_default_telemetry_engine()
        summary = engine.get_summary()
        gates = engine.get_budget_gates(
            allowed_tasks=AI_TASKS,
            allowed_providers=_KNOWN_AI_PROVIDERS,
        )
    except ValueError:
        return {
            "status": "UNAVAILABLE",
            "enforcement_scope": "UNAVAILABLE",
            "shared_admission_enabled": False,
            "total_calls": 0,
            "successful_calls": 0,
            "failed_calls": 0,
            "active_concurrency": 0,
            "global_concurrency_limit": 0,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "total_tokens": 0,
            "total_cost_usd": 0.0,
            "actual_billed_cost_usd": None,
            "actual_billed_cost_provenance": "UNAVAILABLE",
            "unknown_usage_calls": 0,
            "unknown_cost_calls": 0,
            "budget_ceiling_usd": None,
            "budget_remaining_usd": None,
            "budget_warning_triggered": False,
            "by_provider": {},
            "by_task": {},
            "recent_attempts": [],
        }

    recent = [
        {
            "attempt_id": row["attempt_id"],
            "task": row["task"],
            "provider": row["provider"],
            "model": row["model"],
            "latency_ms": row["latency_ms"],
            "status": row["status"],
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "total_tokens": row["total_tokens"],
            "estimated_cost": row["estimated_cost"],
            "actual_billed_cost_usd": row.get("actual_billed_cost_usd"),
            "actual_billed_cost_provenance": row.get("actual_billed_cost_provenance"),
            "usage_provenance": row.get("usage_provenance"),
            "cost_provenance": row.get("cost_provenance"),
            "request_sent": row.get("request_sent"),
            "fallback_reason": row.get("fallback_reason"),
            "error_code": row.get("error_code"),
            "timestamp_utc": row["timestamp_utc"],
        }
        for row in summary.get("recent_attempts", [])
    ]
    return {
        "status": "AVAILABLE",
        "enforcement_scope": gates["enforcement_scope"],
        "shared_admission_enabled": gates["shared_admission_enabled"],
        "total_calls": summary["total_calls"],
        "successful_calls": summary["successful_calls"],
        "failed_calls": summary["failed_calls"],
        "active_concurrency": summary["active_concurrency"],
        "global_concurrency_limit": summary["global_concurrency_limit"],
        "total_prompt_tokens": summary["total_prompt_tokens"],
        "total_completion_tokens": summary["total_completion_tokens"],
        "total_tokens": summary["total_tokens"],
        "total_cost_usd": summary["total_cost_usd"],
        "actual_billed_cost_usd": summary.get("actual_billed_cost_usd"),
        "actual_billed_cost_provenance": summary.get("actual_billed_cost_provenance"),
        "unknown_usage_calls": summary["unknown_usage_calls"],
        "unknown_cost_calls": summary["unknown_cost_calls"],
        "budget_ceiling_usd": summary["budget_ceiling_usd"],
        "budget_remaining_usd": summary["budget_remaining_usd"],
        "budget_warning_triggered": summary["budget_warning_triggered"],
        "by_provider": summary["by_provider"],
        "by_task": summary["by_task"],
        "recent_attempts": recent,
    }


def create_ai_usage_aggregate_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/ai-cost-plan/usage")
    def ai_usage_aggregate(profile_id: str, limit: int = Query(default=100, ge=1, le=100)):
        try:
            return aggregate_completed_usage(store, profile_id, limit)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None

    @router.get("/ai-telemetry/summary")
    def ai_telemetry_summary():
        return project_telemetry_summary()

    return router
