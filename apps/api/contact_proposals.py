"""Local API for evidence-bound recruiter and hiring-manager proposals."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from services.company_discovery.contact_proposals import (
    ContactProposalConflict,
    create_contact_proposals,
    dismiss_contact_proposal,
    list_contact_proposals,
    read_contact_proposal,
    review_contact_proposal,
)
from services.company_discovery.public_contact_proposals import (
    MAX_PUBLIC_SOURCES,
    create_public_source_contact_proposals,
)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceItem(_Input):
    profile_id: str = Field(min_length=1, max_length=128)
    company_id: str = Field(min_length=1, max_length=128)
    company_purpose: str = Field(min_length=1, max_length=200)
    job_id: str = Field(min_length=1, max_length=128)
    job_role: str = Field(min_length=1, max_length=200)
    source_reference: str | None = None
    observed_at: str | None = None
    attributed_name: str | None = Field(default=None, max_length=200)
    role_excerpt: str | None = Field(default=None, max_length=200)


class ContactProposalCreate(_Input):
    company_id: str = Field(min_length=1, max_length=128)
    company_purpose: str = Field(min_length=1, max_length=200)
    job_id: str = Field(min_length=1, max_length=128)
    job_role: str = Field(min_length=1, max_length=200)
    evidence: list[EvidenceItem] = Field(max_length=20)
    request_id: str = Field(min_length=1, max_length=128)


class ContactProposalReview(_Input):
    user_reviewed: bool
    reviewed_at: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)


class ContactProposalDismiss(_Input):
    user_reviewed: bool
    dismissed_at: str = Field(min_length=1, max_length=64)


class PublicSourceInput(_Input):
    source_id: str = Field(min_length=1, max_length=128)
    source_type: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2000)
    enabled: bool = False


class ContactProposalPublicSourcesCreate(_Input):
    company_id: str = Field(min_length=1, max_length=128)
    company_purpose: str = Field(min_length=1, max_length=200)
    job_id: str = Field(min_length=1, max_length=128)
    job_role: str = Field(min_length=1, max_length=200)
    sources: list[PublicSourceInput] = Field(min_length=1, max_length=MAX_PUBLIC_SOURCES)
    request_id: str = Field(min_length=1, max_length=128)


def _call(operation):
    try:
        return operation()
    except ContactProposalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def create_contact_proposals_router(store, *, public_client_factory=None) -> APIRouter:
    router = APIRouter(tags=["contact-proposals"])

    @router.post("/profiles/{profile_id}/contact-proposals", status_code=201)
    def create_proposals(profile_id: str, value: ContactProposalCreate):
        body = value.model_dump()
        body["evidence"] = [dict(item) for item in body["evidence"]]
        return _call(lambda: create_contact_proposals(store, profile_id, body))

    @router.post("/profiles/{profile_id}/contact-proposals/public-sources", status_code=201)
    def create_public_proposals(profile_id: str, value: ContactProposalPublicSourcesCreate):
        body = value.model_dump()
        body["sources"] = [dict(item) for item in body["sources"]]
        return _call(lambda: create_public_source_contact_proposals(
            store, profile_id, body, client_factory=public_client_factory))

    @router.get("/profiles/{profile_id}/contact-proposals")
    def list_proposals(profile_id: str, company_id: str | None = None,
                       job_id: str | None = None, request_id: str | None = None):
        return _call(lambda: list_contact_proposals(
            store, profile_id, company_id=company_id, job_id=job_id,
            request_id=request_id))

    @router.get("/profiles/{profile_id}/contact-proposals/{proposal_id}")
    def read_proposal(profile_id: str, proposal_id: str):
        return _call(lambda: read_contact_proposal(store, profile_id, proposal_id))

    @router.post("/profiles/{profile_id}/contact-proposals/{proposal_id}/review")
    def review_proposal(profile_id: str, proposal_id: str, value: ContactProposalReview):
        body = value.model_dump()
        return _call(lambda: review_contact_proposal(
            store, profile_id, proposal_id,
            user_reviewed=body["user_reviewed"],
            reviewed_at=body["reviewed_at"],
            request_id=body["request_id"]))

    @router.post("/profiles/{profile_id}/contact-proposals/{proposal_id}/dismiss")
    def dismiss_proposal(profile_id: str, proposal_id: str, value: ContactProposalDismiss):
        return _call(lambda: dismiss_contact_proposal(
            store, profile_id, proposal_id,
            user_reviewed=value.user_reviewed,
            dismissed_at=value.dismissed_at))

    return router
