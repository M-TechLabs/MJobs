"""Versioned, restrictive policy metadata for saved-search campaigns.

This module deliberately does not persist campaigns or schedule work.  The
existing saved-search row remains the source of truth; callers can add the
returned configuration to its durable snapshot.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence


CAMPAIGN_CONFIGURATION_SCHEMA_VERSION = 1
DOCUMENT_POLICY_MODES = frozenset({
    "APPROVED_PROFILE_ONLY",
    "USER_REQUESTED_REVIEWED_DRAFTS",
})
CAMPAIGN_LIMITS = ("hourly", "daily", "company")
MAX_CAMPAIGN_LIMIT = 100
MAX_GLOBAL_LIMIT = 10000
_VERSION_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_SETTINGS_FIELDS = {"document_policy", "automation_policy", "limits"}
_CONFIGURATION_FIELDS = {
    "schema_version", "configuration_version", "document_policy",
    "automation_policy", "limits",
}


def _json_value(value, *, depth=0):
    if depth > 12:
        raise ValueError("Campaign criteria are too deeply nested")
    if value is None or type(value) in (str, bool, int):
        if isinstance(value, str) and len(value) > 2000:
            raise ValueError("Campaign criteria contain oversized text")
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Campaign criteria contain a non-finite number")
        return value
    if isinstance(value, list):
        if len(value) > 200:
            raise ValueError("Campaign criteria contain too many values")
        return [_json_value(item, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        if len(value) > 200 or any(not isinstance(key, str) or not key for key in value):
            raise ValueError("Campaign criteria contain invalid fields")
        return {key: _json_value(item, depth=depth + 1) for key, item in value.items()}
    raise ValueError("Campaign criteria must contain JSON values only")


def _normalize_limits(value):
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or set(value) - set(CAMPAIGN_LIMITS):
        raise ValueError("Campaign limits contain unsupported fields")
    result = {}
    for key in CAMPAIGN_LIMITS:
        limit = value.get(key)
        if limit is not None and (type(limit) is not int or not 1 <= limit <= MAX_CAMPAIGN_LIMIT):
            raise ValueError(f"Campaign {key} limit must be a whole number from 1 to {MAX_CAMPAIGN_LIMIT}")
        result[key] = limit
    return result


def _normalize_global_limits(value):
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or set(value) - set(CAMPAIGN_LIMITS):
        raise ValueError("Global limits contain unsupported fields")
    result = {}
    for key in CAMPAIGN_LIMITS:
        limit = value.get(key)
        if limit is not None and (type(limit) is not int or not 0 <= limit <= MAX_GLOBAL_LIMIT):
            raise ValueError(
                f"Global {key} limit must be a whole number from 0 to {MAX_GLOBAL_LIMIT}",
            )
        result[key] = limit
    return result


def normalize_campaign_settings(value=None):
    """Validate user-editable policies; safety invariants are not user fields."""
    if value is None:
        value = {}
    if not isinstance(value, Mapping) or set(value) - _SETTINGS_FIELDS:
        raise ValueError("Campaign configuration contains unsupported fields")

    document = value.get("document_policy", {})
    if not isinstance(document, Mapping):
        raise ValueError("Campaign document policy is invalid")
    mode = document.get("mode", "APPROVED_PROFILE_ONLY")
    if (set(document) - {"mode", "require_user_review"}
            or not isinstance(mode, str)
            or mode not in DOCUMENT_POLICY_MODES
            or document.get("require_user_review", True) is not True):
        raise ValueError("Campaign document policy is invalid")
    document_policy = {"mode": mode, "require_user_review": True}

    automation = value.get("automation_policy", {})
    if (not isinstance(automation, Mapping)
            or set(automation) - {
                "allow_scheduled_discovery", "require_user_review", "external_submission_enabled",
            }
            or type(automation.get("allow_scheduled_discovery", False)) is not bool
            or automation.get("require_user_review", True) is not True
            or automation.get("external_submission_enabled", False) is not False):
        raise ValueError("Campaign automation policy is invalid")
    automation_policy = {
        "allow_scheduled_discovery": automation.get("allow_scheduled_discovery", False),
        "require_user_review": True,
        "external_submission_enabled": False,
    }
    return {
        "document_policy": document_policy,
        "automation_policy": automation_policy,
        "limits": _normalize_limits(value.get("limits")),
    }


def build_campaign_configuration(criteria, source_ids, settings=None):
    """Build a stable version from effective saved-search inputs and policies.

    Source order and mapping key order are non-semantic. Criteria list order is
    preserved because callers own its semantics. Display name and update time
    are intentionally excluded from the effective configuration version.
    """
    if not isinstance(criteria, Mapping):
        raise ValueError("Campaign criteria must be an object")
    if not isinstance(source_ids, Sequence) or isinstance(source_ids, (str, bytes)):
        raise ValueError("Campaign sources must be a list")
    if len(source_ids) > 100:
        raise ValueError("Campaign has too many sources")
    sources = []
    for source_id in source_ids:
        if (not isinstance(source_id, str) or not source_id.strip()
                or len(source_id) > 128 or source_id != source_id.strip()):
            raise ValueError("Campaign source identifier is invalid")
        if source_id in sources:
            raise ValueError("Campaign source identifiers must be unique")
        sources.append(source_id)
    sources.sort()

    # A persisted saved-search row carries only editable settings inside its
    # criteria object; exclude that metadata to avoid a digest cycle.
    clean_criteria = _json_value(dict(criteria))
    embedded = clean_criteria.pop("campaign_configuration", None)
    if settings is None and isinstance(embedded, Mapping) and set(embedded) == _CONFIGURATION_FIELDS:
        return validate_campaign_configuration(embedded, criteria=clean_criteria, source_ids=sources)
    normalized = normalize_campaign_settings(settings if settings is not None else embedded)
    clean_criteria = _json_value(clean_criteria)
    schedule = clean_criteria.get("scheduler")
    effective = {
        "schema_version": CAMPAIGN_CONFIGURATION_SCHEMA_VERSION,
        "criteria": clean_criteria,
        "source_ids": sources,
        "schedule": schedule,
        "limits": normalized["limits"],
        "document_policy": normalized["document_policy"],
        "automation_policy": normalized["automation_policy"],
    }
    encoded = json.dumps(
        effective, ensure_ascii=False, allow_nan=False,
        separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    if len(encoded) > 65_536:
        raise ValueError("Campaign configuration exceeds the supported size")
    digest = hashlib.sha256(encoded).hexdigest()
    return {
        "schema_version": CAMPAIGN_CONFIGURATION_SCHEMA_VERSION,
        "configuration_version": f"sha256:{digest}",
        **normalized,
    }


def validate_campaign_configuration(configuration, *, criteria, source_ids):
    """Validate a durable snapshot extension, including its effective digest."""
    if (not isinstance(configuration, Mapping)
            or set(configuration) != _CONFIGURATION_FIELDS
            or type(configuration.get("schema_version")) is not int
            or configuration["schema_version"] != CAMPAIGN_CONFIGURATION_SCHEMA_VERSION
            or not isinstance(configuration.get("configuration_version"), str)
            or not _VERSION_PATTERN.fullmatch(configuration["configuration_version"])):
        raise ValueError("Campaign configuration snapshot is invalid")
    # Validate the stored policies themselves before comparing values: Python
    # considers 0 == False and 1 == True, which is not valid JSON shape here.
    normalize_campaign_settings({
        "document_policy": configuration.get("document_policy"),
        "automation_policy": configuration.get("automation_policy"),
        "limits": configuration.get("limits"),
    })
    settings = {
        "document_policy": configuration.get("document_policy"),
        "automation_policy": {
            "allow_scheduled_discovery": (
                configuration.get("automation_policy", {}).get("allow_scheduled_discovery")
                if isinstance(configuration.get("automation_policy"), Mapping) else None
            ),
        },
        "limits": configuration.get("limits"),
    }
    expected = build_campaign_configuration(criteria, source_ids, settings)
    if dict(configuration) != expected:
        raise ValueError("Campaign configuration version or policy invariants do not match")
    return expected


def editable_campaign_settings(configuration, *, criteria, source_ids):
    """Recover editable policy fields from a validated versioned saved-search value."""
    validated = validate_campaign_configuration(configuration, criteria=criteria, source_ids=source_ids)
    return {
        "document_policy": validated["document_policy"],
        "automation_policy": {
            "allow_scheduled_discovery": validated["automation_policy"]["allow_scheduled_discovery"],
        },
        "limits": validated["limits"],
    }


def effective_campaign_actions(
    configuration, *, criteria, source_ids, global_allowed_actions, scheduler_enabled,
):
    """Intersect campaign discovery intent with current global and schedule gates."""
    if (not isinstance(configuration, Mapping)
            or type(scheduler_enabled) is not bool or not scheduler_enabled):
        return ()
    schedule = criteria.get("scheduler") if isinstance(criteria, Mapping) else None
    if not isinstance(schedule, Mapping) or schedule.get("enabled") is not True:
        return ()
    try:
        validated = validate_campaign_configuration(
            configuration, criteria=criteria, source_ids=source_ids,
        )
    except ValueError:
        return ()
    automation = validated["automation_policy"]
    if automation["allow_scheduled_discovery"] is not True:
        return ()
    if not isinstance(global_allowed_actions, (set, frozenset, list, tuple)):
        return ()
    # DISCOVER is the only campaign-level automation action. No configured
    # value can turn this policy into document generation or submission.
    return ("DISCOVER",) if "DISCOVER" in global_allowed_actions else ()


def effective_campaign_limits(campaign_limits, global_limits):
    """Combine campaign caps with current global caps; a campaign never raises one.

    Campaign caps are user-editable values from 1 to 100. Global deployment
    caps are from 0 to 10000; zero denies every admission, matching the
    established global safety-limit configuration.
    """
    campaign = _normalize_limits(campaign_limits)
    global_values = _normalize_global_limits(global_limits)
    return {
        key: (min(campaign[key], global_values[key])
              if campaign[key] is not None and global_values[key] is not None
              else campaign[key] if campaign[key] is not None else global_values[key])
        for key in CAMPAIGN_LIMITS
    }


__all__ = [
    "CAMPAIGN_CONFIGURATION_SCHEMA_VERSION", "CAMPAIGN_LIMITS",
    "DOCUMENT_POLICY_MODES", "MAX_CAMPAIGN_LIMIT", "MAX_GLOBAL_LIMIT",
    "build_campaign_configuration", "editable_campaign_settings", "effective_campaign_actions",
    "effective_campaign_limits", "normalize_campaign_settings",
    "validate_campaign_configuration",
]
