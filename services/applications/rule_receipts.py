"""Persisted audit receipts for automatic-application rule decisions (MJ-REQ-149).

Each receipt is one append-only ``audit_events`` row scoped to a persisted
application. It records the configuration source, the decision, per-rule
outcomes and reason codes. Rule values, job facts, applicant data and secrets
are never stored or returned. The reader accepts only payloads that exactly
match the writer's strict schema; malformed stored rows are skipped rather than
coerced or guessed.
"""
from __future__ import annotations

import re
from uuid import uuid4

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import now

ACTION = "APPLICATION_RULES_EVALUATED"
DECISION_ALLOWED = "ALLOWED"
DECISION_DENIED = "DENIED"
DECISION_UNAVAILABLE = "UNAVAILABLE"
_DECISIONS = frozenset({DECISION_ALLOWED, DECISION_DENIED, DECISION_UNAVAILABLE})
_SOURCES = frozenset({"PROFILE", "DEPLOYMENT", "DEPLOYMENT_AND_PROFILE", "NONE", "INVALID"})
_LAYERS = frozenset({"PROFILE", "DEPLOYMENT"})
_TARGETS = frozenset({"MOCK", "REAL", "EXTERNAL_REPORTED"})
_RULE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_OUTCOME_KEYS = frozenset({"rule_id", "layer", "passed", "reason"})
_PAYLOAD_KEYS = frozenset({
    "profile_id", "application_id", "job_id", "profile_version", "source",
    "decision", "outcomes", "reason_codes", "external_submission_enabled",
    "application_context",
})
_RECEIPT_KEYS = frozenset({
    "profile_version", "source", "decision", "outcomes", "reason_codes",
})
MAX_OUTCOMES = 100
MAX_REASON_CODES = 102
MAX_RECEIPTS = 100


def receipt_context(application, job):
    """Return the durable application binding, or ``None`` for synthetic callers.

    Callers that pass a full persisted application receive a fail-closed
    receipt: a malformed context raises so the gate denies. Pre-application or
    synthetic callers without an application ``id`` are not given a receipt.
    """
    if not isinstance(application, dict):
        raise ValueError("application must be a mapping")
    application_id = application.get("id")
    if application_id is None:
        return None
    profile_id = application.get("profile_id")
    target = application.get("target")
    job_id = job.get("id") if isinstance(job, dict) else None
    if (not isinstance(application_id, str) or not application_id
            or len(application_id) > 128
            or not isinstance(profile_id, str) or not profile_id
            or len(profile_id) > 128
            or target not in _TARGETS
            or not isinstance(job_id, str) or not job_id or len(job_id) > 128):
        raise ValueError("invalid application rule receipt context")
    return {"profile_id": profile_id, "application_id": application_id,
            "target": target, "job_id": job_id}


