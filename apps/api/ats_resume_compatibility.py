"""Read-only, profile-scoped ATS resume compatibility routes (MJ-REF-051)."""
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from services.documents.ats_compatibility_registry import (
    AtsCompatibilityRegistryError,
    evaluate_document_compatibility,
    list_ats_compatibility_profiles,
)


def _http_error(error: AtsCompatibilityRegistryError) -> HTTPException:
    return HTTPException(error.status_code, {"code": error.code})


def create_ats_resume_compatibility_router(store, output_dir: str | Path) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/ats-resume-compatibility/profiles")
    def profile_ats_compatibility_profiles(
        profile_id: str,
        as_of: str | None = Query(default=None, max_length=10),
    ):
        try:
            return list_ats_compatibility_profiles(store, profile_id, as_of=as_of)
        except AtsCompatibilityRegistryError as error:
            raise _http_error(error) from None

    @router.get("/profiles/{profile_id}/ats-resume-compatibility/evaluation")
    def profile_ats_compatibility_evaluation(
        profile_id: str,
        revision_id: str | None = Query(default=None, max_length=128),
        resume_id: str | None = Query(default=None, max_length=128),
        ats_provider: str | None = Query(default=None, max_length=64),
        ats_profile_id: str | None = Query(default=None, max_length=128),
        as_of: str | None = Query(default=None),
        application_id: str | None = Query(default=None, max_length=128),
    ):
        try:
            return evaluate_document_compatibility(
                store,
                output_dir,
                profile_id=profile_id,
                revision_id=revision_id,
                resume_id=resume_id,
                ats_provider=ats_provider,
                ats_profile_id=ats_profile_id,
                as_of=as_of,
                application_id=application_id,
            )
        except AtsCompatibilityRegistryError as error:
            raise _http_error(error) from None

    return router
