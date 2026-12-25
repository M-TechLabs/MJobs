"""Read-only auto-submit rule facts from persisted rows (MJ-REQ-150).

Nothing is fetched, inferred from silence or written. A fact with no durable
evidence bound to the application's current profile, document and route stays
``None`` and the evaluator denies it. The result is an explanation, never a
grant: no submission or admission path reads this module.
"""
from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings as resume_outcome_bindings
from packages.persistence.store import identity
from services.applications.adapter_confidence import (
    REASON_RECORD_PARTIAL,
    REASON_VERIFIED,
    STATUS_PARTIAL,
    STATUS_STALE,
    STATUS_UNKNOWN,
    STATUS_VERIFIED,
    derive_adapter_confidence,
)
from services.applications.auto_submit_rule import evaluate_auto_submit_rule
from services.applications.provider_registry import configured_application_registry
from services.automation.source_submission_policy import (
    resolve_source_submission_policy,
)
from services.tracking.applications import ENTITY_PREFIX

_SUBMISSION_STATES = frozenset({
    "SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED", "EXTERNALLY_APPLIED"})
_APPLIED_PIPELINE_STATUSES = frozenset({
    "APPLIED", "RECRUITER_CONTACT", "INTERVIEW", "TECHNICAL_INTERVIEW",
    "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"})
_UNRESOLVED_REASONS = frozenset({
    "UNMAPPED_REQUIRED_QUESTION", "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"})


def _current_preflight(connection, application) -> dict | None:
    payload = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)
    ).scalar_one_or_none()
    if not isinstance(payload, dict) or any(
            payload.get(key) != application[key]
            for key in ("profile_version", "document_version", "route_id")):
        return None
    return payload


def _questions_resolved(preflight: dict) -> bool | None:
    missing = preflight.get("missing")
    if not isinstance(missing, list):
        return None
    reason = preflight.get("reason")
    if (missing or preflight.get("result") == "FAIL"
            or (isinstance(reason, str) and reason in _UNRESOLVED_REASONS)):
        return False
    return True if preflight.get("result") == "PASS" else None


def _sensitive_review_required(preflight: dict) -> bool | None:
    if preflight.get("reason") == "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION":
        return True
    reviews = preflight.get("answer_review", [])
    if not isinstance(reviews, list) or any(
            not isinstance(row, dict) or type(row.get("review_required")) is not bool
            for row in reviews):
        return None
    if any(row["review_required"] for row in reviews):
        return True
    return False if _questions_resolved(preflight) is True else None


def _already_applied(connection, application) -> bool:
    """Any recorded sign of an earlier application counts.

    A later tracking reset does not erase the earlier report: denying is safe,
    applying twice is not.
    """
    # Restore rewrites state, submission time and tracking, but keeps target.
    if (application["state"] in _SUBMISSION_STATES
            or application.get("submitted_at") is not None
            or application["target"] == "EXTERNAL_REPORTED"):
        return True
    events = connection.execute(select(m.audit.c.action, m.audit.c.payload).where(
        m.audit.c.entity_id == identity(
            ENTITY_PREFIX, application["profile_id"], application["id"]),
        m.audit.c.action.in_((
            "EXTERNAL_APPLICATION_REPORTED", "APPLICATION_PIPELINE_STATUS")),
    ))
    # .all(): returning from an unfinished cursor can keep a SQLite read lock.
    for action, payload in events.all():
        if (action == "EXTERNAL_APPLICATION_REPORTED"
                or payload.get("status") in _APPLIED_PIPELINE_STATUSES):
            return True
    # A reported resume version or outcome means an application was sent.
    return connection.execute(select(resume_outcome_bindings.c.id).where(
        resume_outcome_bindings.c.profile_id == application["profile_id"],
        resume_outcome_bindings.c.application_id == application["id"],
    ).limit(1)).first() is not None


def _adapter_confidence(route) -> tuple[int | None, str]:
    """Derive the route provider's score without trusting stored confidence."""
    if route is None:
        return None, "ROUTE_NOT_FOUND"
    provider = route.get("provider")
    try:
        registry = configured_application_registry()
    except Exception:  # noqa: BLE001 - unavailable configuration fails closed.
        return None, "ADAPTER_CONFIDENCE_UNAVAILABLE"
    adapter = registry.get(provider) if registry is not None else None
    if adapter is None:
        return None, "NO_REGISTERED_ADAPTER"
    try:
        confidence = derive_adapter_confidence(adapter)
    except Exception:  # noqa: BLE001 - unexpected producer failure stays unknown.
        return None, "ADAPTER_CONFIDENCE_UNAVAILABLE"
    status = getattr(confidence, "status", None)
    score = getattr(confidence, "score", None)
    reasons = getattr(confidence, "reasons", ())
    reason = (reasons[0] if isinstance(reasons, tuple) and reasons
              and isinstance(reasons[0], str) and reasons[0]
              else None)
    if status in (STATUS_VERIFIED, STATUS_PARTIAL):
        expected = (provider.strip().casefold()
                    if isinstance(provider, str) and provider.isascii() else None)
        derived_provider = getattr(confidence, "provider", None)
        if (expected is None or not isinstance(derived_provider, str)
                or derived_provider.casefold() != expected):
            return None, "ADAPTER_PROVIDER_MISMATCH"
        if type(score) is not int or not 0 <= score <= 100:
            return None, "ADAPTER_CONFIDENCE_UNAVAILABLE"
        basis = (REASON_VERIFIED if status == STATUS_VERIFIED
                 else REASON_RECORD_PARTIAL)
        return score, basis
    if status == STATUS_UNKNOWN:
        return None, reason or "ADAPTER_CONFIDENCE_UNKNOWN"
    if status == STATUS_STALE:
        return None, reason or "ADAPTER_CONFIDENCE_STALE"
    return None, "ADAPTER_CONFIDENCE_UNAVAILABLE"


