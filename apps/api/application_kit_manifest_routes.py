"""Application Kit manifest preview, preparation and persisted-version endpoints."""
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

    @router.post("/profiles/{profile_id}/applications/{application_id}/application-kit-manifest")
    def prepare_application_kit_manifest(profile_id: str, application_id: str):
        """Persist an immutable kit manifest version; identical retries reuse it."""
        from services.applications.kit_manifest import (
            ApplicationKitNotFound, prepare_application_kit_manifest_for_application,
        )
        try:
            return prepare_application_kit_manifest_for_application(
                store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}/application-kit-manifests/latest"
    )
    def latest_application_kit_manifest(profile_id: str, application_id: str):
        from services.applications.kit_manifest import (
            ApplicationKitManifestNotFound, ApplicationKitNotFound,
            get_latest_application_kit_manifest,
        )
        try:
            return get_latest_application_kit_manifest(store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestNotFound:
            raise HTTPException(
                404, {"code": "APPLICATION_KIT_MANIFEST_NOT_FOUND"}) from None

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}/application-kit-manifests/{manifest_version}"
    )
    def application_kit_manifest_version(profile_id: str, application_id: str,
                                          manifest_version: int):
        from services.applications.kit_manifest import (
            ApplicationKitManifestNotFound, ApplicationKitNotFound,
            get_application_kit_manifest_version,
        )
        try:
            return get_application_kit_manifest_version(
                store, profile_id, application_id, manifest_version)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestNotFound:
            raise HTTPException(
                404, {"code": "APPLICATION_KIT_MANIFEST_NOT_FOUND"}) from None

    return router
