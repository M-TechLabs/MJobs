"""Read-only profile/job-scoped cover-letter preview endpoint."""
from __future__ import annotations

from typing import Literal
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.ai.tasks import AITask, AITaskConfiguration, AITaskRouter
from services.documents.ai_cover_letter import select_cover_letter_facts
from services.documents.cover_letter_preview import (
    approved_company_context_job, build_cover_letter_preview,
    cover_letter_preview_fingerprint,
)
from services.documents.errors import PreparationError
from services.company_discovery.company_context import approved_company_context_for_job
from services.documents.reviewed_cover_letter import (
    ReviewedCoverLetterError, materialize_reviewed_preview,
)


_ERROR_STATUS = {
    "COVER_LETTER_PREVIEW_PROFILE_REQUIRED": 422,
    "COVER_LETTER_PREVIEW_PROFILE_STALE": 409,
    "COVER_LETTER_PREVIEW_JOB_REQUIRED": 422,
    "COVER_LETTER_PREVIEW_JOB_STALE": 409,
    "COVER_LETTER_PREVIEW_CONTEXT_INVALID": 422,
    "COVER_LETTER_PREVIEW_EVIDENCE_INVALID": 422,
    "COVER_LETTER_OPTIONS_INVALID": 422,
    "COVER_LETTER_JOB_CONTEXT_MISSING": 422,
    "COVER_LETTER_RELEVANT_FACTS_MISSING": 422,
    "COVER_LETTER_COMPANY_UNVERIFIED": 422,
}


class CoverLetterPreviewRequest(BaseModel):
    expected_profile_version: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    expected_job_fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    style: Literal["professional", "warm", "technical", "direct", "conversational", "formal"] = "professional"
    length: Literal["very short", "concise", "normal", "detailed"] = "normal"


class CoverLetterReviewRequest(CoverLetterPreviewRequest):
    expected_base_document_version: int = Field(ge=1)
    preview_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    reviewed_text: str | None = Field(default=None, min_length=1, max_length=20000)


def _profile(store, profile_id: str) -> dict:
    try:
        profile = store.profile(profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise HTTPException(404, {"code": "COVER_LETTER_PREVIEW_PROFILE_NOT_FOUND"}) from None
    if not isinstance(profile, dict) or profile.get("id") != profile_id:
        raise HTTPException(404, {"code": "COVER_LETTER_PREVIEW_PROFILE_NOT_FOUND"})
    return profile


def _job(store, job_id: str) -> dict:
    with store.engine.connect() as connection:
        row = connection.execute(
            select(m.jobs, m.companies.c.name.label("company")).select_from(
                m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)
            ).where(m.jobs.c.id == job_id),
        ).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, {"code": "COVER_LETTER_PREVIEW_JOB_NOT_FOUND"})
    return dict(row)


def _company_identity_verified(store, job: dict, profile_id: str) -> bool:
    from services.company_discovery.company_context import company_identity_verified
    with store.engine.connect() as connection:
        return company_identity_verified(
            connection, job.get("id"), job.get("company_id"), profile_id,
            job.get("company"))


def _build_cover_letter_preview_for_profile(
    store, profile_id: str, profile: dict, job: dict, company_context,
    *, expected_profile_version: str, expected_job_fingerprint: str,
    company_identity_verified: bool, style: str, length: str,
    router_factory=None,
) -> dict:
    options = dict(
        expected_profile_version=expected_profile_version,
        expected_job_fingerprint=expected_job_fingerprint,
        approved_company_context=company_context,
        company_identity_verified=company_identity_verified,
        style=style,
        length=length,
    )
    baseline = build_cover_letter_preview(
        profile, job, profile.get("facts"), **options,
    )
    try:
        configuration = AITaskConfiguration.from_mapping(
            store.ai_task_settings(profile_id),
        )
        selection = configuration.for_task(AITask.COVER_LETTERS)
    except (NoResultFound, TypeError, ValueError):
        baseline["ai_task"] = {"task": "cover_letters", "status": "UNAVAILABLE"}
        return baseline
    if selection.provider == "disabled":
        return baseline
    try:
        router = (
            router_factory(configuration)
            if router_factory is not None
            else AITaskRouter(configuration)
        )
        fact_text_by_id = {
            (row.get("fact_id") or row.get("id")): row.get("text")
            for row in profile.get("facts") or []
            if isinstance(row, dict)
        }
        approved_facts = [
            {
                "fact_id": source["fact_id"],
                "text": fact_text_by_id.get(source.get("fact_id")),
            }
            for source in baseline["source_facts"]
            if isinstance(source, dict)
            and isinstance(fact_text_by_id.get(source.get("fact_id")), str)
        ]
        chosen = select_cover_letter_facts(
            router, job=job, facts=approved_facts,
            timeout_seconds=20.0,
        )
    except Exception:
        chosen = {"status": "UNAVAILABLE", "fact_ids": []}
    if chosen["status"] == "READY":
        try:
            assisted = build_cover_letter_preview(
                profile, job, profile.get("facts"),
                preferred_fact_ids=chosen["fact_ids"], **options,
            )
        except PreparationError:
            chosen = {"status": "UNAVAILABLE", "fact_ids": []}
        else:
            assisted["ai_task"] = {
                "task": "cover_letters",
                "status": "READY",
                "provider": selection.provider,
                "model": selection.model,
                "selected_fact_ids": list(chosen["fact_ids"]),
            }
            return assisted
    baseline["ai_task"] = {
        "task": "cover_letters",
        "status": chosen["status"],
        "provider": selection.provider,
        "model": selection.model,
    }
    return baseline


