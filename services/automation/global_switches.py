from packages.domain.profile import AutomationGlobalSwitches


_SWITCH_NAMES = frozenset(AutomationGlobalSwitches.model_fields)


class GlobalAutomationSwitchDisabled(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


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
