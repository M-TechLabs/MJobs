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


def create_ai_usage_aggregate_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/ai-cost-plan/usage")
    def ai_usage_aggregate(profile_id: str, limit: int = Query(default=100, ge=1, le=100)):
        try:
            return aggregate_completed_usage(store, profile_id, limit)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None

    return router
