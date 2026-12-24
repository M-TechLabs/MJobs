"""Optional, fail-closed automatic-application rule gate (MJ-REQ-149).

Disabled by default: unless ``MJOBS_APPLICATION_RULES_ENABLED`` is exactly
``true`` the gate returns ``None`` and no existing admission decision changes.
When enabled it can only *refuse*: it never grants or widens permission. Every
other gate (match/confidence, limits, intent, route, manual confirmation and the
OFF external-submission policy) still applies after it. Missing facts, an
unreadable fact source, invalid configuration, or any error all deny.

Facts come only from already-persisted job, match and company-preference rows;
nothing is fetched or inferred.
"""
from __future__ import annotations

import json
import math
import os

from sqlalchemy import select

from packages.domain.application_rules import (
    ApplicationRuleSettings, RuleConfigurationError, normalized_rules, validate_rules,
)
from packages.domain.safety import Decision
from packages.persistence import models as m
from services.applications.rule_engine import EXPERIENCE_LEVELS, evaluate_rules
from services.matching.company_preferences import _ACTION, _latest_by_company

ENABLED_SETTING_NAME = "MJOBS_APPLICATION_RULES_ENABLED"
RULES_SETTING_NAME = "MJOBS_APPLICATION_RULES_JSON"
MAX_RULES_JSON_BYTES = 16384

RULES_DENIED = "APPLICATION_RULES_DENIED"
RULES_UNAVAILABLE = "APPLICATION_RULES_UNAVAILABLE"
SOURCE_PROFILE = "PROFILE"
SOURCE_DEPLOYMENT = "DEPLOYMENT"
SOURCE_NONE = "NONE"
SOURCE_INVALID = "INVALID"
_UNSET = object()

_DISCLOSED_SALARY_SOURCES = frozenset({"EMPLOYER_PROVIDED", "SOURCE_PROVIDED"})
_CLEARANCE_REQUIRED_LEVELS = frozenset({
    "PUBLIC_TRUST", "SECRET", "TOP_SECRET", "TS_SCI", "OTHER"})
_REMOTE_TYPES = {"REMOTE_WORLDWIDE": True, "REMOTE_US": True, "REMOTE_COUNTRY": True,
                 "ONSITE": False, "HYBRID": False}


def _profile_rules(profile):
    """Return (selection, source); ``_UNSET`` selection means legacy env fallback."""
    if not isinstance(profile, dict):
        return _UNSET, None
    preferences = profile.get("preferences")
    if preferences is None:
        return _UNSET, None
    if not isinstance(preferences, dict):
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID")
    if "application_rules" not in preferences:
        return _UNSET, None
    try:
        settings = ApplicationRuleSettings.model_validate(preferences["application_rules"])
    except Exception as error:
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID") from error
    if settings.enabled:
        return validate_rules(settings.rules), SOURCE_PROFILE
    if settings.rules:
        # Explicitly saved but disabled; do not silently reactivate deployment rules.
        return None, SOURCE_NONE
    return _UNSET, None


def resolve_rules(environ=None, profile=None):
    """Resolve effective rules and their source; raises on invalid configuration."""
    selection, source = _profile_rules(profile)
    if selection is not _UNSET:
        return selection, source
    environment = os.environ if environ is None else environ
    enabled = environment.get(ENABLED_SETTING_NAME)
    if enabled in (None, "", "false"):
        return None, SOURCE_NONE
    if enabled != "true":
        raise RuleConfigurationError(f"{ENABLED_SETTING_NAME}_INVALID")
    raw = environment.get(RULES_SETTING_NAME)
    if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > MAX_RULES_JSON_BYTES:
        raise RuleConfigurationError(f"{RULES_SETTING_NAME}_INVALID")
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise RuleConfigurationError(f"{RULES_SETTING_NAME}_INVALID") from error
    return validate_rules(parsed), SOURCE_DEPLOYMENT


def load_rules(environ=None, profile=None):
    """Return validated rules, or ``None`` when disabled. Raises on bad config."""
    rules, _source = resolve_rules(environ, profile)
    return rules


