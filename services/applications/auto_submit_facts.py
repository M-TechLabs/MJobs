"""Read-only auto-submit rule facts from persisted rows (MJ-REQ-150).

Nothing is fetched, inferred from silence or written. A fact with no durable
evidence bound to the application's current profile, document and route stays
``None`` and the evaluator denies it. The result is an explanation, never a
grant: :func:`read_auto_submit_rule` explains the rule, and submission
admission evaluates it only as an additional fail-closed gate for an
application whose saved automation mode is ``AUTO_SUBMIT``. An allowed rule
never bypasses any existing admission, consent or policy gate.
"""
from __future__ import annotations

from collections.abc import Mapping
from uuid import uuid4

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings as resume_outcome_bindings
from packages.persistence.store import identity, now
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
from services.dedupe.routes import route_underlying_key
from services.tracking.applications import has_applied_tracking_evidence

_SUBMISSION_STATES = frozenset({
    "SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED", "EXTERNALLY_APPLIED"})
_UNRESOLVED_REASONS = frozenset({
    "UNMAPPED_REQUIRED_QUESTION", "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"})
_DUPLICATE_HISTORY_BOUND = 1000


def record_captcha_observation(
        store, profile_id: str, application_id: str, *, detected: bool) -> str:
    """Persist an explicit CAPTCHA observation for the application's current version.

    This records a caller-provided observation only; it does not inspect a page
    or solve a challenge. Stale application versions are rejected.
    """
    if type(detected) is not bool:
        raise ValueError("CAPTCHA_OBSERVATION_MUST_BE_BOOLEAN")
    with store.engine.begin() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )).mappings().one()
        current_profile_version = connection.execute(select(
            m.profiles.c.version).where(
                m.profiles.c.id == profile_id)).scalar_one()
        if current_profile_version != application["profile_version"]:
            raise ValueError("CAPTCHA_OBSERVATION_APPLICATION_STALE")
        payload = {
            "schema_version": 1,
            "captcha_detected": detected,
            **{key: application[key] for key in (
                "profile_version", "document_version", "route_id")},
        }
        observation_id = uuid4().hex
        connection.execute(m.audit.insert().values(
            id=observation_id,
            entity_id=application_id,
            action="APPLICATION_CAPTCHA_OBSERVATION",
            payload=payload,
            timestamp=now(),
        ))
    return observation_id


def _current_captcha_observation(connection, application) -> bool | None:
    payload = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)
    ).scalar_one_or_none()
    if payload is None:
        return None
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or any(payload.get(key) != application[key]
                   for key in ("profile_version", "document_version", "route_id"))
            or type(payload.get("captcha_detected")) is not bool):
        return None
    return payload["captcha_detected"]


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


def _row_has_application_evidence(
        connection, profile_id: str, application_id: str,
        state, submitted_at, target) -> bool:
    """Return True when durable evidence proves an application was sent."""
    # Restore rewrites state, submission time and tracking, but keeps target.
    if (state in _SUBMISSION_STATES
            or submitted_at is not None
            or target == "EXTERNAL_REPORTED"):
        return True
    if has_applied_tracking_evidence(connection, profile_id, application_id):
        return True
    # A reported resume version or outcome means an application was sent.
    return connection.execute(select(resume_outcome_bindings.c.id).where(
        resume_outcome_bindings.c.profile_id == profile_id,
        resume_outcome_bindings.c.application_id == application_id,
    ).limit(1)).first() is not None


