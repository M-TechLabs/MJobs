"""Fail-closed application gates for the MJ-REQ-125 source submission policy.

This module is the production consumer of the profile's
``source_submission_policy``. It wraps the existing resolution helper so a
malformed or unavailable profile policy always denies instead of granting:

* :func:`evaluate_source_autofill` is checked before any browser form filling.
* :func:`evaluate_source_autosubmit` is checked by external submission
  admission in addition to the deployment, global-switch and per-job gates.

Neither decision writes state or talks to a provider. An allowed decision only
means this policy row permits the action; every existing safety gate remains in
force.
"""
from __future__ import annotations

from collections.abc import Mapping

from packages.domain.safety import Decision
from services.automation.source_submission_policy import (
    resolve_source_submission_policy,
)

SOURCE_AUTOFILL_DISABLED = "SOURCE_AUTOFILL_DISABLED"
SOURCE_AUTOSUBMIT_DISABLED = "SOURCE_AUTOSUBMIT_DISABLED"
SOURCE_SUBMISSION_POLICY_INVALID = "SOURCE_SUBMISSION_POLICY_INVALID"


def _resolved(profile, provider, *, external_submissions_enabled=None, environ=None):
    if not isinstance(profile, Mapping):
        return None
    preferences = profile.get("preferences")
    if preferences is not None and not isinstance(preferences, Mapping):
        return None
    try:
        resolved = resolve_source_submission_policy(
            profile,
            provider,
            external_submissions_enabled=external_submissions_enabled,
            environ=environ,
        )
    except Exception:
        return None
    if not isinstance(resolved, Mapping):
        return None
    if (resolved.get("matched") not in {"PROVIDER", "UNKNOWN", "INVALID_POLICY"}
            or type(resolved.get("autofill")) is not bool
            or type(resolved.get("autosubmit")) is not bool
            or type(resolved.get("autosubmit_authorized")) is not bool
            or not isinstance(resolved.get("reasons"), list)
            or any(not isinstance(reason, str) or not reason
                   for reason in resolved["reasons"])):
        return None
    return resolved


def evaluate_source_autofill(profile, provider) -> Decision:
    """Return whether automatic form filling is permitted for ``provider``."""
    resolved = _resolved(profile, provider)
    if resolved is None or resolved.get("matched") == "INVALID_POLICY":
        return Decision(False, (SOURCE_SUBMISSION_POLICY_INVALID,))
    if resolved.get("autofill") is not True:
        return Decision(False, (SOURCE_AUTOFILL_DISABLED,))
    return Decision(True, ())


def evaluate_source_autosubmit(
        profile, provider, *,
        external_submissions_enabled: bool | None = None,
        environ=None) -> Decision:
    """Return whether submission is authorized for ``provider`` under the policy.

    The row's ``autosubmit`` preference is necessary but not sufficient: the
    resolved decision also requires the profile's global Auto Submit switch and
    the deployment external-submission gate. Unknown providers use the
    fail-closed ``unknown`` row. Invalid or unreadable policy data denies.
    """
    resolved = _resolved(
        profile,
        provider,
        external_submissions_enabled=external_submissions_enabled,
        environ=environ,
    )
    if resolved is None or resolved.get("matched") == "INVALID_POLICY":
        return Decision(False, (SOURCE_SUBMISSION_POLICY_INVALID,))
    if resolved.get("autosubmit") is not True:
        return Decision(False, (SOURCE_AUTOSUBMIT_DISABLED,))
    if resolved.get("autosubmit_authorized") is True:
        return Decision(True, ())
    reasons = resolved.get("reasons")
    if (not isinstance(reasons, list) or not reasons
            or any(not isinstance(reason, str) or not reason for reason in reasons)):
        return Decision(False, (SOURCE_AUTOSUBMIT_DISABLED,))
    return Decision(False, tuple(reasons))
