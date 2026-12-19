"""Read-only Application Kit manifest endpoint (MJ-REF-054, preparation only)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException


def create_application_kit_manifest_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/application-kit-manifest")
    def application_kit_manifest(profile_id: str, application_id: str):
        from services.applications.kit_manifest import (
            ApplicationKitNotFound, build_application_kit_manifest_for_application,
        )
        try:
            return build_application_kit_manifest_for_application(
                store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None

    return router
