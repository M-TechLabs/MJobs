"""Explicit AI Processing opt-in for fixtures that exercise AI evaluation (MJ-REQ-152).

The product default stays OFF. Tests that admit AI evaluation must opt in here so
the switch, not a missing fixture, is the only reason a refusal could occur.
"""
from copy import deepcopy

AI_PROCESSING_ON = {
    "discovery_enabled": True,
    "company_discovery_enabled": True,
    "ai_processing_enabled": True,
    "document_generation_enabled": True,
    "application_prep_enabled": True,
    "auto_submit_enabled": False,
}


def with_ai_processing(profile):
    """Return a deep copy of a profile dict with AI Processing explicitly ON."""
    opted_in = deepcopy(profile)
    opted_in["preferences"] = {
        **(opted_in.get("preferences") or {}),
        "automation_switches": dict(AI_PROCESSING_ON),
    }
    return opted_in
