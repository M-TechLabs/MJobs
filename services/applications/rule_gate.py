"""Optional, fail-closed automatic-application rule gate (MJ-REQ-149).

Disabled by default: unless ``MJOBS_APPLICATION_RULES_ENABLED`` is exactly
``true`` the gate returns ``None`` and no existing admission decision changes.
When enabled it can only *refuse*: it never grants or widens permission. Every
other gate (match/confidence, limits, intent, route, manual confirmation and the
OFF external-submission policy) still applies after it. Missing facts, an
unreadable fact source, invalid configuration, or any error all deny.

Deployment rules are a floor. Rules saved on a profile are an additional layer
that must also pass, so they can tighten but never replace, loosen or disable
the deployment rules.

Facts come only from already-persisted job, match and company-preference rows;
nothing is fetched or inferred.

When rules are active, each decision on a persisted application is recorded as
an append-only audit receipt (``services.applications.rule_receipts``). A
receipt write failure denies fail-closed; disabled rules write nothing.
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
from services.applications.rule_receipts import (
    DECISION_ALLOWED,
    DECISION_DENIED,
    DECISION_UNAVAILABLE,
    receipt_context,
    write_receipt,
)
from services.matching.company_preferences import _ACTION, _latest_by_company

ENABLED_SETTING_NAME = "MJOBS_APPLICATION_RULES_ENABLED"
RULES_SETTING_NAME = "MJOBS_APPLICATION_RULES_JSON"
MAX_RULES_JSON_BYTES = 16384

RULES_DENIED = "APPLICATION_RULES_DENIED"
RULES_UNAVAILABLE = "APPLICATION_RULES_UNAVAILABLE"
SOURCE_PROFILE = "PROFILE"
SOURCE_DEPLOYMENT = "DEPLOYMENT"
SOURCE_BOTH = "DEPLOYMENT_AND_PROFILE"
SOURCE_NONE = "NONE"
SOURCE_INVALID = "INVALID"

_DISCLOSED_SALARY_SOURCES = frozenset({"EMPLOYER_PROVIDED", "SOURCE_PROVIDED"})
_CLEARANCE_REQUIRED_LEVELS = frozenset({
    "PUBLIC_TRUST", "SECRET", "TOP_SECRET", "TS_SCI", "OTHER"})
_REMOTE_TYPES = {"REMOTE_WORLDWIDE": True, "REMOTE_US": True, "REMOTE_COUNTRY": True,
                 "ONSITE": False, "HYBRID": False}


def _profile_rules(profile):
    """Return the saved, enabled profile rules, or ``None`` when there are none."""
    if not isinstance(profile, dict):
        return None
    preferences = profile.get("preferences")
    if preferences is None:
        return None
    if not isinstance(preferences, dict):
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID")
    if "application_rules" not in preferences:
        return None
    try:
        settings = ApplicationRuleSettings.model_validate(preferences["application_rules"])
    except Exception as error:
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID") from error
    return validate_rules(settings.rules) if settings.enabled else None


def _deployment_rules(environ):
    """Return the deployment rules, or ``None`` when the deployment has none."""
    environment = os.environ if environ is None else environ
    enabled = environment.get(ENABLED_SETTING_NAME)
    if enabled in (None, "", "false"):
        return None
    if enabled != "true":
        raise RuleConfigurationError(f"{ENABLED_SETTING_NAME}_INVALID")
    raw = environment.get(RULES_SETTING_NAME)
    if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > MAX_RULES_JSON_BYTES:
        raise RuleConfigurationError(f"{RULES_SETTING_NAME}_INVALID")
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise RuleConfigurationError(f"{RULES_SETTING_NAME}_INVALID") from error
    return validate_rules(parsed)


def _resolve_labeled_rules(environ=None, profile=None):
    """Return ``((layer_source, rules), ...), source``; raises on bad config."""
    deployment = _deployment_rules(environ)
    saved = _profile_rules(profile)
    layers = []
    if deployment is not None:
        layers.append((SOURCE_DEPLOYMENT, deployment))
    if saved is not None:
        layers.append((SOURCE_PROFILE, saved))
    if deployment is not None:
        source = SOURCE_DEPLOYMENT if saved is None else SOURCE_BOTH
    else:
        source = SOURCE_NONE if saved is None else SOURCE_PROFILE
    return tuple(layers), source


def resolve_rules(environ=None, profile=None):
    """Return ``(layers, source)``; every layer must pass. Raises on bad config.

    Layers stay separate (deployment first) because rule ids are only unique
    within one layer, and so that neither layer can override the other.
    """
    labeled, source = _resolve_labeled_rules(environ, profile)
    return tuple(rules for _layer, rules in labeled), source


def load_rules(environ=None, profile=None):
    """Return the validated rule layers, or ``None`` when no rules apply."""
    layers, _source = resolve_rules(environ, profile)
    return layers or None


def rule_configuration_status(profile, environ=None) -> dict:
    """Describe effective configuration without granting any permission."""
    try:
        layers, source = resolve_rules(environ, profile)
    except Exception:
        return {"active": True, "source": SOURCE_INVALID, "rules": [],
                "code": RULES_UNAVAILABLE}
    return {"active": bool(layers), "source": source,
            "rules": [dict(rule) for rules in layers for rule in normalized_rules(rules)]}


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


def _profile_snapshot(connection, profile_id):
    """Return ``(version, profile_input)``; raises on an unreadable snapshot."""
    version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id)).scalar_one_or_none()
    if version is None:
        return None, None
    contact = connection.execute(select(m.profile_versions.c.contact).where(
        m.profile_versions.c.profile_id == profile_id,
        m.profile_versions.c.version == version)).scalar_one_or_none()
    if not isinstance(contact, dict) or not isinstance(contact.get("preferences"), dict):
        raise RuleConfigurationError("APPLICATION_RULES_PROFILE_INVALID")
    return version, {"preferences": contact["preferences"]}


def _unavailable_receipt(source, profile_version):
    return {
        "profile_version": profile_version,
        "source": source,
        "decision": DECISION_UNAVAILABLE,
        "outcomes": [],
        "reason_codes": [RULES_UNAVAILABLE],
    }


def _evaluate_job_rules_detail(connection, profile_id, job, match, environ):
    """Return ``(decision_or_none, receipt_or_none)`` for one candidate."""
    try:
        profile_version, profile_input = _profile_snapshot(connection, profile_id)
        layers, source = _resolve_labeled_rules(environ, profile_input)
    except Exception:
        return (Decision(False, (RULES_UNAVAILABLE,)),
                _unavailable_receipt(SOURCE_INVALID, None))
    if not layers:
        return None, None
    outcomes = []
    failed = []
    try:
        facts = build_job_rule_facts(connection, profile_id, job, match)
        for layer_source, rules in layers:
            result = evaluate_rules(rules, facts)
            for outcome in result.outcomes:
                outcomes.append({
                    "rule_id": outcome.rule_id,
                    "layer": layer_source,
                    "passed": outcome.passed,
                    "reason": outcome.reason,
                })
            failed.extend(result.failed)
    except Exception:  # fail closed on any configuration, fact-source or engine error
        return (Decision(False, (RULES_UNAVAILABLE,)),
                _unavailable_receipt(source, profile_version))
    if not failed:
        return Decision(True, ()), {
            "profile_version": profile_version,
            "source": source,
            "decision": DECISION_ALLOWED,
            "outcomes": outcomes,
            "reason_codes": [],
        }
    # Both layers may hold the same rule id; report each reason code once.
    reason_codes = [RULES_DENIED, *dict.fromkeys(
        f"APPLICATION_RULE_{o.rule_id}_{o.reason}" for o in failed)]
    return Decision(False, tuple(reason_codes)), {
        "profile_version": profile_version,
        "source": source,
        "decision": DECISION_DENIED,
        "outcomes": outcomes,
        "reason_codes": reason_codes,
    }


def evaluate_application_rules(connection, application: dict, job: dict, match: dict,
                               environ=None) -> Decision | None:
    """``None`` when disabled; otherwise ``Decision(False, ...)`` or ``Decision(True, ())``.

    An allowed result means only that the rules passed; the caller must keep
    applying every other submission gate. Active rules on a persisted
    application write an audit receipt; if that receipt cannot be persisted the
    result fails closed as ``APPLICATION_RULES_UNAVAILABLE``.
    """
    try:
        if not isinstance(application, dict):
            return Decision(False, (RULES_UNAVAILABLE,))
        decision, receipt = _evaluate_job_rules_detail(
            connection, application["profile_id"], job, match, environ)
        if decision is None:
            return None
        context = receipt_context(application, job)
        if context is not None:
            try:
                write_receipt(connection, context, receipt)
            except Exception:
                return Decision(False, (RULES_UNAVAILABLE,))
        return decision
    except Exception:
        return Decision(False, (RULES_UNAVAILABLE,))


def evaluate_job_rules(connection, profile_id: str, job: dict, match: dict,
                       environ=None) -> Decision | None:
    """Evaluate a review-only candidate before an application exists."""
    try:
        decision, _receipt = _evaluate_job_rules_detail(
            connection, profile_id, job, match, environ)
        return decision
    except Exception:
        return Decision(False, (RULES_UNAVAILABLE,))
