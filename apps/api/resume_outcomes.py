"""Profile-scoped user reports about exact resume versions and observed outcomes."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import NoResultFound

from services.tracking.resume_outcomes import (
    ResumeOutcomeConflict,
    ResumeOutcomeNotReal,
    analyze_resume_outcomes,
    correct_observed_outcome,
    correct_submitted_resume_version,
    read_resume_outcome_record,
    record_observed_outcome,
    report_submitted_resume_version,
    retract_observed_outcome,
    retract_submitted_resume_version,
)


class ResumeVersionReportInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    document_id: str = Field(min_length=1, max_length=128)
    reported_at: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=64)
    applied_on: str | None = Field(default=None, min_length=10, max_length=10)
    timezone_offset_minutes: int | None = Field(default=None, ge=-840, le=840)


class ResumeOutcomeEventInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["RESPONSE", "SCREEN", "INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"]
    observed_at: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=64)


class ResumeVersionReportUpdateInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    document_id: str | None = Field(default=None, min_length=1, max_length=128)
    reported_at: str | None = Field(default=None, min_length=1, max_length=64)
    applied_on: str | None = Field(default=None, min_length=10, max_length=10)
    timezone_offset_minutes: int | None = Field(default=None, ge=-840, le=840)

    @model_validator(mode="after")
    def require_correction(self):
        if self.document_id is None and self.reported_at is None and self.applied_on is None:
            raise ValueError("Provide a resume revision or applied date to correct")
        return self


class ResumeOutcomeEventUpdateInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["RESPONSE", "SCREEN", "INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"] | None = None
    observed_at: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_correction(self):
        if self.kind is None and self.observed_at is None:
            raise ValueError("Provide an outcome kind or observation time to correct")
        return self


def _raise_service_error(error: Exception):
    if isinstance(error, ResumeOutcomeConflict):
        raise HTTPException(409, {"code": "RESUME_OUTCOME_CONFLICT"}) from None
    if isinstance(error, (NoResultFound, LookupError)):
        raise HTTPException(404, {"code": "RESUME_OUTCOME_NOT_FOUND"}) from None
    if isinstance(error, ResumeOutcomeNotReal):
        raise HTTPException(422, {"code": "RESUME_OUTCOME_NOT_REAL"}) from None
    if isinstance(error, ValueError):
        raise HTTPException(422, {"code": "RESUME_OUTCOME_INVALID"}) from None
    raise error


def create_resume_outcomes_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/resume-outcomes")
    def read_record(profile_id: str, application_id: str):
        """Read back the user's reports for one application."""
        try:
            return read_resume_outcome_record(store, profile_id, application_id)
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.post("/profiles/{profile_id}/applications/{application_id}/resume-outcomes/binding")
    def report_version(profile_id: str, application_id: str, value: ResumeVersionReportInput):
        """Record a user's version report; this does not submit an application."""
        try:
            return report_submitted_resume_version(
                store, profile_id, application_id, value.document_id,
                value.reported_at, value.request_id,
                applied_on=value.applied_on,
                timezone_offset_minutes=value.timezone_offset_minutes,
            )
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.post("/profiles/{profile_id}/applications/{application_id}/resume-outcomes/events")
    def report_event(profile_id: str, application_id: str, value: ResumeOutcomeEventInput):
        """Append a user-observed milestone for a previously reported version."""
        try:
            return record_observed_outcome(
                store, profile_id, application_id, value.kind,
                value.observed_at, value.request_id,
            )
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.patch("/profiles/{profile_id}/applications/{application_id}/resume-outcomes/binding")
    def correct_version(profile_id: str, application_id: str,
                        value: ResumeVersionReportUpdateInput):
        """Correct the saved resume revision or applied date; nothing is submitted."""
        try:
            return correct_submitted_resume_version(
                store, profile_id, application_id,
                document_id=value.document_id, reported_at=value.reported_at,
                applied_on=value.applied_on,
                timezone_offset_minutes=value.timezone_offset_minutes,
            )
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.delete("/profiles/{profile_id}/applications/{application_id}/resume-outcomes/binding")
    def retract_version(profile_id: str, application_id: str):
        """Retract the saved resume report and outcomes tied to it."""
        try:
            return retract_submitted_resume_version(store, profile_id, application_id)
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.patch(
        "/profiles/{profile_id}/applications/{application_id}/resume-outcomes/events/{event_id}")
    def correct_event(profile_id: str, application_id: str, event_id: str,
                      value: ResumeOutcomeEventUpdateInput):
        """Correct a reported outcome's kind or observation time."""
        try:
            return correct_observed_outcome(
                store, profile_id, application_id, event_id,
                kind=value.kind, observed_at=value.observed_at,
            )
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.delete(
        "/profiles/{profile_id}/applications/{application_id}/resume-outcomes/events/{event_id}")
    def retract_event(profile_id: str, application_id: str, event_id: str):
        """Retract a reported outcome."""
        try:
            return retract_observed_outcome(store, profile_id, application_id, event_id)
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    @router.get("/profiles/{profile_id}/resume-outcomes")
    def read_analysis(profile_id: str,
                      since: str | None = Query(default=None, max_length=64),
                      until: str | None = Query(default=None, max_length=64)):
        """Return observed counts and unknowns; rates are not causal estimates."""
        try:
            return analyze_resume_outcomes(store, profile_id, since, until)
        except (NoResultFound, LookupError, ValueError) as error:
            _raise_service_error(error)

    return router
