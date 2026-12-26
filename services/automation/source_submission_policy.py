"""Resolve the profile's MJ-REQ-125 source-specific submission policy.

The stored table is a user preference, not submission consent. Resolution
separates the configured ``autofill``/``autosubmit`` values from the effective
authorization, which still requires the profile's global Auto Submit switch and
the deployment submission policy (external submission is always OFF by default).
Malformed stored data fails closed to autofill/autosubmit disabled.
"""
from __future__ import annotations

import re
from collections.abc import Mapping

from packages.domain.profile import (
    AutomationGlobalSwitches,
    SourceSubmissionPolicy,
    SourceSubmissionRule,
)
from services.applications.configuration import configured_submission_policy

_PROVIDER_KEY = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_FAIL_CLOSED = SourceSubmissionRule(autofill=False, autosubmit=False)


def normalize_source_provider(provider: object) -> str | None:
    """Return the canonical provider id, or ``None`` for the unknown row."""
    if not isinstance(provider, str) or not provider.isascii():
        return None
    key = provider.strip().casefold()
    if key == "unknown" or not _PROVIDER_KEY.fullmatch(key):
        return None
    return key


def source_submission_policy_for_profile(profile: Mapping) -> SourceSubmissionPolicy:
    """Read a validated policy from profile preferences with spec defaults."""
    if not isinstance(profile, Mapping):
        raise ValueError("SOURCE_SUBMISSION_POLICY_INVALID")
    preferences = profile.get("preferences")
    if preferences is None:
        return SourceSubmissionPolicy()
    if not isinstance(preferences, Mapping):
        raise ValueError("SOURCE_SUBMISSION_POLICY_INVALID")
    if "source_submission_policy" not in preferences:
        return SourceSubmissionPolicy()
    stored = preferences["source_submission_policy"]
    if not isinstance(stored, Mapping):
        # Present-but-non-mapping values (null, [], "", false, 0) must fail
        # closed instead of falling back to the permissive defaults via "or {}".
        raise ValueError("SOURCE_SUBMISSION_POLICY_INVALID")
    return SourceSubmissionPolicy.model_validate(stored)


def _global_switches(profile: Mapping) -> AutomationGlobalSwitches | None:
    preferences = profile.get("preferences") if isinstance(profile, Mapping) else None
    if not isinstance(preferences, Mapping):
        return None
    try:
        return AutomationGlobalSwitches.model_validate(
            preferences.get("automation_switches") or {},
        )
    except Exception:
        return None


def resolve_source_submission_policy(
        profile: Mapping, provider: object, *,
        external_submissions_enabled: bool | None = None,
        environ=None) -> dict[str, object]:
    """Return the configured row plus the effective gate for one provider."""
    try:
        policy = source_submission_policy_for_profile(profile)
    except Exception:
        policy = None

    if policy is None:
        rule = _FAIL_CLOSED
        matched = "INVALID_POLICY"
        key = normalize_source_provider(provider)
    else:
        key = normalize_source_provider(provider)
        configured = policy.sources.get(key) if key is not None else None
        if configured is None:
            rule = policy.unknown
            matched = "UNKNOWN"
        else:
            rule = configured
            matched = "PROVIDER"

    switches = _global_switches(profile)
    global_auto_submit = bool(switches and not switches.paused and switches.auto_submit_enabled is True)
    if external_submissions_enabled is None:
        try:
            external = configured_submission_policy(
                environ,
            ).external_submissions_enabled is True
        except Exception:
            external = False
    else:
        external = external_submissions_enabled is True

    reasons: list[str] = []
    if matched == "INVALID_POLICY":
        reasons.append("SOURCE_SUBMISSION_POLICY_INVALID")
    if rule.autosubmit:
        if not global_auto_submit:
            reasons.append("AUTOMATION_AUTO_SUBMIT_DISABLED")
        if not external:
            reasons.append("EXTERNAL_SUBMISSION_DISABLED")
    authorized = bool(rule.autosubmit and global_auto_submit and external)
    return {
        "provider": key if key is not None else "unknown",
        "matched": matched,
        "autofill": bool(rule.autofill),
        "autosubmit": bool(rule.autosubmit),
        "autosubmit_authorized": authorized,
        "reasons": reasons,
    }


def source_autofill_allowed(profile: Mapping, provider: object) -> bool:
    """Policy decision for autofill only; callers keep all existing gates."""
    return bool(resolve_source_submission_policy(profile, provider)["autofill"])


def source_autosubmit_authorized(
        profile: Mapping, provider: object, *,
        external_submissions_enabled: bool | None = None,
        environ=None) -> bool:
    """True only when the source row and every global submission gate allow it."""
    return bool(resolve_source_submission_policy(
        profile, provider,
        external_submissions_enabled=external_submissions_enabled,
        environ=environ,
    )["autosubmit_authorized"])
