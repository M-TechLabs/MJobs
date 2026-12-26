from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm.exc import NoResultFound

from packages.domain.profile import AutomationGlobalSwitches
from packages.persistence.store import ProfileVersionConflict
from services.automation.default_policy import automation_policy_for_profile
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled, automation_switches_version, require_global_switch,
)


class AutomationSwitchUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    expected_version: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$",
    )
    switches: AutomationGlobalSwitches

    @model_validator(mode="after")
    def require_all_switches(self):
        if self.switches.model_fields_set | {"paused"} != set(AutomationGlobalSwitches.model_fields):
            raise ValueError("Provide all six automation switches")
        return self


def require_profile_automation_switch(profile: dict, switch_name: str) -> None:
    try:
        require_global_switch(profile, switch_name)
    except GlobalAutomationSwitchDisabled as error:
        raise HTTPException(409, {"code": error.code}) from None


def require_company_discovery_profile(store, profile_id: str) -> dict:
    """Load the named profile and refuse when its Company Discovery switch is OFF.

    An unknown profile keeps the monitoring contract's existing 409
    MONITOR_PROFILE_REQUIRED (verify tests and the service already return it), so
    it is never confused with an existing profile that is unassociated (409
    MONITOR_VERIFY_SOURCE_OUT_OF_SCOPE) or switched OFF (409 AUTOMATION_*_DISABLED).
    """
    try:
        profile = store.profile(profile_id)
    except NoResultFound:
        raise HTTPException(409, {"code": "MONITOR_PROFILE_REQUIRED"}) from None
    require_profile_automation_switch(profile, "company_discovery_enabled")
    return profile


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


def create_automation_global_switches_router(store) -> APIRouter:
    router = APIRouter(tags=["automation-global-switches"])
    path = "/profiles/{profile_id}/automation-switches"

    @router.get(path)
    def read_switches(profile_id: str):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        preferences = profile.get("preferences") or {}
        switches = AutomationGlobalSwitches.model_validate(
            preferences.get("automation_switches") or {},
        )
        return {
            "profile_id": profile_id,
            "version": automation_switches_version(
                profile_id, profile["version"], switches.model_dump(),
            ),
            "switches": switches.model_dump(),
            "automation_policy": automation_policy_for_profile(profile),
        }

    @router.put(path)
    def save_switches(profile_id: str, value: AutomationSwitchUpdate):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        preferences = profile.get("preferences") or {}
        current_switches = AutomationGlobalSwitches.model_validate(
            preferences.get("automation_switches") or {},
        ).model_dump()
        current_version = automation_switches_version(
            profile_id, profile["version"], current_switches,
        )
        if current_version != value.expected_version:
            raise HTTPException(409, {"code": "AUTOMATION_SWITCH_PROFILE_STALE"})

        # Six-switch clients may edit preferences but cannot implicitly resume.
        if "paused" not in value.switches.model_fields_set:
            value.switches.paused = current_switches.get("paused", False)
        payload = _profile_save_payload(profile)
        payload["preferences"] = {
            **(profile.get("preferences") or {}),
            "automation_switches": value.switches.model_dump(),
        }
        try:
            profile_version = store.save_profile(
                payload,
                expected_version=profile["version"],
                require_expected_version=True,
                expected_automation_version=value.expected_version,
            )
        except ProfileVersionConflict:
            raise HTTPException(409, {
                "code": "AUTOMATION_SWITCH_PROFILE_STALE",
            }) from None
        return {
            "profile_id": profile_id,
            "version": automation_switches_version(
                profile_id, profile_version, value.switches.model_dump(),
            ),
            "switches": value.switches.model_dump(),
            "automation_policy": automation_policy_for_profile({
                **profile,
                "preferences": {
                    **(profile.get("preferences") or {}),
                    "automation_switches": value.switches.model_dump(),
                },
            }),
        }

    return router
