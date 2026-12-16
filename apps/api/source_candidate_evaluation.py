"""Profile-scoped review evaluation and readback for captured source candidates.

This adapter only records supplied review evidence. It never inspects the
candidate URL, probes an API/feed, enables collection, or submits applications.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.exc import NoResultFound

from services.source_candidates.catalogue import (
    SourceCandidateConflict,
    _safe_url,
    list_candidates,
    review_candidate,
)


class SourceCandidateEvaluationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    state: Literal["NEEDS_REVIEW", "INTEGRATION_QUEUED", "INTEGRATED", "BLOCKED", "REJECTED"]
    site_type: Literal["JOB_BOARD", "EMPLOYER", "ATS", "UNKNOWN"]
    reason: str = Field(min_length=1, max_length=1000)
    api_feed_evidence_status: Literal["PUBLIC_DOCUMENTED", "UNKNOWN", "BLOCKED"]
    api_feed_evidence_reference: str | None = Field(default=None, max_length=2000)
    api_feed_evidence_note: str = Field(min_length=1, max_length=1000)
    access_terms_note: str = Field(min_length=1, max_length=1000)
    capabilities_limits_note: str = Field(min_length=1, max_length=1000)
    expected_value_maintenance_note: str = Field(min_length=1, max_length=1000)
    integration_issue: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    integration_observation_id: str | None = Field(default=None, min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_review(self):
        notes = (
            self.reason,
            self.api_feed_evidence_note,
            self.access_terms_note,
            self.capabilities_limits_note,
            self.expected_value_maintenance_note,
        )
        if (any(not note.strip() for note in notes)
                or self.request_id != self.request_id.strip()):
            raise ValueError("Every evaluation note and an unpadded request ID are required")
        if (self.api_feed_evidence_status == "PUBLIC_DOCUMENTED"
                and not self.api_feed_evidence_reference):
            raise ValueError("Public documented evidence requires a reference")
        if (self.integration_issue is not None
                and self.state != "INTEGRATION_QUEUED"):
            raise ValueError("An issue link is allowed only for a queued integration")
        if (self.state == "INTEGRATED") != (self.integration_observation_id is not None):
            raise ValueError("Integrated state requires durable source observation evidence")
        if (self.integration_observation_id is not None
                and self.integration_observation_id != self.integration_observation_id.strip()):
            raise ValueError("Integration evidence identifier must not be padded")
        return self


def _candidate(store, profile_id: str, candidate_id: str) -> dict:
    try:
        rows = list_candidates(store, profile_id)["candidates"]
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise HTTPException(
            404, {"code": "SOURCE_CANDIDATE_EVALUATION_PROFILE_NOT_FOUND"},
        ) from None
    for row in rows:
        if row.get("id") == candidate_id:
            return row
    raise HTTPException(
        404, {"code": "SOURCE_CANDIDATE_EVALUATION_NOT_FOUND"},
    )


def _readback(profile_id: str, candidate: dict) -> dict:
    # Defend the read boundary even for rows captured by an older client.
    # This is a value projection, not a rewrite of the original evidence.
    candidate = dict(candidate)
    def safe(value):
        return _safe_url(value) if isinstance(value, str) else None
    def safe_hop(value):
        if isinstance(value, str):
            return _safe_url(value)
        if (isinstance(value, dict) and len(value) == 1
                and value.get("state") == "UNKNOWN"
                and type(value.get("state")) is str):
            return {"state": "UNKNOWN"}
        return None
    observations = []
    for row in candidate.get("observations") or []:
        observation = dict(row)
        for key in ("source_url", "application_url"):
            observation[key] = safe(observation.get(key))
        hops = observation.get("observed_hops")
        observation["observed_hops"] = [
            sanitized for value in (hops if isinstance(hops, list) else [])
            if (sanitized := safe_hop(value)) is not None
        ]
        observations.append(observation)
    candidate["observations"] = observations
    history = []
    for row in candidate.get("review_history") or []:
        review = dict(row)
        review["api_feed_evidence_reference"] = safe(review.get("api_feed_evidence_reference"))
        history.append(review)
    candidate["review_history"] = history
    evaluation = history[-1] if history else None
    blockers = []
    if candidate.get("state") == "BLOCKED":
        reason = candidate.get("review_reason")
        if isinstance(reason, str) and reason:
            blockers.append({"code": "CANDIDATE_REVIEW_BLOCKED", "reason": reason})
    return {
        "profile_id": profile_id,
        "candidate_id": candidate["id"],
        "candidate": candidate,
        "evaluation": evaluation,
        "blockers": blockers,
    }


async def _parse_evaluation(request: Request) -> SourceCandidateEvaluationInput:
    try:
        body = await request.json()
        return SourceCandidateEvaluationInput.model_validate(body)
    except (ValidationError, TypeError, ValueError):
        # Do not echo caller supplied evidence or malformed values in validation
        # errors; clients receive one stable, sanitized contract error.
        raise HTTPException(
            422, {"code": "SOURCE_CANDIDATE_EVALUATION_INVALID"},
        ) from None


def create_source_candidate_evaluation_router(store) -> APIRouter:
    """Return readback and review routes without performing source discovery."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/source-candidates/{candidate_id}/evaluation")
    def get_source_candidate_evaluation(profile_id: str, candidate_id: str):
        candidate = _candidate(store, profile_id, candidate_id)
        return _readback(profile_id, candidate)

    @router.put("/profiles/{profile_id}/source-candidates/{candidate_id}/evaluation")
    async def put_source_candidate_evaluation(
        profile_id: str, candidate_id: str, request: Request,
    ):
        # Resolve ownership before validating or writing the supplied review.
        _candidate(store, profile_id, candidate_id)
        value = await _parse_evaluation(request)
        try:
            reviewed = review_candidate(
                store, profile_id, candidate_id,
                value.state, value.site_type, value.reason, value.request_id,
                value.api_feed_evidence_status, value.api_feed_evidence_reference,
                value.api_feed_evidence_note, value.access_terms_note,
                value.capabilities_limits_note,
                value.expected_value_maintenance_note,
                value.integration_issue, value.integration_observation_id,
            )
        except SourceCandidateConflict:
            raise HTTPException(
                409, {"code": "SOURCE_CANDIDATE_EVALUATION_CONFLICT"},
            ) from None
        except NoResultFound:
            raise HTTPException(
                404, {"code": "SOURCE_CANDIDATE_EVALUATION_NOT_FOUND"},
            ) from None
        except ValueError:
            raise HTTPException(
                422, {"code": "SOURCE_CANDIDATE_EVALUATION_INVALID"},
            ) from None
        return _readback(profile_id, reviewed)

    return router