def create_cover_letter_preview_router(
    store, output_dir: str | Path, *, router_factory=None,
) -> APIRouter:
    """Build a preview exclusively from current local saved snapshots."""
    router = APIRouter()

    @router.post("/profiles/{profile_id}/jobs/{job_id}/cover-letter-preview")
    def cover_letter_preview(profile_id: str, job_id: str, request: CoverLetterPreviewRequest):
        profile = _profile(store, profile_id)
        try:
            job, company_context = approved_company_context_job(
                store, _job(store, job_id), profile_id)
            preview = _build_cover_letter_preview_for_profile(
                store, profile_id, profile, job, company_context,
                expected_profile_version=request.expected_profile_version,
                expected_job_fingerprint=request.expected_job_fingerprint,
                company_identity_verified=_company_identity_verified(store, job, profile_id),
                style=request.style,
                length=request.length,
                router_factory=router_factory,
            )
        except PreparationError as error:
            status = _ERROR_STATUS.get(error.code, 422)
            raise HTTPException(status, {"code": error.code}) from None

        # Re-read after rendering to avoid returning a preview whose source rows
        # changed while it was being assembled. The helper validates the same
        # exact inputs; this closes the route-level snapshot race.
        current_profile = _profile(store, profile_id)
        try:
            current_job = _job(store, job_id)
            current_context = approved_company_context_for_job(
                store, current_job.get("id"), current_job.get("company_id"), profile_id,
            )
            current_job_fingerprint = cover_letter_preview_fingerprint(
                current_job, approved_company_context=current_context,
            )
        except (KeyError, TypeError, ValueError, PreparationError):
            raise HTTPException(409, {"code": "COVER_LETTER_PREVIEW_JOB_STALE"}) from None
        if (current_profile.get("version") != profile.get("version")
                or current_job_fingerprint != preview["job_fingerprint"]):
            raise HTTPException(409, {"code": "COVER_LETTER_PREVIEW_CONTEXT_STALE"})
        if (preview.get("profile_id") != profile_id or preview.get("job_id") != job_id
                or preview.get("read_only") is not True or preview.get("document_created") is not False):
            raise HTTPException(422, {"code": "COVER_LETTER_PREVIEW_RESULT_INVALID"})
        return preview

    @router.post(
        "/profiles/{profile_id}/applications/{application_id}/cover-letter-reviews",
        status_code=201,
    )
    def approve_cover_letter(
        profile_id: str, application_id: str, request: CoverLetterReviewRequest,
    ):
        profile = _profile(store, profile_id)
        try:
            application = store.application(application_id)
        except (NoResultFound, KeyError, TypeError, ValueError):
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        if application.get("profile_id") != profile_id:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"})
        try:
            job, company_context = approved_company_context_job(
                store, _job(store, application["job_id"]), profile_id,
            )
            preview = _build_cover_letter_preview_for_profile(
                store, profile_id, profile, job, company_context,
                expected_profile_version=request.expected_profile_version,
                expected_job_fingerprint=request.expected_job_fingerprint,
                company_identity_verified=_company_identity_verified(store, job, profile_id),
                style=request.style,
                length=request.length,
                router_factory=router_factory,
            )
            return materialize_reviewed_preview(
                store,
                output_dir,
                profile=profile,
                job=job,
                application_id=application_id,
                expected_base_document_version=request.expected_base_document_version,
                preview=preview,
                preview_sha256=request.preview_sha256,
                request_id=request.request_id,
                reviewed_text=request.reviewed_text,
            )
        except PreparationError as error:
            status = _ERROR_STATUS.get(error.code, 422)
            raise HTTPException(status, {"code": error.code}) from None
        except ReviewedCoverLetterError as error:
            status = 409 if error.code.endswith(("_STALE", "_CONFLICT")) else 422
            raise HTTPException(status, {"code": error.code}) from None

    return router