def rule_configuration_status(profile, environ=None) -> dict:
    """Describe effective configuration without granting any permission."""
    try:
        rules, source = resolve_rules(environ, profile)
    except Exception:
        return {"active": True, "source": SOURCE_INVALID, "rules": [],
                "code": RULES_UNAVAILABLE}
    if rules is None:
        return {"active": False, "source": source, "rules": []}
    return {"active": True, "source": source,
            "rules": [dict(rule) for rule in normalized_rules(rules)]}


def _clearance_required(value):
    """Read the persisted ``{"level", "raw", "clause"}`` dict from discovery.

    ``NONE_STATED`` is the parser's explicit "no clearance text found" result and
    means not required. A missing, non-dict or unrecognised level is unknown.
    """
    level = value.get("level") if isinstance(value, dict) else None
    if level == "NONE_STATED":
        return False
    return True if level in _CLEARANCE_REQUIRED_LEVELS else None


def _number(value):
    if not (isinstance(value, (int, float)) and not isinstance(value, bool)):
        return None
    try:
        return value if math.isfinite(value) else None
    except (OverflowError, TypeError, ValueError):
        return None


def build_rule_facts(connection, application: dict, job: dict, match: dict) -> dict:
    return build_job_rule_facts(connection, application["profile_id"], job, match)


def build_job_rule_facts(connection, profile_id: str, job: dict, match: dict) -> dict:
    """Derive facts from persisted rows only; unknown/ambiguous values are ``None``."""
    attributes = job.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}
    # Only a disclosed annual USD minimum is comparable (same contract as the
    # Jobs salary filter): estimated, unsourced, foreign-currency, hourly or
    # malformed pay stays unknown.
    salary = (_number(attributes.get("salary_min"))
              if attributes.get("salary_period") == "YEAR"
              and attributes.get("salary_source") in _DISCLOSED_SALARY_SOURCES
              and attributes.get("salary_currency") == "USD" else None)
    if salary is not None and salary < 0:
        salary = None
    level = attributes.get("experience_level")
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp,
    ).where(m.audit.c.entity_id == profile_id,
            m.audit.c.action == _ACTION)).mappings().all()
    preference = _latest_by_company(rows).get(job["company_id"])
    return {
        "match_score": _number(match.get("score")),
        "remote": _REMOTE_TYPES.get(job.get("remote_type")),
        "salary": salary,
        "experience_level": level if level in EXPERIENCE_LEVELS else None,
        "blacklisted_company": (preference["status"] == "BLACKLISTED") if preference else False,
        "clearance_required": _clearance_required(attributes.get("clearance")),
    }


def _profile_rule_input(connection, profile_id):
    """Load only the persisted preference snapshot that gates rules."""
    version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id)).scalar_one_or_none()
    if version is None:
        return None
    contact = connection.execute(select(m.profile_versions.c.contact).where(
        m.profile_versions.c.profile_id == profile_id,
        m.profile_versions.c.version == version)).scalar_one_or_none()
    if not isinstance(contact, dict) or not isinstance(contact.get("preferences"), dict):
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID")
    return {"preferences": contact["preferences"]}


def evaluate_application_rules(connection, application: dict, job: dict, match: dict,
                               environ=None) -> Decision | None:
    """``None`` when disabled; otherwise ``Decision(False, ...)`` or ``Decision(True, ())``.

    An allowed result means only that the rules passed; the caller must keep
    applying every other submission gate.
    """
    # Preserve the application entry point's fail-closed behavior for bad inputs.
    try:
        return evaluate_job_rules(connection, application["profile_id"], job, match, environ)
    except Exception:
        return Decision(False, (RULES_UNAVAILABLE,))


def evaluate_job_rules(connection, profile_id: str, job: dict, match: dict,
                       environ=None) -> Decision | None:
    """Evaluate a review-only candidate before an application exists."""
    try:
        rules = load_rules(environ, profile=_profile_rule_input(connection, profile_id))
        if rules is None:
            return None
        decision = evaluate_rules(rules, build_job_rule_facts(connection, profile_id, job, match))
    except Exception:  # fail closed on any configuration, fact-source or engine error
        return Decision(False, (RULES_UNAVAILABLE,))
    if decision.allowed:
        return Decision(True, ())
    return Decision(False, (RULES_DENIED, *(
        f"APPLICATION_RULE_{o.rule_id}_{o.reason}" for o in decision.failed)))
