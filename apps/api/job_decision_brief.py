"""Profile-scoped job decision brief readback with immutable version retention."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import NoResultFound

from apps.api.automation_global_switches import require_profile_automation_switch
from services.ai.tasks import AITask, AITaskConfiguration, AITaskRouter
from services.matching.job_decision_brief import JobDecisionBriefInputError
from services.matching.job_decision_brief_match import (
    build_persisted_job_decision_brief_complete,
)
from services.matching.job_decision_brief_projection import (
    JobDecisionBriefSourceError,
)
from services.matching.job_decision_brief_versions import (
    JobDecisionBriefVersionError,
    list_job_decision_brief_versions,
    read_job_decision_brief_version,
    record_job_decision_brief_version,
)


def _error(status_code: int, code: str):
    raise HTTPException(status_code=status_code, detail={"code": code})


def _job_parsing_router(store, profile: dict, profile_id: str, *, connection):
    """Return an opt-in router only after the profile AI Processing gate."""
    try:
        configuration = AITaskConfiguration.from_mapping(
            store.ai_task_settings(profile_id, connection=connection),
        )
        selection = configuration.for_task(AITask.JOB_PARSING)
    except Exception:
        # Optional AI configuration must never make the deterministic brief fail.
        return None
    if selection.provider == "disabled":
        return None
    require_profile_automation_switch(profile, "ai_processing_enabled")
    try:
        return AITaskRouter(configuration)
    except Exception:
        return None


def create_job_decision_brief_router(store) -> APIRouter:
    """Build a read endpoint whose only write is an append-only brief version."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/jobs/{job_id}/decision-brief")
    def read_job_decision_brief(profile_id: str, job_id: str):
        with store.read_snapshot() as connection:
            try:
                profile = store.profile(profile_id, connection=connection)
            except NoResultFound:
                _error(404, "JOB_DECISION_BRIEF_PROFILE_NOT_FOUND")
            try:
                brief = build_persisted_job_decision_brief_complete(
                    connection, profile, job_id,
                    router=_job_parsing_router(store, profile, profile_id, connection=connection),
                )
            except JobDecisionBriefSourceError as error:
                _error(error.status_code, error.code)
            except JobDecisionBriefInputError as error:
                _error(409, error.code)
        try:
            record_job_decision_brief_version(store, brief)
        except JobDecisionBriefVersionError as error:
            _error(error.status_code, error.code)
        return brief

    @router.get("/profiles/{profile_id}/jobs/{job_id}/decision-brief/versions")
    def read_job_decision_brief_versions(profile_id: str, job_id: str):
        try:
            store.profile(profile_id)
        except NoResultFound:
            _error(404, "JOB_DECISION_BRIEF_PROFILE_NOT_FOUND")
        try:
            items = list_job_decision_brief_versions(store, profile_id, job_id)
        except JobDecisionBriefVersionError as error:
            _error(error.status_code, error.code)
        return {
            "profile_id": profile_id,
            "job_id": job_id,
            "count": len(items),
            "versions": items,
        }

    @router.get("/profiles/{profile_id}/jobs/{job_id}/decision-brief/versions/{sequence}")
    def read_job_decision_brief_version_route(profile_id: str, job_id: str, sequence: int):
        try:
            store.profile(profile_id)
        except NoResultFound:
            _error(404, "JOB_DECISION_BRIEF_PROFILE_NOT_FOUND")
        try:
            version = read_job_decision_brief_version(store, profile_id, job_id, sequence)
        except JobDecisionBriefVersionError as error:
            _error(error.status_code, error.code)
        return {"profile_id": profile_id, "job_id": job_id, **version}

    return router
