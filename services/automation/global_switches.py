import hashlib
import json

from packages.domain.profile import AutomationGlobalSwitches
from sqlalchemy.orm.exc import NoResultFound


_SWITCH_NAMES = frozenset(AutomationGlobalSwitches.model_fields) - {"paused"}
_OPERATION_SWITCHES = {
    "AI_EVALUATE_QUEUED": ("ai_processing_enabled",),
    "PREPARE": ("application_prep_enabled", "document_generation_enabled"),
    "RESUME_EXTRACT_QUEUED": ("document_generation_enabled",),
    "UPLOADED_RESUME_COMPARE_QUEUED": ("document_generation_enabled",),
    "COMPANY_SOURCE_REFRESH": ("company_discovery_enabled",),
    "COMPANY_DISCOVER": ("company_discovery_enabled",),
}


class GlobalAutomationSwitchDisabled(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def discovery_profile_enabled(profile: dict) -> bool:
    """Fail-closed predicate: an OFF Discovery switch pauses scheduled saved-search work."""
    try:
        require_global_switch(profile, "discovery_enabled")
    except GlobalAutomationSwitchDisabled:
        return False
    return True


def company_discovery_profile_enabled(profile: dict) -> bool:
    """Fail-closed predicate used by schedulers that must skip OFF profiles."""
    try:
        require_global_switch(profile, "company_discovery_enabled")
    except GlobalAutomationSwitchDisabled:
        return False
    return True


def _operation_profile_ids(operation: dict) -> list[str]:
    kind = operation.get("kind")
    params = operation.get("params")
    if not isinstance(params, dict):
        return []
    if kind in {"AI_EVALUATE_QUEUED", "PREPARE"}:
        profile_ids = {
            profile_id for profile_id in (
                params.get("profile_id"), operation.get("entity_id"),
            ) if isinstance(profile_id, str) and profile_id
        }
        return sorted(profile_ids)
    if kind in {"RESUME_EXTRACT_QUEUED", "UPLOADED_RESUME_COMPARE_QUEUED"}:
        profile_id = params.get("profile_id")
        return [profile_id] if isinstance(profile_id, str) and profile_id else []
    if kind == "COMPANY_SOURCE_REFRESH":
        profile_ids = set()
        listed = params.get("profile_ids")
        if isinstance(listed, list):
            profile_ids.update(
                profile_id for profile_id in listed
                if isinstance(profile_id, str) and profile_id
            )
        profile_id = params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            profile_ids.add(profile_id)
        verification = params.get("verification")
        if isinstance(verification, dict):
            profile_id = verification.get("profile_id")
            if isinstance(profile_id, str) and profile_id:
                profile_ids.add(profile_id)
        return sorted(profile_ids)
    if kind == "COMPANY_DISCOVER":
        profile_ids = set()
        profile_id = params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            profile_ids.add(profile_id)
        listed = params.get("profile_ids")
        if isinstance(listed, list):
            profile_ids.update(
                profile_id for profile_id in listed
                if isinstance(profile_id, str) and profile_id
            )
        return sorted(profile_ids)
    return []


def require_operation_global_switches(store, operation: dict) -> None:
    """Fail closed when a queued operation's profile switch is OFF at execution time."""
    switch_names = _OPERATION_SWITCHES.get(operation.get("kind"))
    if switch_names is None:
        return
    profile_ids = _operation_profile_ids(operation)
    if not profile_ids:
        # Without a profile binding, a profile-scoped switch cannot be proven
        # ON for this switch-governed operation. Fail closed before any work.
        code = switch_names[0].removesuffix("_enabled").upper()
        raise GlobalAutomationSwitchDisabled(
            f"AUTOMATION_{code}_DISABLED",
        )
    for profile_id in profile_ids:
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            code = switch_names[0].removesuffix("_enabled").upper()
            raise GlobalAutomationSwitchDisabled(
                f"AUTOMATION_{code}_DISABLED",
            ) from None
        except Exception:
            raise GlobalAutomationSwitchDisabled(
                "AUTOMATION_SWITCH_STATE_INVALID",
            ) from None
        for switch_name in switch_names:
            try:
                require_global_switch(profile, switch_name)
            except GlobalAutomationSwitchDisabled:
                raise
            except Exception:
                code = switch_name.removesuffix("_enabled").upper()
                raise GlobalAutomationSwitchDisabled(
                    f"AUTOMATION_{code}_DISABLED",
                ) from None


def require_global_switch(profile: dict, switch_name: str) -> None:
    if switch_name not in _SWITCH_NAMES:
        raise ValueError(f"Unknown automation switch: {switch_name}")

    preferences = profile.get("preferences") or {}
    switches = AutomationGlobalSwitches.model_validate(
        preferences.get("automation_switches") or {},
    )
    # Use each queue's existing deferral code so claimed work remains resumable.
    if switches.paused or getattr(switches, switch_name) is not True:
        code = switch_name.removesuffix("_enabled").upper()
        raise GlobalAutomationSwitchDisabled(
            f"AUTOMATION_{code}_DISABLED",
        )

    if (switch_name == "company_discovery_enabled"
            and (preferences.get("company_discovery") or {}).get(
                "company_discovery_enabled", True,
            ) is not True):
        raise GlobalAutomationSwitchDisabled("COMPANY_DISCOVERY_DISABLED")


def automation_switches_version(profile_id: str, profile_version: str, switches) -> str:
    """Return an opaque optimistic-concurrency token for profile automation switches."""
    if (not isinstance(profile_id, str) or not profile_id
            or not isinstance(profile_version, str) or not profile_version):
        raise ValueError("Automation switch version identity is invalid")
    normalized = AutomationGlobalSwitches.model_validate(switches or {}).model_dump()
    encoded = json.dumps(
        [profile_id, profile_version, normalized],
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
