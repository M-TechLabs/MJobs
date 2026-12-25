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


def project_profile_telemetry_summary(store, profile_id: str, limit: int = 100) -> dict:
    """Return non-PII profile-scoped telemetry derived strictly from this profile's receipts."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("AI_USAGE_AGGREGATE_LIMIT_INVALID")
    store.profile(profile_id)
    with store.engine.connect() as connection:
        run_rows = list(connection.execute(
            select(m.ai_evaluation_runs.c.id, m.ai_evaluation_runs.c.created_at)
            .where(m.ai_evaluation_runs.c.profile_id == profile_id)
            .order_by(m.ai_evaluation_runs.c.created_at.desc(), m.ai_evaluation_runs.c.id.desc())
            .limit(limit)
        ).mappings())
        run_ids = [row["id"] for row in run_rows]
        run_timestamps = {
            row["id"]: (
                row["created_at"].isoformat()
                if hasattr(row["created_at"], "isoformat")
                else str(row["created_at"] or "")
            )
            for row in run_rows
        }
        batches = {}
        if run_ids:
            batches = {row["id"]: row["candidate_states"] for row in connection.execute(
                select(m.ai_evaluation_batches.c.id, m.ai_evaluation_batches.c.candidate_states)
                .where(m.ai_evaluation_batches.c.profile_id == profile_id,
                       m.ai_evaluation_batches.c.id.in_(run_ids))
            ).mappings()}

    # Read only non-secret server configuration limits, never process-wide attempts or spend.
    try:
        engine = ai_telemetry.get_default_telemetry_engine()
        gates = engine.get_budget_gates(
            allowed_tasks=AI_TASKS,
            allowed_providers=_KNOWN_AI_PROVIDERS,
        )
        global_concurrency_limit = engine.global_concurrency_limit
        provider_concurrency_limits = dict(engine.provider_concurrency_limits)
        config_status = "AVAILABLE"
    except ValueError:
        return {
            "status": "UNAVAILABLE",
            "profile_id": profile_id,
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

    projected = [project_usage_receipts(batches.get(run_id)) for run_id in run_ids]
    billed = combine_billed_costs(projected)

    total_calls = 0
    successful_calls = 0
    failed_calls = 0
    total_prompt = 0
    total_completion = 0
    total_cost = 0.0
    unknown_usage = 0
    unknown_cost = 0
    by_provider: dict[str, dict] = {}
    by_task: dict[str, dict] = {}
    task_latencies: dict[str, list[float]] = {}
    recent_attempts: list[dict] = []

    for run_id in run_ids:
        candidate_states = batches.get(run_id)
        timestamp_utc = run_timestamps.get(run_id, "")
        for state_key, state in (candidate_states or {}).items():
            if not isinstance(state, dict):
                continue
            receipt = state.get("usage_receipt")
            if not isinstance(receipt, list):
                continue
            for idx, row in enumerate(receipt):
                if not isinstance(row, dict):
                    continue
                provider = str(row.get("provider") or "unknown")
                model = str(row.get("model") or "unknown")
                status = str(row.get("status") or "FAILED")
                request_sent = row.get("request_sent") is True
                latency_ms = float(row.get("latency_ms") or 0.0)
                p_tokens = row.get("prompt_tokens") if isinstance(row.get("prompt_tokens"), int) else None
                c_tokens = row.get("completion_tokens") if isinstance(row.get("completion_tokens"), int) else None
                tot_tokens = (p_tokens + c_tokens) if (p_tokens is not None and c_tokens is not None) else None
                est_cost = row.get("estimated_cost_usd")
                if not isinstance(est_cost, (int, float)) or isinstance(est_cost, bool):
                    est_cost = None
                usage_unknown = request_sent and (p_tokens is None or c_tokens is None)
                cost_unknown = request_sent and est_cost is None

                total_calls += 1
                if status == "SUCCESS":
                    successful_calls += 1
                else:
                    failed_calls += 1
                total_prompt += p_tokens or 0
                total_completion += c_tokens or 0
                total_cost += float(est_cost or 0.0)
                unknown_usage += int(usage_unknown)
                unknown_cost += int(cost_unknown)

                rep = by_provider.setdefault(provider, {
                    "provider": provider,
                    "active_concurrency": 0,
                    "concurrency_limit": provider_concurrency_limits.get(
                        provider.casefold(), global_concurrency_limit
                    ),
                    "total_calls": 0,
                    "total_tokens": 0,
                    "total_cost_usd": 0.0,
                    "unknown_usage_calls": 0,
                    "unknown_cost_calls": 0,
                    "error_rate": 0.0,
                    "_failed_calls": 0,
                })
                rep["total_calls"] += 1
                rep["total_tokens"] += (p_tokens or 0) + (c_tokens or 0)
                rep["total_cost_usd"] = round(rep["total_cost_usd"] + float(est_cost or 0.0), 6)
                rep["unknown_usage_calls"] += int(usage_unknown)
                rep["unknown_cost_calls"] += int(cost_unknown)
                if status != "SUCCESS":
                    rep["_failed_calls"] += 1

                task_name = "job_scoring"
                ts = by_task.setdefault(task_name, {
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
                })
                ts["total_calls"] += 1
                if status == "SUCCESS":
                    ts["successful_calls"] += 1
                else:
                    ts["failed_calls"] += 1
                ts["total_prompt_tokens"] += p_tokens or 0
                ts["total_completion_tokens"] += c_tokens or 0
                ts["total_tokens"] += (p_tokens or 0) + (c_tokens or 0)
                ts["total_cost_usd"] = round(ts["total_cost_usd"] + float(est_cost or 0.0), 6)
                ts["unknown_usage_calls"] += int(usage_unknown)
                ts["unknown_cost_calls"] += int(cost_unknown)
                task_latencies.setdefault(task_name, []).append(latency_ms)

                if len(recent_attempts) < 20:
                    recent_attempts.append({
                        "attempt_id": f"{run_id}:{state_key}:{idx}",
                        "task": task_name,
                        "provider": provider,
                        "model": model,
                        "latency_ms": latency_ms,
                        "status": status,
                        "prompt_tokens": p_tokens,
                        "completion_tokens": c_tokens,
                        "total_tokens": tot_tokens,
                        "estimated_cost": est_cost,
                        "actual_billed_cost_usd": row.get("actual_billed_cost_usd"),
                        "actual_billed_cost_provenance": row.get("actual_billed_cost_provenance"),
                        "cost_provenance": row.get("cost_provenance"),
                        "request_sent": request_sent,
                        "fallback_reason": "fallback" if row.get("fallback") is True else None,
                        "error_code": row.get("error_code"),
                        "timestamp_utc": timestamp_utc,
                    })

    for rep in by_provider.values():
        failed = rep.pop("_failed_calls", 0)
        rep["error_rate"] = round(failed / rep["total_calls"], 3) if rep["total_calls"] else 0.0
    for task_name, ts in by_task.items():
        lats = task_latencies.get(task_name, [])
        ts["avg_latency_ms"] = round(sum(lats) / len(lats), 1) if lats else 0.0

    return {
        "status": config_status,
        "profile_id": profile_id,
        "enforcement_scope": gates["enforcement_scope"],
        "shared_admission_enabled": gates["shared_admission_enabled"],
        "total_calls": total_calls,
        "successful_calls": successful_calls,
        "failed_calls": failed_calls,
        "active_concurrency": 0,
        "global_concurrency_limit": global_concurrency_limit,
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_tokens": total_prompt + total_completion,
        "total_cost_usd": round(total_cost, 6),
        "actual_billed_cost_usd": billed["actual_billed_cost_usd"],
        "actual_billed_cost_provenance": billed["actual_billed_cost_provenance"],
        "unknown_usage_calls": unknown_usage,
        "unknown_cost_calls": unknown_cost,
        "budget_ceiling_usd": None,
        "budget_remaining_usd": None,
        "budget_warning_triggered": False,
        "by_provider": by_provider,
        "by_task": by_task,
        "recent_attempts": recent_attempts,
    }


def create_ai_usage_aggregate_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/ai-cost-plan/usage")
    def ai_usage_aggregate(profile_id: str, limit: int = Query(default=100, ge=1, le=100)):
        try:
            return aggregate_completed_usage(store, profile_id, limit)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None

    @router.get("/profiles/{profile_id}/ai-telemetry/summary")
    def ai_telemetry_summary(profile_id: str, limit: int = Query(default=100, ge=1, le=100)):
        try:
            return project_profile_telemetry_summary(store, profile_id, limit)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None

    return router