def _build_payload(context, receipt) -> dict:
    """Validate and build the exact stored payload shape; raises ``ValueError``."""
    if not isinstance(receipt, dict) or set(receipt) != _RECEIPT_KEYS:
        raise ValueError("unexpected rule receipt shape")
    profile_version = receipt["profile_version"]
    source = receipt["source"]
    decision = receipt["decision"]
    outcomes = receipt["outcomes"]
    reason_codes = receipt["reason_codes"]
    if not (profile_version is None or
            (isinstance(profile_version, str) and 0 < len(profile_version) <= 128)):
        raise ValueError("invalid profile version")
    if source not in _SOURCES or decision not in _DECISIONS:
        raise ValueError("invalid rule receipt source or decision")
    if not isinstance(outcomes, list) or len(outcomes) > MAX_OUTCOMES:
        raise ValueError("invalid outcomes")
    clean_outcomes = []
    for outcome in outcomes:
        if not isinstance(outcome, dict) or set(outcome) != _OUTCOME_KEYS:
            raise ValueError("invalid outcome shape")
        rule_id = outcome["rule_id"]
        layer = outcome["layer"]
        passed = outcome["passed"]
        reason = outcome["reason"]
        if (not isinstance(rule_id, str) or not _RULE_ID.match(rule_id)
                or layer not in _LAYERS or type(passed) is not bool):
            raise ValueError("invalid outcome values")
        if passed:
            if reason is not None:
                raise ValueError("passed rule must not carry a failure reason")
        elif not isinstance(reason, str) or not reason or len(reason) > 128:
            raise ValueError("failed rule needs a reason")
        clean_outcomes.append({"rule_id": rule_id, "layer": layer,
                               "passed": passed, "reason": reason})
    if (not isinstance(reason_codes, list) or len(reason_codes) > MAX_REASON_CODES
            or any(not isinstance(code, str) or not code or len(code) > 256
                   for code in reason_codes)):
        raise ValueError("invalid reason codes")
    if decision == DECISION_ALLOWED:
        if (not clean_outcomes or any(not o["passed"] for o in clean_outcomes)
                or reason_codes):
            raise ValueError("inconsistent allowed receipt")
    elif decision == DECISION_DENIED:
        if not any(not o["passed"] for o in clean_outcomes) or not reason_codes:
            raise ValueError("inconsistent denied receipt")
    elif clean_outcomes or not reason_codes:
        raise ValueError("inconsistent unavailable receipt")
    return {
        "profile_id": context["profile_id"],
        "application_id": context["application_id"],
        "job_id": context["job_id"],
        "profile_version": profile_version,
        "source": source,
        "decision": decision,
        "outcomes": clean_outcomes,
        "reason_codes": list(reason_codes),
        "external_submission_enabled": False,
        "application_context": {
            "profile_id": context["profile_id"],
            "application_id": context["application_id"],
            "target": context["target"],
        },
    }


def write_receipt(connection, context, receipt) -> str:
    """Append one strict receipt row inside the caller's transaction."""
    payload = _build_payload(context, receipt)
    event_id = uuid4().hex
    with connection.begin_nested():
        connection.execute(m.audit.insert().values(
            id=event_id,
            entity_id=context["application_id"],
            action=ACTION,
            payload=payload,
            timestamp=now(),
        ))
    return event_id


def _parse_receipt(row, profile_id: str, owned: dict) -> dict | None:
    payload = row["payload"]
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_KEYS:
        return None
    application_id = row["entity_id"]
    target = owned.get(application_id)
    if target is None:
        return None
    context = {"profile_id": profile_id, "application_id": application_id,
               "target": target, "job_id": payload["job_id"]}
    receipt = {key: payload[key] for key in _RECEIPT_KEYS}
    try:
        expected = _build_payload(context, receipt)
    except Exception:
        return None
    if expected != payload:
        return None
    return {
        "id": row["id"],
        "timestamp": row["timestamp"],
        "profile_id": profile_id,
        "application_id": application_id,
        "job_id": payload["job_id"],
        "profile_version": payload["profile_version"],
        "source": payload["source"],
        "decision": payload["decision"],
        "outcomes": [dict(outcome) for outcome in payload["outcomes"]],
        "reason_codes": list(payload["reason_codes"]),
        "external_submission_enabled": False,
    }


def list_receipts(connection, profile_id: str, application_id: str | None = None,
                  limit: int = 20) -> list[dict]:
    """Return validated receipts for applications owned by ``profile_id``."""
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError("profile_id is required")
    if type(limit) is not int or not 1 <= limit <= MAX_RECEIPTS:
        raise ValueError(f"limit must be between 1 and {MAX_RECEIPTS}")
    rows = connection.execute(select(
        m.applications.c.id, m.applications.c.target,
    ).where(m.applications.c.profile_id == profile_id)).mappings().all()
    owned = {row["id"]: row["target"] for row in rows}
    if application_id is not None:
        if application_id not in owned:
            return []
        owned = {application_id: owned[application_id]}
    if not owned:
        return []
    audit_rows = connection.execute(select(
        m.audit.c.id, m.audit.c.entity_id, m.audit.c.timestamp, m.audit.c.payload,
    ).where(
        m.audit.c.entity_id.in_(tuple(owned)),
        m.audit.c.action == ACTION,
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(limit)
    ).mappings().all()
    receipts = []
    for row in audit_rows:
        parsed = _parse_receipt(row, profile_id, owned)
        if parsed is not None:
            receipts.append(parsed)
    return receipts
