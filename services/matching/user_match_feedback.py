"""Append-only, profile-scoped feedback for matched jobs.

Feedback is stored as an audit event and may produce a deterministic preference
proposal. Explicitly reviewed preferences may be consumed by deterministic
match/saved-search scoring and advisory priority. This service never edits saved
preferences, in-place match scores, eligibility, or application state.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.audit_history import job_subject_snapshot


FEEDBACK_CATEGORIES = frozenset({
    "GOOD_MATCH",
    "BAD_MATCH",
    "TOO_SENIOR",
    "WRONG_TECHNOLOGY",
    "WRONG_LOCATION",
    "BAD_SALARY",
    "BAD_COMPANY",
    "NOT_INTERESTED",
})

_PROPOSAL_DIMENSIONS = {
    "GOOD_MATCH": "overall_fit",
    "BAD_MATCH": "overall_fit",
    "TOO_SENIOR": "seniority",
    "WRONG_TECHNOLOGY": "technology",
    "WRONG_LOCATION": "location",
    "BAD_SALARY": "salary",
    "BAD_COMPANY": "company",
    "NOT_INTERESTED": "overall_fit",
}
_PROPOSAL_DIRECTIONS = {
    "GOOD_MATCH": "INCREASE",
    "BAD_MATCH": "DECREASE",
    "TOO_SENIOR": "INCREASE",
    "WRONG_TECHNOLOGY": "INCREASE",
    "WRONG_LOCATION": "INCREASE",
    "BAD_SALARY": "INCREASE",
    "BAD_COMPANY": "INCREASE",
    "NOT_INTERESTED": "REVIEW",
}
_REVIEWABLE_DIMENSIONS = frozenset({
    "overall", "overall_fit", "seniority", "technology", "location", "salary", "company",
})
_APPLIED_DIRECTIONS = frozenset({"increase", "decrease"})
EXPLICIT_EXPERIENCE_LEVELS = frozenset({
    "EXECUTIVE", "DIRECTOR", "MANAGER", "LEAD", "SENIOR", "MID",
    "ASSOCIATE", "JUNIOR", "ENTRY", "INTERNSHIP",
})


class FeedbackConflict(ValueError):
    """A request ID was already recorded with a different feedback payload."""


def _required_identifier(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


def _proposal(profile_id: str, job_id: str, category: str) -> dict:
    dimension = _PROPOSAL_DIMENSIONS[category]
    direction = _PROPOSAL_DIRECTIONS[category]
    return {
        "advisory": True,
        "profile_id": profile_id,
        "job_id": job_id,
        "category": category,
        "dimension": dimension,
        "direction": direction,
        "explanation": f"{category.replace('_', ' ').title()} feedback suggests {direction.lower()} emphasis on {dimension}.",
        "review_required": True,
        "requires_confirmation": True,
    }


def _append_once(connection, values: dict) -> None:
    dialect = connection.dialect.name
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        raise ValueError("Unsupported persistence backend")
    result = connection.execute(statement)
    return result.rowcount == 1


def _history_timestamp(value) -> datetime | None:
    """Parse a stored ISO timestamp for truthful chronological ordering."""
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _history_order(item: Mapping) -> tuple:
    """Order by parsed instant then stable event ID, never raw timestamp text."""
    created_at = item.get("created_at")
    parsed = _history_timestamp(created_at)
    timestamp = created_at if isinstance(created_at, str) else ""
    if parsed is None:
        return (0, datetime.min.replace(tzinfo=timezone.utc), timestamp, item["id"])
    return (1, parsed, "", item["id"])


def record_feedback(store, profile_id, job_id, category, request_id) -> dict:
    """Append feedback once and return its stable, non-mutating proposal.

    The job must have a current match for the specified profile. Repeating a
    request with the same job and category returns the original event; changing
    either under that request ID raises :class:`FeedbackConflict`.
    """
    profile_id = _required_identifier(profile_id, "profile_id")
    job_id = _required_identifier(job_id, "job_id")
    request_id = _required_identifier(request_id, "request_id")
    if not isinstance(category, str) or category not in FEEDBACK_CATEGORIES:
        raise ValueError("Unsupported match feedback category")

    event_id = identity("user-match-feedback", 1, profile_id, request_id)
    proposal = _proposal(profile_id, job_id, category)
    payload = {
        "job_id": job_id,
        "category": category,
        "request_id": request_id,
        "proposal": proposal,
    }

    with store.engine.begin() as connection:
        profile = connection.execute(select(m.profiles.c.id, m.profiles.c.version).where(
            m.profiles.c.id == profile_id)).mappings().one_or_none()
        if profile is None:
            raise LookupError("Feedback profile not found")
        stored = connection.execute(select(
            m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
        ).where(m.audit.c.id == event_id,
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "MATCH_FEEDBACK")).mappings().one_or_none()
        if stored is None:
            job_exists = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.id == job_id)).scalar_one_or_none()
            if job_exists is None:
                raise LookupError("Feedback job not found")
            match_exists = connection.execute(select(m.matches.c.id).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.job_id == job_id,
                m.matches.c.profile_version == profile["version"],
            )).scalar_one_or_none()
            if match_exists is None:
                raise LookupError("Job is not currently matched to this profile")
            payload = {**payload, "subject_snapshot": job_subject_snapshot(connection, job_id)}
            inserted = _append_once(connection, {
                "id": event_id,
                "entity_id": profile_id,
                "action": "MATCH_FEEDBACK",
                "payload": payload,
                "timestamp": now(),
            })
            stored = connection.execute(select(
                m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
            ).where(m.audit.c.id == event_id,
                    m.audit.c.entity_id == profile_id,
                    m.audit.c.action == "MATCH_FEEDBACK")).mappings().one()
        else:
            inserted = False

    stored_payload = stored["payload"]
    if not isinstance(stored_payload, Mapping):
        raise FeedbackConflict("Existing feedback request has an invalid payload")
    if (stored_payload.get("job_id") != job_id
            or stored_payload.get("category") != category
            or stored_payload.get("request_id") != request_id):
        raise FeedbackConflict("Request ID was already used for different feedback")

    return {
        "profile_id": profile_id,
        "job_id": job_id,
        "feedback": {
            "id": stored["id"],
            "category": category,
            "created_at": stored["timestamp"],
        },
        "replayed": not inserted,
        "preference_proposal": dict(stored_payload["proposal"]),
    }


def list_feedback(store, profile_id: str, job_id: str) -> dict:
    """Return durable feedback history for a profile/job pair.

    Stored learning events stay readable after the target job is disabled or
    removed, while an unknown profile/job pair still raises :class:`LookupError`.
    History is ordered by parsed instant and stable event ID so legacy timestamp
    formats cannot reorder the recorded source history or change its latest item.
    """
    profile_id = _required_identifier(profile_id, "profile_id")
    job_id = _required_identifier(job_id, "job_id")
    with store.engine.connect() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if profile_exists is None:
            raise LookupError("Feedback profile or job not found")
        job_exists = connection.execute(select(m.jobs.c.id).where(
            m.jobs.c.id == job_id)).scalar_one_or_none() is not None
        rows = connection.execute(select(
            m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == "MATCH_FEEDBACK",
        ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings().all()
    items = []
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, Mapping) or payload.get("job_id") != job_id:
            continue
        category = payload.get("category")
        if category not in FEEDBACK_CATEGORIES:
            continue
        items.append({"id": row["id"], "category": category, "created_at": row["timestamp"]})
    items.sort(key=_history_order)
    if not job_exists and not items:
        raise LookupError("Feedback profile or job not found")
    return {"profile_id": profile_id, "job_id": job_id, "items": items,
            "latest": items[-1] if items else None}


def apply_feedback_preference(store, profile_id, feedback_id, dimension, direction,
                              request_id) -> dict:
    """Append an explicit user decision to use one saved feedback proposal.

    This is separate from feedback capture: callers must supply the ID of an
    existing profile-owned feedback event, an allowed proposal dimension, and
    an explicit INCREASE/DECREASE choice. The immutable event can influence
    deterministic match/saved-search scoring and advisory priority when matches
    are scored; it never mutates profile filters or eligibility.
    """
    profile_id = _required_identifier(profile_id, "profile_id")
    feedback_id = _required_identifier(feedback_id, "feedback_id")
    request_id = _required_identifier(request_id, "request_id")
    if not isinstance(dimension, str) or dimension not in _REVIEWABLE_DIMENSIONS:
        raise ValueError("Unsupported reviewed preference dimension")
    dimension = "overall" if dimension == "overall_fit" else dimension
    if not isinstance(direction, str) or direction.casefold() not in _APPLIED_DIRECTIONS:
        raise ValueError("An explicit increase or decrease is required")
    direction = direction.upper()

    with store.engine.begin() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if profile_exists is None:
            raise LookupError("Preference profile not found")
        feedback = connection.execute(select(
            m.audit.c.id, m.audit.c.payload,
        ).where(
            m.audit.c.id == feedback_id,
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == "MATCH_FEEDBACK",
        )).mappings().one_or_none()
        if feedback is None or not isinstance(feedback["payload"], Mapping):
            raise LookupError("Reviewed feedback was not found for this profile")
        feedback_payload = feedback["payload"]
        category = feedback_payload.get("category")
        job_id = feedback_payload.get("job_id")
        if category not in FEEDBACK_CATEGORIES or not isinstance(job_id, str):
            raise ValueError("Stored feedback cannot support a preference")
        event_id = identity("user-match-preference", 1, profile_id, request_id)
        stored = connection.execute(select(
            m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.id == event_id,
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == "MATCH_PREFERENCE_APPLIED",
        )).mappings().one_or_none()
        if stored is not None:
            inserted = False
            stored_payload = stored["payload"]
            if (not isinstance(stored_payload, Mapping)
                    or stored_payload.get("job_id") != job_id
                    or stored_payload.get("category") != category
                    or stored_payload.get("feedback_id") != feedback_id
                    or stored_payload.get("dimension") != dimension
                    or stored_payload.get("direction") != direction
                    or stored_payload.get("request_id") != request_id):
                raise FeedbackConflict(
                    "Preference request ID was reused with different review content")
            result_job_id = stored_payload["job_id"]
            result_company_id = stored_payload.get("company_id")
            result_category = stored_payload["category"]
            result_dimension = stored_payload["dimension"]
            result_direction = stored_payload["direction"]
            stored_seniority_level = stored_payload.get("seniority_level")
        else:
            job = connection.execute(select(
                m.jobs.c.company_id, m.jobs.c.attributes).where(
                m.jobs.c.id == job_id,
            )).mappings().one_or_none()
            if (job is None or not isinstance(job["company_id"], str)
                    or not job["company_id"]):
                raise ValueError("Stored feedback job has no company identity")
            company_id = job["company_id"]
            attributes = job["attributes"]
            level = (attributes.get("experience_level")
                     if isinstance(attributes, Mapping) else None)
            seniority_level = (
                level if dimension == "seniority" and category == "TOO_SENIOR"
                and isinstance(level, str) and level in EXPLICIT_EXPERIENCE_LEVELS
                else None
            )
            payload = {
                "job_id": job_id,
                "company_id": company_id,
                "feedback_id": feedback_id,
                "category": category,
                "seniority_level": seniority_level,
                "dimension": dimension,
                "direction": direction,
                "request_id": request_id,
                "subject_snapshot": job_subject_snapshot(connection, job_id),
            }
            inserted = _append_once(connection, {
                "id": event_id,
                "entity_id": profile_id,
                "action": "MATCH_PREFERENCE_APPLIED",
                "payload": payload,
                "timestamp": now(),
            })
            stored = connection.execute(select(
                m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
            ).where(
                m.audit.c.id == event_id,
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "MATCH_PREFERENCE_APPLIED",
            )).mappings().one()
            stored_payload = stored["payload"]
            expected_payload = dict(payload)
            expected_payload.pop("subject_snapshot", None)
            comparable_payload = (
                {key: value for key, value in stored_payload.items()
                 if key != "subject_snapshot"}
                if isinstance(stored_payload, Mapping) else stored_payload
            )
            if (isinstance(comparable_payload, Mapping)
                    and "seniority_level" not in comparable_payload):
                expected_payload.pop("seniority_level", None)
            if comparable_payload != expected_payload:
                raise FeedbackConflict(
                    "Preference request ID was reused with different review content")
            stored_seniority_level = (
                comparable_payload.get("seniority_level")
                if isinstance(comparable_payload, Mapping) else None
            )
            result_job_id = job_id
            result_company_id = company_id
            result_category = category
            result_dimension = dimension
            result_direction = direction
    return {
        "profile_id": profile_id,
        "replayed": not inserted,
        "preference": {
            "id": stored["id"],
            "job_id": result_job_id,
            "company_id": result_company_id,
            "feedback_id": feedback_id,
            "category": result_category,
            "seniority_level": stored_seniority_level,
            "dimension": result_dimension,
            "direction": result_direction,
            "created_at": stored["timestamp"],
        },
    }


def list_feedback_preferences(store, profile_id: str, *, connection=None) -> dict:
    """Return profile-scoped reviewed preferences with latest values by dimension.

    An existing transaction/snapshot connection may be supplied so scoring
    writers and read-only projections observe one consistent profile scope.
    """
    profile_id = _required_identifier(profile_id, "profile_id")
    if connection is not None:
        return list_feedback_preferences_on(connection, profile_id)
    with store.engine.connect() as owned_connection:
        return list_feedback_preferences_on(owned_connection, profile_id)


def list_feedback_preferences_on(connection, profile_id: str) -> dict:
    """Return profile-scoped reviewed preferences using one supplied connection."""
    exists = connection.execute(select(m.profiles.c.id).where(
        m.profiles.c.id == profile_id)).scalar_one_or_none()
    if exists is None:
        raise LookupError("Preference profile not found")
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
    ).where(
        m.audit.c.entity_id == profile_id,
        m.audit.c.action == "MATCH_PREFERENCE_APPLIED",
    ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings().all()

    items = []
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, Mapping):
            continue
        dimension = payload.get("dimension")
        direction = payload.get("direction")
        if dimension not in _REVIEWABLE_DIMENSIONS or direction not in {"INCREASE", "DECREASE"}:
            continue
        items.append({
            "id": row["id"],
            "job_id": payload.get("job_id"),
            "company_id": payload.get("company_id"),
            "feedback_id": payload.get("feedback_id"),
            "category": payload.get("category"),
            "seniority_level": payload.get("seniority_level"),
            "dimension": "overall" if dimension == "overall_fit" else dimension,
            "direction": direction,
            "created_at": row["timestamp"],
        })
    items.sort(key=_history_order)
    by_dimension = {}
    for item in items:
        by_dimension[item["dimension"]] = item
    return {"profile_id": profile_id, "items": items, "by_dimension": by_dimension}
