"""User-reported resume-version lineage and observational application outcomes.

These records never submit an application or infer a provider response. A binding
is an explicit report of the document used, not proof of employer receipt.
Corrections and retractions keep durable tombstones, revision snapshots and
value-free audit events so analytics and readback never rewrite history.
"""

from datetime import date, datetime, time, timedelta, timezone
import re

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings, events, revisions, resume_variant_id
from packages.persistence.store import identity, now
from services.audit_history import snapshot_application_audit_payload

OUTCOME_KINDS = frozenset({"RESPONSE", "SCREEN", "INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN"})
_CATEGORIES = ("response", "screen", "interview", "offer", "rejected", "withdrawn")
_SPARSE_MINIMUM = 5
_CLOCK_SKEW = timedelta(minutes=5)
_TEXT_SHA256 = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AUDIT_ACTIONS = {
    ("binding", "CORRECTED"): "RESUME_OUTCOME_BINDING_CORRECTED",
    ("binding", "RETRACTED"): "RESUME_OUTCOME_BINDING_RETRACTED",
    ("event", "CORRECTED"): "RESUME_OUTCOME_EVENT_CORRECTED",
    ("event", "RETRACTED"): "RESUME_OUTCOME_EVENT_RETRACTED",
}


class ResumeOutcomeConflict(ValueError):
    """A replay attempts to change an already recorded observation."""


class ResumeOutcomeNotReal(ValueError):
    """Only real applications carry resume outcomes; practice and external reports are refused."""


REAL_TARGET = "REAL"


def _require_real(application) -> None:
    if application["target"] != REAL_TARGET:
        raise ResumeOutcomeNotReal("Resume outcomes are recorded only for real applications")


def _field(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, TypeError):
        return default
    return default if value is None else value


def _revision(row) -> int:
    value = _field(row, "revision", 1)
    return int(value) if value is not None else 1


