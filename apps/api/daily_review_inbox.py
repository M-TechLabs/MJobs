"""Bounded, profile-scoped daily job review selection and decisions.

The API integration supplies canonical job cards and their evidence. This module
owns the deterministic cutoff, deduplication, and durable review state.
"""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, identity, now, upsert

DECISIONS = {"REVIEWED", "SNOOZED"}
MAX_BATCH_SIZE = 100


def _day_window(day: date, timezone_name: str) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, TypeError) as error:
        raise ValueError("A valid IANA timezone is required") from error
    try:
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
    except OverflowError as error:
        raise ValueError("Daily review window is outside the supported date range") from error
    return start, end


def _event_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:
        return None


def build_daily_review_batch(rows: list[dict], *, day: date, timezone_name: str,
                             limit: int = 25, decisions: dict | None = None,
                             as_of: datetime | None = None) -> dict:
    """Select today's new, changed, and attention items with explicit evidence.

    ``rows`` are canonical job cards. Event timestamps are ``first_matched_at``,
    ``material_changed_at`` and ``attention_at``; malformed or timezone-naive
    values fail closed by not admitting that event.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_BATCH_SIZE:
        raise ValueError(f"Batch limit must be between 1 and {MAX_BATCH_SIZE}")
    start, end = _day_window(day, timezone_name)
    as_of = as_of or datetime.now(timezone.utc)
    if as_of.tzinfo is None:
        raise ValueError("as_of must include a timezone")
    try:
        current = as_of.astimezone(timezone.utc)
    except OverflowError as error:
        raise ValueError("as_of is outside the supported date range") from error
    # A requested local day that has not started yet (a future day, or a
    # client/server clock boundary at local midnight) has no elapsed window.
    # Clamp to a zero-length window at local start rather than letting
    # cutoff_end fall before cutoff_start.
    end = max(start, min(end, current))
    decisions = decisions or {}

    selected = {}
    for row in rows:
        job_id = row.get("id")
        if not isinstance(job_id, str) or not job_id:
            continue
        decision = decisions.get(job_id)
        if decision and decision.get("status") == "REVIEWED":
            continue
        snooze_until = _event_at(decision.get("snooze_until")) if decision else None
        if snooze_until and snooze_until > current:
            continue
        events = []
        for key, kind in (("first_matched_at", "NEW_MATCH"),
                          ("material_changed_at", "MATERIAL_CHANGE"),
                          ("attention_at", "ATTENTION")):
            occurred = _event_at(row.get(key))
            if occurred and start <= occurred < end:
                events.append((occurred, kind))
        if not events:
            continue
        happened, kind = max(events, key=lambda event: (event[0], event[1]))
        item = {
            "job_id": job_id,
            "kind": kind,
            "event_at": happened.isoformat(),
            "title": row.get("title", ""),
            "company": row.get("company", ""),
            "match_rationale": row.get("match_rationale", []),
            "source_evidence": row.get("source_evidence", []),
            "unknowns": row.get("unknowns", []),
            "decision": decision,
        }
        previous = selected.get(job_id)
        if previous is None or item["event_at"] > previous["event_at"]:
            selected[job_id] = item
    items = sorted(selected.values(), key=lambda item: (item["event_at"], item["job_id"]), reverse=True)[:limit]
    return {"day": day.isoformat(), "timezone": timezone_name,
            "cutoff_start": start.isoformat(), "cutoff_end": end.isoformat(),
            "items": items, "has_more": len(selected) > len(items)}


def read_review_decisions(store, profile_id: str, job_ids: list[str]) -> dict:
    """Return the effective profile-scoped inbox decision per canonical job.

    ``REVIEWED`` is durable and terminal: a later ``SNOOZED`` row for the same
    canonical job does not reinstate the item after the snooze time passes.
    """
    store.profile(profile_id)
    if not job_ids:
        return {}
    entities = {identity("daily-review-inbox", profile_id, job_id): job_id for job_id in set(job_ids)}
    with store.engine.connect() as connection:
        rows = connection.execute(select(m.audit).where(
            m.audit.c.entity_id.in_(list(entities)),
            m.audit.c.action == "DAILY_REVIEW_DECISION",
        )).mappings()
    latest = {job_id: None for job_id in entities.values()}
    latest_reviewed = {job_id: None for job_id in entities.values()}
    for row in rows:
        job_id = entities[row["entity_id"]]
        payload = row["payload"]
        rank = (payload.get("sequence", 0), row["timestamp"], row["id"])
        entry = (rank, {
            "status": payload["status"], "snooze_until": payload.get("snooze_until"),
            "timestamp": row["timestamp"],
        })
        current = latest[job_id]
        if current is None or rank > current[0]:
            latest[job_id] = entry
        if payload.get("status") == "REVIEWED":
            current_reviewed = latest_reviewed[job_id]
            if current_reviewed is None or rank > current_reviewed[0]:
                latest_reviewed[job_id] = entry
    result = {}
    for job_id, latest_entry in latest.items():
        effective = latest_reviewed[job_id] or latest_entry
        if effective is not None:
            result[job_id] = effective[1]
    return result


def record_review_decision(store, profile_id: str, job_id: str, status: str,
                           request_id: str, *, snooze_until: str | None = None,
                           expected_profile_version: str | None = None) -> dict:
    """Append a decision; when version-bound, lock and validate it atomically."""
    if status not in DECISIONS:
        raise ValueError("Unsupported daily inbox decision")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
        raise ValueError("A request identifier of 1 to 128 characters is required")
    normalized_snooze = None
    if status == "SNOOZED":
        normalized = _event_at(snooze_until)
        if normalized is None:
            raise ValueError("Snooze requires a timezone-aware ISO timestamp")
        normalized_snooze = normalized.isoformat()
    elif snooze_until is not None:
        raise ValueError("Reviewed decisions cannot include a snooze time")

    if expected_profile_version is None:
        # Preserve the original internal service call shape for local helpers.
        # Route writes always supply the selected profile version below.
        store.profile(profile_id)
        store.job(job_id)
    elif (not isinstance(expected_profile_version, str)
          or len(expected_profile_version) != 64
          or any(character not in "0123456789abcdef" for character in expected_profile_version)):
        raise ValueError("A current 64-character profile version is required")
    entity = identity("daily-review-inbox", profile_id, job_id)
    event_id = identity("daily-review-decision", profile_id, job_id, request_id)
    expected = {"status": status, "snooze_until": normalized_snooze}
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name != "postgresql":
            raise ValueError("Daily review decisions require SQLite or PostgreSQL")
        if expected_profile_version is not None:
            current_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == profile_id,
            ).with_for_update()).scalar_one_or_none()
            if current_version is None:
                raise NoResultFound()
            if current_version != expected_profile_version:
                raise ProfileVersionConflict("Profile changed after the daily inbox was selected")
        existing = connection.execute(select(m.audit).where(m.audit.c.id == event_id)).mappings().one_or_none()
        if existing is not None:
            if existing["entity_id"] != entity or existing["action"] != "DAILY_REVIEW_DECISION" or any(
                    existing["payload"].get(key) != value for key, value in expected.items()):
                raise ValueError("Request identifier was already used for different review content")
        else:
            if expected_profile_version is not None:
                current_job = connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.id == job_id,
                ).with_for_update()).scalar_one_or_none()
                if current_job is None:
                    raise NoResultFound()
            history = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == entity,
                m.audit.c.action == "DAILY_REVIEW_DECISION",
            )).mappings()
            sequence = max((item["payload"].get("sequence", 0) for item in history), default=0) + 1
            upsert(connection, m.audit, {"id": event_id, "entity_id": entity,
                "action": "DAILY_REVIEW_DECISION", "payload": {**expected, "sequence": sequence},
                "timestamp": now()})
    return read_review_decisions(store, profile_id, [job_id]).get(job_id, {})
