"""MJ-REQ-124 first-run default automation policy read model.

The six first-run defaults are derived from the existing profile and safety
defaults. This module is a review-only projection: final unattended submission
requires an explicit user opt-in and an independently enabled deployment
submission policy, and the deployment configuration cannot enable external
submission.
"""
from __future__ import annotations

from collections.abc import Mapping

from packages.domain.profile import AutomationGlobalSwitches, JobPreferences
from packages.domain.safety import Policy
from services.applications.configuration import configured_submission_policy


_SCHEMA_VERSION = 1


def _on_off(value: bool) -> str:
    return "ON" if value is True else "OFF"


def first_run_default_automation_policy() -> dict:
    """Return the six authoritative first-run default outcomes."""
    switches = AutomationGlobalSwitches()
    preferences = JobPreferences()
    deployment = configured_submission_policy({})
    final_user_opt_in = switches.auto_submit_enabled is True
    final_effective = final_user_opt_in and deployment.external_submissions_enabled is True
    return {
        "schema_version": _SCHEMA_VERSION,
        "discovery": _on_off(switches.discovery_enabled),
        # Deterministic scoring runs for every collected job and has no default opt-out.
        "scoring": "ON",
        # The normal prepare request defaults tailoring ON and always generates a cover letter.
        "resume_tailoring": "ON",
        "cover_letter_generation": "ON",
        "form_preparation": _on_off(preferences.form_preparation_enabled),
        "final_unattended_submission": _on_off(final_effective),
        "final_unattended_submission_requires_explicit_user_enablement": True,
        "final_unattended_submission_user_opt_in_default": _on_off(final_user_opt_in),
        "deployment_external_submission_policy": _on_off(
            deployment.external_submissions_enabled,
        ),
        "external_submission_enabled": deployment.external_submissions_enabled,
    }


def automation_policy_for_profile(
    profile: Mapping,
    submission_policy: Policy | None = None,
) -> dict:
    """Project the default and current profile automation policy without enabling submission."""
    if not isinstance(profile, Mapping):
        raise TypeError("profile must be a mapping")
    policy = configured_submission_policy({}) if submission_policy is None else submission_policy
    if not isinstance(policy, Policy):
        raise TypeError("submission_policy must be a Policy")
    preferences = profile.get("preferences")
    preferences = preferences if isinstance(preferences, Mapping) else {}
    switches = AutomationGlobalSwitches.model_validate(
        preferences.get("automation_switches") or {},
    )
    job_preferences = JobPreferences.model_validate(preferences)
    user_opted_in = switches.auto_submit_enabled is True
    deployment_enabled = policy.external_submissions_enabled is True
    active = not switches.paused
    effective_final = active and user_opted_in and deployment_enabled
    preparation_available = (
        active and switches.document_generation_enabled is True
        and switches.application_prep_enabled is True
    )
    reason = None
    if switches.paused:
        reason = "AUTOMATION_PAUSED"
    elif not effective_final:
        reason = (
            "EXTERNAL_SUBMISSION_DISABLED"
            if user_opted_in
            else "USER_OPT_IN_REQUIRED"
        )
    return {
        "schema_version": _SCHEMA_VERSION,
        "first_run_defaults": first_run_default_automation_policy(),
        "current": {
            "discovery": _on_off(active and switches.discovery_enabled),
            "scoring": _on_off(active),
            "resume_tailoring": _on_off(preparation_available),
            "cover_letter_generation": _on_off(preparation_available),
            "form_preparation": _on_off(
                active and job_preferences.form_preparation_enabled,
            ),
            "document_generation": _on_off(active and switches.document_generation_enabled),
            "application_preparation": _on_off(active and switches.application_prep_enabled),
            "final_unattended_submission": {
                "user_explicitly_enabled": user_opted_in,
                "deployment_submission_policy": _on_off(deployment_enabled),
                "effective": _on_off(effective_final),
                "reason": reason,
            },
        },
        "explicit_enablement_required": True,
        "external_submission_enabled": deployment_enabled,
    }


__all__ = [
    "automation_policy_for_profile",
    "first_run_default_automation_policy",
]