def _utc(value: str) -> str:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("Observation time must be a bounded UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("Observation time must be an ISO UTC timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError("Observation time must be UTC")
    # These timestamps are compared lexically by SQLite as ISO text. A fixed
    # precision and UTC offset make equivalent UTC spellings sort identically
    # and keep inclusive microsecond window bounds reliable.
    return parsed.isoformat(timespec="microseconds")


def _reject_future(value: str) -> None:
    """A milestone that has not happened yet is not an observation."""
    if value > (datetime.now(timezone.utc) + _CLOCK_SKEW).isoformat(timespec="microseconds"):
        raise ValueError("Observation time cannot be in the future")


def _reject_future_binding(value: str) -> None:
    """Reject future report timestamps, except a next-day UTC midnight local date.

    Older clients sent a local calendar date as UTC midnight; a user ahead of UTC
    can legitimately select their local today, which is the next UTC day.
    """
    parsed = datetime.fromisoformat(value)
    current = datetime.now(timezone.utc)
    if parsed <= current + _CLOCK_SKEW:
        return
    if (parsed.time() == time(0, 0)
            and parsed.date() == (current + timedelta(days=1)).date()):
        return
    raise ValueError("Observation time cannot be in the future")


def _parse_applied_on(value) -> date:
    if not isinstance(value, str) or not _DATE_ONLY.fullmatch(value):
        raise ValueError("Applied date must be a UTC calendar day")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("Applied date must be a UTC calendar day") from error


def _validate_applied_on(value: str, timezone_offset_minutes: int | None = None) -> str:
    day = _parse_applied_on(value)
    current = datetime.now(timezone.utc)
    if timezone_offset_minutes is not None:
        if (isinstance(timezone_offset_minutes, bool)
                or not isinstance(timezone_offset_minutes, int)
                or not -840 <= timezone_offset_minutes <= 840):
            raise ValueError("Timezone offset is invalid")
        local_today = (current + timedelta(minutes=timezone_offset_minutes)).date()
        if day > local_today:
            raise ValueError("Applied date cannot be in the future")
    elif day > (current + timedelta(days=1)).date():
        # A local calendar day ahead of UTC can be one UTC day ahead.
        raise ValueError("Applied date cannot be in the future")
    return day.isoformat()


def _applied_on(row) -> str:
    stored = _field(row, "applied_on", None)
    if isinstance(stored, str) and _DATE_ONLY.fullmatch(stored):
        return stored
    return _utc(row["reported_at"])[:10]


def _observed_rates(counts: dict, sample_size: int) -> dict:
    """Share of the sample with a reported milestone, which is only a lower bound.

    Unreported milestones are unknown rather than negative, so a sparse sample or
    a category without any report has no rate.
    """
    return {category: (counts[category] / sample_size
                       if sample_size >= _SPARSE_MINIMUM and counts[category] else None)
            for category in _CATEGORIES}


def _request(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 64 or value != value.strip():
        raise ValueError("Request identifier must have 1 to 64 non-padded characters")
    return value


def _public_binding(row) -> dict:
    reported_at = _utc(row["reported_at"])
    return {
        "application_id": row["application_id"],
        "document_id": row["document_id"],
        "document_version": row["document_version"],
        "variant_id": row["variant_id"],
        # Rows stored before fixed precision are canonicalised on read, as elsewhere.
        "reported_at": reported_at,
        # The user's applied date is an explicit UTC calendar day.
        "applied_on": _applied_on(row),
        "attribution": "USER_REPORTED",
    }


def _public_event(row) -> dict:
    return {
        "event_id": row["id"],
        "kind": row["kind"],
        "observed_at": _utc(row["observed_at"]),
        "attribution": "USER_REPORTED",
    }


def _binding_snapshot(row) -> dict:
    return {
        "schema_version": 1,
        "document_id": row["document_id"],
        "document_version": row["document_version"],
        "document_sha256": row["document_sha256"],
        "variant_id": row["variant_id"],
        "reported_at": _utc(row["reported_at"]),
        "applied_on": _applied_on(row),
        "retracted_at": _field(row, "retracted_at", None),
    }


def _event_snapshot(row) -> dict:
    return {
        "schema_version": 1,
        "kind": row["kind"],
        "observed_at": _utc(row["observed_at"]),
        "retracted_at": _field(row, "retracted_at", None),
    }


def _archive_revision(connection, *, profile_id: str, application_id: str,
                      binding_id: str, record_kind: str, record_id: str,
                      revision: int, action: str, snapshot: dict, timestamp: str) -> None:
    connection.execute(revisions.insert().values(
        id=identity("resume-outcome-revision", profile_id, record_kind, record_id,
                    revision, action),
        profile_id=profile_id,
        application_id=application_id,
        binding_id=binding_id,
        record_kind=record_kind,
        record_id=record_id,
        revision=revision,
        action=action,
        snapshot=snapshot,
        created_at=timestamp,
    ))


def _audit_change(connection, *, profile_id: str, application_id: str,
                  record_kind: str, record_id: str, action: str,
                  revision: int, timestamp: str) -> None:
    audit_action = _AUDIT_ACTIONS[(record_kind, action)]
    # Value-free: no document ids, dates, outcome kinds, request ids or digests.
    payload = snapshot_application_audit_payload(
        connection, application_id, audit_action,
        {"schema_version": 1, "record_kind": record_kind, "revision": revision},
    )
    connection.execute(m.audit.insert().values(
        id=identity("resume-outcome-audit", profile_id, application_id,
                    record_kind, record_id, action, revision),
        entity_id=application_id,
        action=audit_action,
        payload=payload,
        timestamp=timestamp,
    ))


def _insert_binding(connection, *, profile_id, application_id, binding_id: str,
                    document: dict, reported_at: str, applied_on: str,
                    request_id: str, created_at: str) -> None:
    connection.execute(bindings.insert().values(
        id=binding_id,
        profile_id=profile_id,
        application_id=application_id,
        document_id=document["id"],
        document_version=document["version"],
        document_sha256=document["sha256"],
        variant_id=resume_variant_id(profile_id, binding_id, document["sha256"]),
        reported_at=reported_at,
        applied_on=applied_on,
        request_id=request_id,
        created_at=created_at,
        revision=1,
        retracted_at=None,
    ))


def _binding_values(profile_id: str, binding_id: str, document: dict,
                    reported_at: str, applied_on: str) -> dict:
    return {
        "document_id": document["id"],
        "document_version": document["version"],
        "document_sha256": document["sha256"],
        "variant_id": resume_variant_id(profile_id, binding_id, document["sha256"]),
        "reported_at": reported_at,
        "applied_on": applied_on,
    }


def report_submitted_resume_version(store, profile_id: str, application_id: str,
                                    document_id: str, reported_at: str, request_id: str,
                                    applied_on: str | None = None,
                                    timezone_offset_minutes: int | None = None) -> dict:
    """Pin one explicitly reported resume document per application, without submitting."""
    reported_at = _utc(reported_at)
    request_id = _request(request_id)
    if applied_on is None:
        applied_on = _validate_applied_on(reported_at[:10])
    else:
        applied_on = _validate_applied_on(applied_on, timezone_offset_minutes)
    _reject_future_binding(reported_at)
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        _require_real(application)
        existing = connection.execute(select(bindings).where(
            bindings.c.id == binding_id).with_for_update()).mappings().one_or_none()
        if existing is not None and _field(existing, "retracted_at", None) is None:
            # Rows written before fixed precision keep their original spelling.
            if (existing["document_id"] != document_id
                    or _utc(existing["reported_at"]) != reported_at
                    or existing["request_id"] != request_id
                    or _applied_on(existing) != applied_on):
                raise ResumeOutcomeConflict("Reported resume version is already bound")
            return _public_binding(existing)
        document = connection.execute(select(m.documents).where(
            m.documents.c.id == document_id,
            m.documents.c.application_id == application_id,
            m.documents.c.kind == "resume")).mappings().one_or_none()
        if document is None:
            raise ValueError("Choose a prepared resume document for this application")
        if existing is None:
            _insert_binding(
                connection, profile_id=profile_id, application_id=application_id,
                binding_id=binding_id, document=document, reported_at=reported_at,
                applied_on=applied_on, request_id=request_id, created_at=now(),
            )
            inserted = connection.execute(select(bindings).where(
                bindings.c.id == binding_id)).mappings().one()
            return _public_binding(inserted)
        # Re-reporting after a retraction keeps the earlier tombstone and revisions.
        timestamp = now()
        _archive_revision(
            connection, profile_id=profile_id, application_id=application_id,
            binding_id=binding_id, record_kind="binding", record_id=binding_id,
            revision=_revision(existing), action="RETRACTED",
            snapshot=_binding_snapshot(existing), timestamp=timestamp,
        )
        values = _binding_values(profile_id, binding_id, document, reported_at, applied_on)
        values.update(
            request_id=request_id,
            revision=_revision(existing) + 1,
            retracted_at=None,
        )
        connection.execute(bindings.update().where(
            bindings.c.id == binding_id).values(**values))
        return _public_binding({**dict(existing), **values})


def record_observed_outcome(store, profile_id: str, application_id: str,
                            kind: str, observed_at: str, request_id: str) -> dict:
    """Append a timestamped user observation for an already pinned version."""
    if not isinstance(kind, str) or kind not in OUTCOME_KINDS:
        raise ValueError("Unsupported observed outcome")
    observed_at = _utc(observed_at)
    request_id = _request(request_id)
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    event_id = identity("resume-outcome-event", binding_id, request_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(m.applications.c.profile_id, m.applications.c.target).where(
            m.applications.c.id == application_id)).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        _require_real(application)
        binding = connection.execute(select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if binding is None:
            raise LookupError("Reported resume version is unavailable for this profile")
        existing = connection.execute(select(events).where(
            events.c.id == event_id).with_for_update()).mappings().one_or_none()
        if existing is not None and _field(existing, "retracted_at", None) is None:
            if existing["kind"] != kind or _utc(existing["observed_at"]) != observed_at:
                raise ResumeOutcomeConflict("Outcome request identifier was already used for different content")
        elif existing is not None:
            _reject_future(observed_at)
            timestamp = now()
            _archive_revision(
                connection, profile_id=profile_id, application_id=application_id,
                binding_id=binding_id, record_kind="event", record_id=event_id,
                revision=_revision(existing), action="RETRACTED",
                snapshot=_event_snapshot(existing), timestamp=timestamp,
            )
            connection.execute(events.update().where(events.c.id == event_id).values(
                kind=kind, observed_at=observed_at, revision=_revision(existing) + 1,
                retracted_at=None))
        else:
            _reject_future(observed_at)
            connection.execute(events.insert().values(
                id=event_id, binding_id=binding_id, kind=kind,
                observed_at=observed_at, request_id=request_id, created_at=now(),
                revision=1, retracted_at=None))
    return {"event_id": event_id, "application_id": application_id,
            "document_id": binding["document_id"], "variant_id": binding["variant_id"],
            "kind": kind, "observed_at": observed_at, "attribution": "USER_REPORTED"}


def correct_submitted_resume_version(store, profile_id: str, application_id: str,
                                     document_id: str | None = None,
                                     reported_at: str | None = None,
                                     applied_on: str | None = None,
                                     timezone_offset_minutes: int | None = None) -> dict:
    """Correct the revision or applied date while archiving the prior revision."""
    if document_id is None and reported_at is None and applied_on is None:
        raise ValueError("Provide a resume revision or applied date to correct")
    if document_id is not None and (
            not isinstance(document_id, str) or not document_id or len(document_id) > 128):
        raise ValueError("Choose a prepared resume document for this application")
    if reported_at is not None:
        reported_at = _utc(reported_at)
        _reject_future_binding(reported_at)
    if applied_on is not None:
        applied_on = _validate_applied_on(applied_on, timezone_offset_minutes)
    elif reported_at is not None:
        applied_on = _validate_applied_on(reported_at[:10])
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(
            m.applications.c.profile_id, m.applications.c.target).where(
                m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        _require_real(application)
        binding = connection.execute(select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if binding is None:
            raise LookupError("Reported resume version is unavailable for this profile")
        final_reported_at = reported_at if reported_at is not None else _utc(binding["reported_at"])
        final_applied_on = applied_on if applied_on is not None else _applied_on(binding)
        if (final_reported_at == _utc(binding["reported_at"])
                and final_applied_on == _applied_on(binding)
                and document_id is None):
            return _public_binding(binding)
        if document_id is not None:
            document = connection.execute(select(m.documents).where(
                m.documents.c.id == document_id,
                m.documents.c.application_id == application_id,
                m.documents.c.kind == "resume")).mappings().one_or_none()
            if document is None:
                raise ValueError("Choose a prepared resume document for this application")
            values = _binding_values(profile_id, binding_id, document,
                                     final_reported_at, final_applied_on)
        else:
            values = {
                "document_id": binding["document_id"],
                "document_version": binding["document_version"],
                "document_sha256": binding["document_sha256"],
                "variant_id": binding["variant_id"],
                "reported_at": final_reported_at,
                "applied_on": final_applied_on,
            }
        if all(values[key] == binding[key] for key in (
                "document_id", "document_version", "document_sha256", "variant_id")):
            values_changed = (
                final_reported_at != _utc(binding["reported_at"])
                or final_applied_on != _applied_on(binding)
            )
        else:
            values_changed = True
        if not values_changed:
            return _public_binding(binding)
        old_revision = _revision(binding)
        timestamp = now()
        _archive_revision(
            connection, profile_id=profile_id, application_id=application_id,
            binding_id=binding_id, record_kind="binding", record_id=binding_id,
            revision=old_revision, action="CORRECTED",
            snapshot=_binding_snapshot(binding), timestamp=timestamp,
        )
        values.update(revision=old_revision + 1)
        connection.execute(bindings.update().where(
            bindings.c.id == binding_id).values(**values))
        _audit_change(
            connection, profile_id=profile_id, application_id=application_id,
            record_kind="binding", record_id=binding_id, action="CORRECTED",
            revision=old_revision + 1, timestamp=timestamp,
        )
        return _public_binding({**dict(binding), **values})


def retract_submitted_resume_version(store, profile_id: str, application_id: str) -> dict:
    """Retract a resume report and its outcomes without erasing their history."""
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(
            m.applications.c.profile_id, m.applications.c.target).where(
                m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        binding = connection.execute(select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if binding is None:
            raise LookupError("Reported resume version is unavailable for this profile")
        timestamp = now()
        old_revision = _revision(binding)
        _archive_revision(
            connection, profile_id=profile_id, application_id=application_id,
            binding_id=binding_id, record_kind="binding", record_id=binding_id,
            revision=old_revision, action="RETRACTED",
            snapshot=_binding_snapshot(binding), timestamp=timestamp,
        )
        connection.execute(bindings.update().where(bindings.c.id == binding_id).values(
            retracted_at=timestamp, revision=old_revision + 1))
        _audit_change(
            connection, profile_id=profile_id, application_id=application_id,
            record_kind="binding", record_id=binding_id, action="RETRACTED",
            revision=old_revision + 1, timestamp=timestamp,
        )
        event_rows = list(connection.execute(select(events).where(
            events.c.binding_id == binding_id,
            events.c.retracted_at.is_(None)).with_for_update()).mappings())
        for event in event_rows:
            event_revision = _revision(event)
            _archive_revision(
                connection, profile_id=profile_id, application_id=application_id,
                binding_id=binding_id, record_kind="event", record_id=event["id"],
                revision=event_revision, action="RETRACTED",
                snapshot=_event_snapshot(event), timestamp=timestamp,
            )
            connection.execute(events.update().where(events.c.id == event["id"]).values(
                retracted_at=timestamp, revision=event_revision + 1))
            _audit_change(
                connection, profile_id=profile_id, application_id=application_id,
                record_kind="event", record_id=event["id"], action="RETRACTED",
                revision=event_revision + 1, timestamp=timestamp,
            )
    return {"profile_id": profile_id, "application_id": application_id, "retracted": True}


def correct_observed_outcome(store, profile_id: str, application_id: str, event_id: str,
                             kind: str | None = None, observed_at: str | None = None) -> dict:
    """Correct the kind or timestamp of one reported outcome with a revision snapshot."""
    if kind is None and observed_at is None:
        raise ValueError("Provide an outcome kind or observation time to correct")
    if kind is not None and (not isinstance(kind, str) or kind not in OUTCOME_KINDS):
        raise ValueError("Unsupported observed outcome")
    if observed_at is not None:
        observed_at = _utc(observed_at)
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        raise ValueError("Observed outcome identifier is invalid")
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(
            m.applications.c.profile_id, m.applications.c.target).where(
                m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        _require_real(application)
        binding = connection.execute(select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if binding is None:
            raise LookupError("Reported resume version is unavailable for this profile")
        event = connection.execute(select(events).where(
            events.c.id == event_id,
            events.c.binding_id == binding_id,
            events.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if event is None:
            raise LookupError("Reported outcome is unavailable for this profile")
        final_kind = kind if kind is not None else event["kind"]
        final_observed_at = (observed_at if observed_at is not None
                             else _utc(event["observed_at"]))
        _reject_future(final_observed_at)
        if final_kind == event["kind"] and final_observed_at == _utc(event["observed_at"]):
            return {"event_id": event_id, "application_id": application_id,
                    "document_id": binding["document_id"], "variant_id": binding["variant_id"],
                    "kind": final_kind, "observed_at": final_observed_at,
                    "attribution": "USER_REPORTED"}
        old_revision = _revision(event)
        timestamp = now()
        _archive_revision(
            connection, profile_id=profile_id, application_id=application_id,
            binding_id=binding_id, record_kind="event", record_id=event_id,
            revision=old_revision, action="CORRECTED",
            snapshot=_event_snapshot(event), timestamp=timestamp,
        )
        connection.execute(events.update().where(events.c.id == event_id).values(
            kind=final_kind, observed_at=final_observed_at, revision=old_revision + 1))
        _audit_change(
            connection, profile_id=profile_id, application_id=application_id,
            record_kind="event", record_id=event_id, action="CORRECTED",
            revision=old_revision + 1, timestamp=timestamp,
        )
    return {"event_id": event_id, "application_id": application_id,
            "document_id": binding["document_id"], "variant_id": binding["variant_id"],
            "kind": final_kind, "observed_at": final_observed_at,
            "attribution": "USER_REPORTED"}


def retract_observed_outcome(store, profile_id: str, application_id: str,
                             event_id: str) -> dict:
    """Retract one reported outcome while retaining its tombstone and revision."""
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        raise ValueError("Observed outcome identifier is invalid")
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(
            m.applications.c.profile_id, m.applications.c.target).where(
                m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        binding = connection.execute(select(bindings.c.id).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if binding is None:
            raise LookupError("Reported resume version is unavailable for this profile")
        event = connection.execute(select(events).where(
            events.c.id == event_id,
            events.c.binding_id == binding_id,
            events.c.retracted_at.is_(None)).with_for_update()).mappings().one_or_none()
        if event is None:
            raise LookupError("Reported outcome is unavailable for this profile")
        timestamp = now()
        old_revision = _revision(event)
        _archive_revision(
            connection, profile_id=profile_id, application_id=application_id,
            binding_id=binding_id, record_kind="event", record_id=event_id,
            revision=old_revision, action="RETRACTED",
            snapshot=_event_snapshot(event), timestamp=timestamp,
        )
        connection.execute(events.update().where(events.c.id == event_id).values(
            retracted_at=timestamp, revision=old_revision + 1))
        _audit_change(
            connection, profile_id=profile_id, application_id=application_id,
            record_kind="event", record_id=event_id, action="RETRACTED",
            revision=old_revision + 1, timestamp=timestamp,
        )
    return {"application_id": application_id, "event_id": event_id, "retracted": True}


def read_resume_outcome_record(store, profile_id: str, application_id: str) -> dict:
    """Read back one application's saved reports; no report means unknown, not negative."""
    store.profile(profile_id)
    binding_id = identity("resume-outcome-binding", profile_id, application_id)
    with store.read_snapshot() as connection:
        application = connection.execute(select(m.applications.c.profile_id, m.applications.c.target).where(
            m.applications.c.id == application_id)).mappings().one_or_none()
        if application is None or application["profile_id"] != profile_id:
            raise LookupError("Application is unavailable for this profile")
        _require_real(application)
        binding = connection.execute(select(bindings).where(
            bindings.c.id == binding_id,
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None))).mappings().one_or_none()
        rows = [] if binding is None else list(connection.execute(select(events).where(
            events.c.binding_id == binding_id,
            events.c.retracted_at.is_(None))).mappings())
    reported = sorted((_utc(row["observed_at"]), row["kind"], row["id"]) for row in rows)
    return {
        "profile_id": profile_id,
        "application_id": application_id,
        "binding": None if binding is None else _public_binding(binding),
        "events": [{"event_id": row_id, "kind": kind, "observed_at": observed_at,
                    "attribution": "USER_REPORTED"}
                   for observed_at, kind, row_id in reported],
    }


def analyze_resume_outcomes(store, profile_id: str, since: str | None = None,
                            until: str | None = None) -> dict:
    """Count observed milestones by immutable resume variant; absent evidence stays unknown."""
    since = _utc(since) if since is not None else None
    until = _utc(until) if until is not None else None
    if since is not None and until is not None and since > until:
        raise ValueError("Time window starts after it ends")
    store.profile(profile_id)

    def in_day_window(value: str) -> bool:
        day = value[:10]
        return (since is None or day >= since[:10]) and (until is None or day <= until[:10])

    def in_event_window(stored: str) -> bool:
        # Compare canonical spellings: older rows omit zero microseconds, which
        # would sort them before an equal bound if the database compared text.
        value = _utc(stored)
        return (since is None or value >= since) and (until is None or value <= until)

    with store.read_snapshot() as connection:
        # Reports stored for an application that is no longer real never count.
        real_ids = {row["id"] for row in connection.execute(select(
            m.applications.c.id).where(m.applications.c.profile_id == profile_id,
                                       m.applications.c.target == REAL_TARGET)).mappings()}
        selected = [row for row in connection.execute(select(bindings).where(
            bindings.c.profile_id == profile_id,
            bindings.c.retracted_at.is_(None)).order_by(bindings.c.id)).mappings()
            if row["application_id"] in real_ids and in_day_window(_applied_on(row))]
        event_rows = [row for row in connection.execute(select(events).where(
            events.c.binding_id.in_([row["id"] for row in selected]),
            events.c.retracted_at.is_(None)).order_by(events.c.id)).mappings()
            if in_event_window(row["observed_at"])] if selected else []

    observed = {row["id"]: set() for row in selected}
    for row in event_rows:
        category = row["kind"].lower()
        if category not in _CATEGORIES:
            raise ValueError("Unsupported observed outcome")
        observed[row["binding_id"]].add(category)
    grouped = {}
    for row in selected:
        hashes = row["document_sha256"] if isinstance(row["document_sha256"], dict) else {}
        text_digest = hashes.get("txt")
        has_shared_text_identity = (isinstance(text_digest, str)
                                    and _TEXT_SHA256.fullmatch(text_digest) is not None)
        variant_id = row["variant_id"] or resume_variant_id(
            row["profile_id"], row["id"], row["document_sha256"])
        item = grouped.setdefault(variant_id, {
            "variant_id": variant_id,
            "label": (f"Resume variant {variant_id[:8]}"
                      if has_shared_text_identity
                      else f"Document-scoped variant {variant_id[:8]}"),
            "variant_identity": "TEXT_SHA256" if has_shared_text_identity else "DOCUMENT_SCOPED",
            "document_versions": set(),
            "sample_size": 0,
            "counts": {key: 0 for key in _CATEGORIES},
        })
        item["sample_size"] += 1
        item["document_versions"].add(row["document_version"])
        for category in observed[row["id"]]:
            item["counts"][category] += 1
    versions = []
    for key in sorted(grouped):
        item = grouped[key]
        item["document_versions"] = sorted(item["document_versions"])
        item["unknown"] = {category: item["sample_size"] - item["counts"][category]
                           for category in _CATEGORIES}
        item["rates"] = _observed_rates(item["counts"], item["sample_size"])
        item["warnings"] = ([] if item["variant_identity"] == "TEXT_SHA256"
                             else ["VARIANT_IDENTITY_UNAVAILABLE"])
        if item["sample_size"] < _SPARSE_MINIMUM:
            item["warnings"].append("SPARSE_SAMPLE")
        versions.append(item)
    totals = {"counts": {category: sum(item["counts"][category] for item in versions)
                          for category in _CATEGORIES}}
    totals["unknown"] = {category: len(selected) - totals["counts"][category]
                         for category in _CATEGORIES}
    totals["rates"] = _observed_rates(totals["counts"], len(selected))
    return {"profile_id": profile_id, "since": since, "until": until,
            "sample_size": len(selected), "interpretation": "OBSERVATIONAL",
            "minimum_rate_sample_size": _SPARSE_MINIMUM,
            "warnings": ["SELECTION_BIAS", *(["SPARSE_SAMPLE"]
                        if len(selected) < _SPARSE_MINIMUM else [])],
            "totals": totals, "versions": versions}
