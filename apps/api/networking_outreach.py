"""Selected-job API for saved, draft-only networking outreach."""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException

from services.career_profile.networking_outreach import (
    NetworkingOutreachError,
    create_networking_outreach_draft,
    get_networking_outreach_draft,
    list_networking_outreach_facts,
    list_networking_outreach_drafts,
)
from services.career_profile.networking_outreach_repository import NetworkingOutreachRepository


def _error(error: NetworkingOutreachError) -> HTTPException:
    return HTTPException(error.status_code, {"code": f"NETWORKING_OUTREACH_{error.code}"})


def _fact_ids(payload: object) -> list[str]:
    if not isinstance(payload, dict) or set(payload) != {"selected_fact_ids"}:
        raise HTTPException(422, {"code": "NETWORKING_OUTREACH_INVALID_REQUEST"})
    values = payload["selected_fact_ids"]
    if (not isinstance(values, list) or not 1 <= len(values) <= 20
            or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                   for value in values)
            or len(set(values)) != len(values)):
        raise HTTPException(422, {"code": "NETWORKING_OUTREACH_INVALID_FACT_SELECTION"})
    return [value.strip() for value in values]


def create_networking_outreach_router(store, repository: NetworkingOutreachRepository) -> APIRouter:
    """Build isolated profile/job routes; no endpoint sends or queues messages."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/networking-outreach-facts")
    def eligible_facts(profile_id: str):
        try:
            return list_networking_outreach_facts(store, profile_id)
        except NetworkingOutreachError as error:
            raise _error(error) from None

    @router.post("/profiles/{profile_id}/jobs/{job_id}/networking-outreach-drafts", status_code=201)
    def create_draft(profile_id: str, job_id: str, payload: object = Body(...)):
        selected_ids = _fact_ids(payload)
        try:
            return create_networking_outreach_draft(store, repository, profile_id, job_id, selected_ids)
        except NetworkingOutreachError as error:
            raise _error(error) from None

    @router.get("/profiles/{profile_id}/jobs/{job_id}/networking-outreach-drafts")
    def list_drafts(profile_id: str, job_id: str):
        try:
            drafts = list_networking_outreach_drafts(store, repository, profile_id, job_id)
        except NetworkingOutreachError as error:
            raise _error(error) from None
        return {"schema_version": 1, "profile_id": profile_id, "job_id": job_id, "drafts": drafts}

    @router.get("/profiles/{profile_id}/jobs/{job_id}/networking-outreach-drafts/{draft_id}")
    def get_draft(profile_id: str, job_id: str, draft_id: str):
        try:
            draft = get_networking_outreach_draft(store, repository, profile_id, job_id, draft_id)
        except NetworkingOutreachError as error:
            raise _error(error) from None
        if draft is None:
            raise HTTPException(404, {"code": "NETWORKING_OUTREACH_DRAFT_NOT_FOUND"})
        return draft

    return router
