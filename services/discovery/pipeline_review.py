"""Connect completed saved-search discovery to explicit advisory review.

Discovery never grants spending or submission authority. The preview uses the
existing bounded AI policy; an explicit POST retains its exact fingerprint.
Rule outcomes are advisory shortlist gates, never application permissions.
"""
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.ai.cost_controls import AICostPolicy
from services.ai.durable_evaluation import DurableEvaluationError, queue_evaluation
from services.ai.selected_search_candidates import build_inputs, public_preview
from services.ai.tasks import AITaskConfiguration
from services.applications.rule_gate import evaluate_job_rules
from services.automation.global_switches import require_global_switch


def _parent(store, profile_id, operation_id):
    with store.engine.connect() as connection:
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.entity_id == profile_id,
            m.operations.c.kind == "DISCOVER",
        )).mappings().one_or_none()
        if row is None:
            raise DurableEvaluationError("PIPELINE_DISCOVERY_NOT_FOUND")
        params = row["params"]
        if row["state"] != "COMPLETED" or not isinstance(params, dict):
            raise DurableEvaluationError("PIPELINE_DISCOVERY_NOT_READY")
        if params.get("source_id"):
            return params
        # Local mock-board discovery in FIXTURE mode has no saved source_id,
        # only a completed MOCK_DISCOVERY_COMPLETE audit for the same profile.
        workspace = connection.execute(select(m.workspace_identity.c.operation_mode).where(
            m.workspace_identity.c.id == "workspace")).scalar_one_or_none()
        mock_complete = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == "MOCK_DISCOVERY_COMPLETE",
        ).limit(1)).first()
        if workspace == "FIXTURE" and mock_complete is not None and not params.get("rescore_only"):
            return params
    raise DurableEvaluationError("PIPELINE_DISCOVERY_NOT_READY")


def preview_pipeline(store, profile_id, operation_id, *, environ=None):
    params = _parent(store, profile_id, operation_id)
    policy = AICostPolicy(**(store.ai_cost_policy(profile_id) or {}))
    configuration = AITaskConfiguration.from_mapping(store.ai_task_settings(profile_id))
    snapshot, plan, scanned = build_inputs(
        store, profile_id, policy, configuration, params.get("search_profile_id"))
    candidates = []
    with store.engine.connect() as connection:
        evaluations = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == operation_id,
            m.audit.c.action == "PIPELINE_EVALUATION_REQUESTED",
        ).order_by(m.audit.c.timestamp.desc()).limit(20)).scalars())
        for candidate in snapshot["candidates"]:
            job = connection.execute(select(m.jobs).where(
                m.jobs.c.id == candidate["job_id"])).mappings().one()
            decision = evaluate_job_rules(connection, profile_id, dict(job),
                                          {"score": candidate["deterministic_score"]}, environ)
            candidates.append({
                "job_id": candidate["job_id"],
                "rules_allowed": None if decision is None else decision.allowed,
                "reasons": [] if decision is None else list(decision.reasons),
                "review_required": True,
            })
    return {"discovery_operation_id": operation_id, "profile_id": profile_id,
            "ai_preview": public_preview(snapshot, plan, scanned),
            "candidates": candidates, "evaluations": evaluations,
            "shortlist_job_ids": [row["job_id"] for row in candidates
                                  if row["rules_allowed"] is not False],
            "external_submission_enabled": False,
            "documents_created": 0}


def queue_pipeline_evaluation(store, profile_id, operation_id, request_id,
                              preview_fingerprint):
    params = _parent(store, profile_id, operation_id)
    require_global_switch(store.profile(profile_id), "ai_processing_enabled")
    # Passing the caller's reviewed fingerprint unchanged is essential. Never
    # synthesize a fresh fingerprint to silently approve changed candidates.
    result = queue_evaluation(store, profile_id, request_id,
                              params.get("search_profile_id"), preview_fingerprint)
    with store.engine.begin() as connection:
        upsert(connection, m.audit, {
            "id": identity("pipeline-evaluation", operation_id, profile_id, request_id),
            "entity_id": operation_id, "action": "PIPELINE_EVALUATION_REQUESTED",
            "timestamp": now(), "payload": {"profile_id": profile_id,
                "operation_id": result["operation_id"], "request_id": request_id},
        })
    return result
