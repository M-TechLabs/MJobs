"""Application Kit manifest preview, preparation and persisted-version endpoints."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ApplicationAnswerItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    text: str = Field(min_length=1, max_length=10000)
    answer_id: str | None = Field(default=None, min_length=1, max_length=128)
    reviewed: bool

    @model_validator(mode='after')
    def explicit_review_and_text(self):
        if not self.reviewed or not self.question.strip() or not self.text.strip():
            raise ValueError('Every answer must contain user text and deliberate review')
        return self


class ApplicationKitGenerationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    generate: Literal[True]
    expected_profile_version: str | None = Field(default=None, min_length=1, max_length=128)
    expected_manifest_version: int | None = Field(default=None, ge=1)
    answers: list[ApplicationAnswerItem] = Field(default_factory=list, max_length=100)


def create_application_kit_manifest_router(store, output_dir, application_registry) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/application-kit-manifest")
    def application_kit_manifest(profile_id: str, application_id: str):
        from services.applications.kit_manifest import (
            ApplicationKitManifestMismatch, ApplicationKitNotFound,
            build_application_kit_manifest_for_application,
        )
        try:
            return build_application_kit_manifest_for_application(
                store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestMismatch:
            raise HTTPException(
                409, {"code": "APPLICATION_KIT_MANIFEST_CHANGED"}) from None

    @router.post("/profiles/{profile_id}/applications/{application_id}/application-kit-manifest")
    def prepare_application_kit_manifest(profile_id: str, application_id: str,
                                          value: ApplicationKitGenerationInput | None = None):
        """Persist an immutable kit manifest version; identical retries reuse it."""
        from services.applications.kit_manifest import (
            ApplicationKitNotFound, generate_application_kit,
            ApplicationKitManifestMismatch,
            prepare_application_kit_manifest_for_application,
        )
        from services.automation.global_switches import GlobalAutomationSwitchDisabled
        from services.documents.errors import PreparationError
        try:
            if value is not None:
                return generate_application_kit(
                    store, profile_id, application_id, output_dir, answers=value.answers,
                    expected_profile_version=value.expected_profile_version,
                    expected_manifest_version=value.expected_manifest_version,
                    application_registry=application_registry)
            return prepare_application_kit_manifest_for_application(
                store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestMismatch:
            raise HTTPException(
                409, {"code": "APPLICATION_KIT_MANIFEST_CHANGED"}) from None
        except (GlobalAutomationSwitchDisabled, PreparationError) as error:
            raise HTTPException(409, {"code": error.code}) from None

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}/application-kit-manifests/latest"
    )
    def latest_application_kit_manifest(profile_id: str, application_id: str):
        from services.applications.kit_manifest import (
            ApplicationKitManifestMismatch, ApplicationKitManifestNotFound,
            ApplicationKitNotFound,
            get_latest_application_kit_manifest,
        )
        try:
            return get_latest_application_kit_manifest(store, profile_id, application_id)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestMismatch:
            raise HTTPException(
                409, {"code": "APPLICATION_KIT_MANIFEST_CHANGED"}) from None
        except ApplicationKitManifestNotFound:
            raise HTTPException(
                404, {"code": "APPLICATION_KIT_MANIFEST_NOT_FOUND"}) from None

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}/application-kit-manifests/{manifest_version}"
    )
    def application_kit_manifest_version(profile_id: str, application_id: str,
                                          manifest_version: int):
        from services.applications.kit_manifest import (
            ApplicationKitManifestMismatch, ApplicationKitManifestNotFound,
            ApplicationKitNotFound,
            get_application_kit_manifest_version,
        )
        try:
            return get_application_kit_manifest_version(
                store, profile_id, application_id, manifest_version)
        except ApplicationKitNotFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
        except ApplicationKitManifestMismatch:
            raise HTTPException(
                409, {"code": "APPLICATION_KIT_MANIFEST_CHANGED"}) from None
        except ApplicationKitManifestNotFound:
            raise HTTPException(
                404, {"code": "APPLICATION_KIT_MANIFEST_NOT_FOUND"}) from None

    @router.get(
        "/profiles/{profile_id}/applications/{application_id}/application-kit-manifests/{manifest_version}/follow-up"
    )
    def application_kit_follow_up(profile_id: str, application_id: str, manifest_version: int):
        from services.applications.kit_manifest import (
            ApplicationKitManifestMismatch, ApplicationKitManifestNotFound,
            ApplicationKitNotFound, read_kit_follow_up,
        )
        try:
            content = read_kit_follow_up(store, profile_id, application_id, manifest_version)
        except (ApplicationKitNotFound, ApplicationKitManifestNotFound):
            raise HTTPException(404, {"code": "APPLICATION_KIT_FOLLOW_UP_NOT_FOUND"}) from None
        except ApplicationKitManifestMismatch:
            raise HTTPException(
                409, {"code": "APPLICATION_KIT_MANIFEST_CHANGED"}) from None
        except ValueError:
            raise HTTPException(409, {"code": "APPLICATION_KIT_FOLLOW_UP_CHANGED"}) from None
        return Response(content, media_type="text/plain", headers={
            "Content-Disposition": f'attachment; filename="follow-up-kit-v{manifest_version}.txt"',
            "Cache-Control": "no-store",
        })

    return router
