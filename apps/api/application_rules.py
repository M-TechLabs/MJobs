"""Profile-owned automatic-application rule configuration (MJ-REQ-149)."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.domain.application_rules import ApplicationRuleSettings
from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict
from services.applications.rule_gate import rule_configuration_status
from services.applications.rule_receipts import list_receipts


class ApplicationRuleUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    expected_version: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
    )
    application_rules: ApplicationRuleSettings

    @model_validator(mode="after")
    def require_complete_settings(self):
        if self.application_rules.model_fields_set != frozenset({"enabled", "rules"}):
            raise ValueError("Provide enabled and rules")
        return self


def _profile_save_payload(profile: dict) -> dict:
    facts = [{
        "id": row.get("fact_id", row.get("id")),
        "text": row["text"],
        "source": row["source"],
        "verified": row["verified"],
        "user_approved": row["user_approved"],
        "confidence": row["confidence"],
        "kind": row.get("kind", "skill"),
    } for row in profile.get("facts", [])]
    return {
        key: profile[key]
        for key in ("id", "name", "email", "contact", "preferences", "answers")
    } | {"facts": facts}


def _stored_settings(profile: dict) -> ApplicationRuleSettings:
    preferences = profile.get("preferences") or {}
    if "application_rules" not in preferences:
        return ApplicationRuleSettings()
    try:
        return ApplicationRuleSettings.model_validate(preferences["application_rules"])
    except Exception:
        raise HTTPException(409, {"code": "APPLICATION_RULES_PROFILE_INVALID"}) from None


def _read_response(profile: dict) -> dict:
    return {
        "profile_id": profile["id"],
        "version": profile["version"],
        "application_rules": _stored_settings(profile).model_dump(),
        "effective": rule_configuration_status(profile),
        "external_submission_enabled": False,
    }


def create_application_rules_router(store) -> APIRouter:
    router = APIRouter(tags=["application-rules"])
    path = "/profiles/{profile_id}/application-rules"

    @router.get(path)
    def read_rules(profile_id: str):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        return _read_response(profile)

    @router.get(path + "/receipts")
    def read_rule_receipts(
            profile_id: str,
            application_id: str | None = None,
            limit: int = Query(default=20, ge=1, le=100),
    ):
        try:
            store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        with store.engine.connect() as connection:
            if application_id is not None:
                owned = connection.execute(select(m.applications.c.id).where(
                    m.applications.c.id == application_id,
                    m.applications.c.profile_id == profile_id,
                )).scalar_one_or_none()
                if owned is None:
                    raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"})
            receipts = list_receipts(
                connection, profile_id, application_id=application_id, limit=limit)
        return {
            "profile_id": profile_id,
            "application_id": application_id,
            "receipts": receipts,
            "external_submission_enabled": False,
        }

    @router.put(path)
    def save_rules(profile_id: str, value: ApplicationRuleUpdate):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        if profile["version"] != value.expected_version:
            raise HTTPException(409, {"code": "APPLICATION_RULES_PROFILE_STALE"})
        payload = _profile_save_payload(profile)
        preferences = {
            **(profile.get("preferences") or {}),
            "application_rules": value.application_rules.model_dump(),
        }
        payload["preferences"] = preferences
        try:
            version = store.save_profile(
                payload,
                expected_version=value.expected_version,
                require_expected_version=True,
            )
        except ProfileVersionConflict:
            raise HTTPException(409, {
                "code": "APPLICATION_RULES_PROFILE_STALE",
            }) from None
        return _read_response({
            **profile, "version": version, "preferences": preferences,
        })

    return router