def _already_applied(connection, application, route=None) -> tuple[bool | None, str]:
    """Any recorded sign of an earlier application counts, including aliases.

    A later tracking reset does not erase the earlier report: denying is safe,
    applying twice is not. Duplicate canonical jobs can still hold separate
    route rows for the same employer requisition or canonical URL, so sibling
    applications for the same profile sharing ``route_underlying_key`` are
    checked as well.
    """
    profile_id = application["profile_id"]
    application_id = application["id"]
    if _row_has_application_evidence(
            connection, profile_id, application_id,
            application["state"], application.get("submitted_at"),
            application["target"]):
        return True, "APPLICATION_SUBMISSION_HISTORY"
    if route is None:
        return None, "ROUTE_NOT_FOUND"
    try:
        current_key = route_underlying_key(dict(route))
    except (TypeError, ValueError):
        return None, "ROUTE_IDENTITY_UNAVAILABLE"
    rows = connection.execute(select(
        m.applications.c.id.label("application_id"),
        m.applications.c.state.label("application_state"),
        m.applications.c.target.label("application_target"),
        m.applications.c.submitted_at.label("application_submitted_at"),
        m.routes.c.id.label("route_id"), m.routes.c.company_id,
        m.routes.c.provider, m.routes.c.tenant, m.routes.c.requisition,
        m.routes.c.url,
    ).select_from(m.applications.join(
        m.routes, m.applications.c.route_id == m.routes.c.id,
    )).where(
        m.applications.c.profile_id == profile_id,
        m.applications.c.id != application_id,
    ).order_by(m.routes.c.id).limit(_DUPLICATE_HISTORY_BOUND + 1)).mappings().all()
    if len(rows) > _DUPLICATE_HISTORY_BOUND:
        return None, "DUPLICATE_HISTORY_BOUND_EXCEEDED"
    for row in rows:
        alias_route = {
            "id": row["route_id"], "company_id": row["company_id"],
            "provider": row["provider"], "tenant": row["tenant"],
            "requisition": row["requisition"], "url": row["url"],
        }
        try:
            matches_route = route_underlying_key(alias_route) == current_key
        except (TypeError, ValueError):
            return None, "ROUTE_ALIAS_IDENTITY_UNAVAILABLE"
        if not matches_route:
            continue
        if _row_has_application_evidence(
                connection, profile_id, row["application_id"],
                row["application_state"], row["application_submitted_at"],
                row["application_target"]):
            return True, "ROUTE_ALIAS_SUBMISSION_HISTORY"
    return False, "APPLICATION_SUBMISSION_HISTORY"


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
        connection, application, route, current: bool,
        external_submissions_enabled: bool | None = None) -> tuple[bool | None, str]:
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
        resolved = resolve_source_submission_policy(
            profile, route.get("provider"),
            external_submissions_enabled=external_submissions_enabled,
        )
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


def build_auto_submit_facts(
        connection, application: dict, *,
        external_submissions_enabled: bool | None = None) -> tuple[dict, dict]:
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
    observation = (_current_captcha_observation(connection, application)
                   if current else None)
    captcha = True if stopped else observation
    fact("captcha", captcha,
         "RECORDED_CAPTCHA_STOP" if stopped else
         "CURRENT_CAPTCHA_OBSERVATION" if observation is not None else
         "STALE_PROFILE_VERSION" if not current else
         "STALE_OR_INVALID_CAPTCHA_OBSERVATION" if connection.execute(
             select(m.audit.c.id).where(
                 m.audit.c.entity_id == application["id"],
                 m.audit.c.action == "APPLICATION_CAPTCHA_OBSERVATION",
             ).limit(1)).first() is not None else "NO_CAPTCHA_OBSERVATION")

    # Check this application and any route-alias applications for the profile.
    duplicate, duplicate_basis = _already_applied(connection, application, route)
    fact("duplicate_application", duplicate, duplicate_basis)

    source_enabled, source_basis = _source_autosubmit_enabled(
        connection, application, route, current,
        external_submissions_enabled=external_submissions_enabled)
    fact("source_autosubmit_enabled", source_enabled, source_basis)
    return facts, basis


def evaluate_auto_submit_rule_for_application(
        connection, application: dict, *,
        external_submissions_enabled: bool | None = None):
    """Evaluate the rule for one application on an existing transaction.

    ``external_submissions_enabled`` lets final admission evaluate the source
    criterion with the same effective deployment policy it enforces. It never
    changes durable settings and the rule remains a refusal-only gate.
    """
    facts, _basis = build_auto_submit_facts(
        connection, application,
        external_submissions_enabled=external_submissions_enabled)
    return evaluate_auto_submit_rule(facts)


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
