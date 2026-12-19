"""Read-only profile-scoped job decision brief over persisted source revisions."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import NoResultFound

from services.matching.job_decision_brief import JobDecisionBriefInputError
from services.matching.job_decision_brief_projection import (
    JobDecisionBriefSourceError,
    build_persisted_job_decision_brief,
)


def _error(status_code: int, code: str):
    raise HTTPException(status_code=status_code, detail={"code": code})


def create_job_decision_brief_router(store) -> APIRouter:
    """Build a read-only endpoint that never mutates persisted rows."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/jobs/{job_id}/decision-brief")
    def read_job_decision_brief(profile_id: str, job_id: str):
        with store.read_snapshot() as connection:
            try:
                profile = store.profile(profile_id, connection=connection)
            except NoResultFound:
                _error(404, "JOB_DECISION_BRIEF_PROFILE_NOT_FOUND")
            try:
                return build_persisted_job_decision_brief(
                    connection, profile, job_id,
                )
            except JobDecisionBriefSourceError as error:
                _error(error.status_code, error.code)
            except JobDecisionBriefInputError as error:
                _error(409, error.code)

    return router
