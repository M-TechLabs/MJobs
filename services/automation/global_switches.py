import hashlib
import json

from packages.domain.profile import AutomationGlobalSwitches


_SWITCH_NAMES = frozenset(AutomationGlobalSwitches.model_fields)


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


def require_global_switch(profile: dict, switch_name: str) -> None:
    if switch_name not in _SWITCH_NAMES:
        raise ValueError(f"Unknown automation switch: {switch_name}")

    preferences = profile.get("preferences") or {}
    switches = AutomationGlobalSwitches.model_validate(
        preferences.get("automation_switches") or {},
    )
    if getattr(switches, switch_name) is not True:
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