def _source_autosubmit_enabled(
        connection, application, route, current: bool) -> tuple[bool | None, str]:
    """Resolve the effective per-source autosubmit gate for the current profile."""
    if not current:
        return None, "STALE_PROFILE_VERSION"
    if route is None:
        return None, "ROUTE_NOT_FOUND"
    contact = connection.execute(select(m.profile_versions.c.contact).where(
        m.profile_versions.c.id == identity(
            application["profile_id"], application["profile_version"]),
        m.profile_versions.c.profile_id == application["profile_id"],
    )).scalar_one_or_none()
    if not isinstance(contact, Mapping):
        return None, "SOURCE_SUBMISSION_POLICY_UNAVAILABLE"
    preferences = contact.get("preferences")
    if preferences is not None and not isinstance(preferences, Mapping):
        return None, "SOURCE_SUBMISSION_POLICY_UNAVAILABLE"
    profile = {
        "id": application["profile_id"],
        "version": application["profile_version"],
        "preferences": preferences,
    }
    try:
        resolved = resolve_source_submission_policy(profile, route.get("provider"))
    except Exception:  # noqa: BLE001 - unreadable policy evidence fails closed.
        return None, "SOURCE_SUBMISSION_POLICY_UNAVAILABLE"
    if not isinstance(resolved, Mapping):
        return None, "SOURCE_SUBMISSION_POLICY_UNAVAILABLE"
    matched = resolved.get("matched")
    autosubmit = resolved.get("autosubmit")
    authorized = resolved.get("autosubmit_authorized")
    reasons = resolved.get("reasons")
    if (matched not in {"PROVIDER", "UNKNOWN", "INVALID_POLICY"}
            or type(autosubmit) is not bool
            or type(authorized) is not bool
            or not isinstance(reasons, list)
            or any(not isinstance(reason, str) or not reason
                   for reason in reasons)):
        return None, "SOURCE_SUBMISSION_POLICY_UNAVAILABLE"
    if matched == "INVALID_POLICY":
        return None, "SOURCE_SUBMISSION_POLICY_INVALID"
    if autosubmit is not True:
        return False, "SOURCE_AUTOSUBMIT_DISABLED"
    if authorized is True:
        return True, "SOURCE_AUTOSUBMIT_AUTHORIZED"
    return False, "SOURCE_AUTOSUBMIT_NOT_AUTHORIZED"


def build_auto_submit_facts(connection, application: dict) -> tuple[dict, dict]:
    """Return ``(facts, basis)``; ``basis`` holds a stable code for every fact."""
    facts, basis = {}, {}

    def fact(name, value, code):
        facts[name], basis[name] = value, code

    profile_version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == application["profile_id"])).scalar_one()
    current = profile_version == application["profile_version"]

    score = None
    if current:
        score = connection.execute(select(m.matches.c.score).where(
            m.matches.c.job_id == application["job_id"],
            m.matches.c.profile_id == application["profile_id"],
            m.matches.c.profile_version == application["profile_version"],
        )).scalar_one_or_none()
    fact("match_score", score,
         "STALE_PROFILE_VERSION" if not current
         else "NO_CURRENT_MATCH" if score is None else "CURRENT_MATCH")

    route = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"])).mappings().one_or_none()
    route = dict(route) if route is not None else None

    confidence, confidence_basis = _adapter_confidence(route)
    fact("application_adapter_confidence", confidence, confidence_basis)

    preflight = _current_preflight(connection, application) if current else None
    preflight_code = ("STALE_PROFILE_VERSION" if not current
                      else "NO_CURRENT_PREFLIGHT" if preflight is None
                      else "CURRENT_PREFLIGHT")
    fact("required_questions_resolved",
         None if preflight is None else _questions_resolved(preflight), preflight_code)
    fact("sensitive_review_required",
         None if preflight is None else _sensitive_review_required(preflight),
         preflight_code)

    trace = application.get("trace")
    stopped = (application["state"] == "USER_INTERVENTION_REQUIRED"
               and isinstance(trace, list) and bool(trace)
               and trace[-1] == "CAPTCHA_REQUIRED")
    # The absence of a recorded stop does not show that a form has no CAPTCHA.
    fact("captcha", True if stopped else None,
         "RECORDED_CAPTCHA_STOP" if stopped else "NO_CAPTCHA_OBSERVATION")

    # One application row exists per profile and canonical job.
    fact("duplicate_application", _already_applied(connection, application),
         "APPLICATION_SUBMISSION_HISTORY")

    source_enabled, source_basis = _source_autosubmit_enabled(
        connection, application, route, current)
    fact("source_autosubmit_enabled", source_enabled, source_basis)
    return facts, basis


def read_auto_submit_rule(store, profile_id: str, application_id: str) -> dict:
    """Evaluate the rule for one owned application. Raises ``NoResultFound``."""
    with store.engine.connect() as connection:
        application = dict(connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )).mappings().one())
        facts, basis = build_auto_submit_facts(connection, application)
    decision = evaluate_auto_submit_rule(facts)
    return {
        "application_id": application_id,
        "rule": "MJ-REQ-150",
        "evaluation_only": True,
        "submission_authorized": False,
        "rule_passed": decision.allowed,
        "reasons": list(decision.reasons),
        "criteria": [{
            "id": outcome.rule_id,
            "passed": outcome.passed,
            "reason": outcome.reason,
            "value": facts[outcome.rule_id],
            "basis": basis[outcome.rule_id],
        } for outcome in decision.outcomes],
    }
