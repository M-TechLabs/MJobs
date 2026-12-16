"""Profile/job-scoped resume impact analysis and explicit decision endpoints."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.career_profile.resume_impact_analysis import (
    ResumeImpactAnalysisError,
    list_resume_impact_history,
    record_resume_impact_decision,
    run_resume_impact_analysis,
)


class ResumeImpactRunInput(BaseModel):
    expected_profile_version: str = Field(min_length=1, max_length=128)
    expected_job_fingerprint: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=0)
    request_id: str = Field(min_length=1, max_length=128)


class ResumeImpactDecisionInput(BaseModel):
    finding_id: str = Field(min_length=1, max_length=128)
    decision: Literal["ACKNOWLEDGED", "DISMISSED"]
    note: str | None = Field(default=None, max_length=1000)
    expected_profile_version: str = Field(min_length=1, max_length=128)
    expected_job_fingerprint: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=128)


def _http_error(error: ResumeImpactAnalysisError) -> HTTPException:
    return HTTPException(error.status_code, {"code": error.code})


def create_resume_impact_analysis_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/jobs/{job_id}/resume-impact-analyses")
    def get_resume_impact_analyses(profile_id: str, job_id: str):
        try:
            return list_resume_impact_history(store, profile_id, job_id)
        except ResumeImpactAnalysisError as error:
            raise _http_error(error) from None

    @router.post("/profiles/{profile_id}/jobs/{job_id}/resume-impact-analyses")
    def run_impact_analysis(profile_id: str, job_id: str, value: ResumeImpactRunInput):
        try:
            return run_resume_impact_analysis(
                store,
                profile_id=profile_id,
                job_id=job_id,
                expected_profile_version=value.expected_profile_version,
                expected_job_fingerprint=value.expected_job_fingerprint,
                expected_revision=value.expected_revision,
                request_id=value.request_id,
            )
        except ResumeImpactAnalysisError as error:
            raise _http_error(error) from None

    @router.post("/profiles/{profile_id}/jobs/{job_id}/resume-impact-analyses/{analysis_id}/decisions")
    def decide_resume_impact(profile_id: str, job_id: str, analysis_id: str,
                             value: ResumeImpactDecisionInput):
        try:
            return record_resume_impact_decision(
                store,
                profile_id=profile_id,
                job_id=job_id,
                analysis_id=analysis_id,
                finding_id=value.finding_id,
                decision=value.decision,
                note=value.note,
                expected_profile_version=value.expected_profile_version,
                expected_job_fingerprint=value.expected_job_fingerprint,
                expected_revision=value.expected_revision,
                request_id=value.request_id,
            )
        except ResumeImpactAnalysisError as error:
            raise _http_error(error) from None

    return router
