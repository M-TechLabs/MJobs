"""Profile-scoped readback/save for MJ-REQ-125 source submission policy."""
from collections.abc import Mapping

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm.exc import NoResultFound

from apps.api.automation_global_switches import _profile_save_payload
from packages.domain.profile import SourceSubmissionPolicy
from packages.persistence.store import ProfileVersionConflict
from services.applications.configuration import configured_submission_policy
from services.automation.source_submission_policy import (
    resolve_source_submission_policy,
    source_submission_policy_for_profile,
)


class SourceSubmissionPolicyUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    expected_version: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
    )
    policy: SourceSubmissionPolicy

    @model_validator(mode="after")
    def require_full_policy(self):
        if self.policy.model_fields_set != frozenset({"sources", "unknown"}):
            raise ValueError("Provide sources and unknown policy rows")
        return self


def _external_submission_enabled() -> bool:
    try:
        return configured_submission_policy().external_submissions_enabled is True
    except Exception:
        return False


def create_source_submission_policy_router(store) -> APIRouter:
    router = APIRouter(tags=["source-submission-policy"])
    path = "/profiles/{profile_id}/source-submission-policy"

    @router.get(path)
    def read_policy(
            profile_id: str,
            provider: str | None = Query(default=None, max_length=128)):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        try:
            policy = source_submission_policy_for_profile(profile)
        except Exception:
            raise HTTPException(409, {
                "code": "SOURCE_SUBMISSION_POLICY_INVALID",
            }) from None
        response = {
            "profile_id": profile_id,
            "version": profile["version"],
            "policy": policy.model_dump(),
            "external_submission_enabled": _external_submission_enabled(),
        }
        if provider is not None:
            response["resolution"] = resolve_source_submission_policy(profile, provider)
        return response

    @router.put(path)
    def save_policy(profile_id: str, value: SourceSubmissionPolicyUpdate):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        if profile["version"] != value.expected_version:
            raise HTTPException(409, {"code": "SOURCE_SUBMISSION_POLICY_PROFILE_STALE"})

        preferences = profile.get("preferences")
        if preferences is not None and not isinstance(preferences, Mapping):
            raise HTTPException(409, {
                "code": "SOURCE_SUBMISSION_POLICY_INVALID",
            })
        payload = _profile_save_payload(profile)
        payload["preferences"] = {
            **(preferences or {}),
            "source_submission_policy": value.policy.model_dump(),
        }
        try:
            version = store.save_profile(
                payload,
                expected_version=value.expected_version,
                require_expected_version=True,
            )
        except ProfileVersionConflict:
            raise HTTPException(409, {
                "code": "SOURCE_SUBMISSION_POLICY_PROFILE_STALE",
            }) from None
        return {
            "profile_id": profile_id,
            "version": version,
            "policy": value.policy.model_dump(),
            "external_submission_enabled": _external_submission_enabled(),
        }

    return router
