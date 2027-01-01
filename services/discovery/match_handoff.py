"""Durable handoff from normalization/deduplication to profile match scoring.

The handoff is an append-only pair of audit events. The staged event is written
in the same transaction that commits normalized, deduplicated canonical jobs;
the consumed event acknowledges completed matching after ``recalculate``
commits. Both events use deterministic IDs, so a restarted worker can resume
at the matching boundary without re-collecting provider data or staging a
second handoff.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, now

MATCH_HANDOFF_STAGED_ACTION = "PIPELINE_MATCH_HANDOFF_STAGED"
MATCH_HANDOFF_STARTED_ACTION = "PIPELINE_MATCH_HANDOFF_STARTED"
MATCH_HANDOFF_MATCHED_ACTION = "PIPELINE_MATCH_HANDOFF_MATCHED"
MATCH_HANDOFF_CONSUMED_ACTION = "PIPELINE_MATCH_HANDOFF_CONSUMED"
MATCH_HANDOFF_PENDING = "PENDING"
MATCH_HANDOFF_CONSUMED = "CONSUMED"
MATCH_HANDOFF_CUTOFF = "MATCH_HANDOFF_CUTOFF"
_UNSET = object()

_SCHEMA_VERSION = 1
MAX_HANDOFF_JOB_IDS = 10_000
MAX_JOB_ID_LENGTH = 128
MAX_CRITERIA_BYTES = 65_536
MAX_SUMMARY_BYTES = 65_536
_SUMMARY_FIELDS = frozenset({
    "jobs_seen", "duplicates", "posting_activity",
    "collection_result", "baseline_match_counts",
})
_STAGED_FIELDS = frozenset({
    "schema_version", "handoff_id", "operation_id", "profile_id",
    "profile_version", "source_id", "search_profile_id", "job_ids",
    "scoring_criteria", "collection_summary", "external_submission_enabled",
})
_MATCHED_FIELDS = frozenset({
    "schema_version", "handoff_id", "operation_id", "profile_id",
    "profile_version", "job_ids", "matched_count",
    "external_submission_enabled",
})
_STARTED_FIELDS = frozenset({
    "schema_version", "handoff_id", "operation_id", "profile_id",
    "profile_version", "job_ids", "sequence", "attempt_count",
    "attempt_event_id", "pre_match_digest", "external_submission_enabled",
})
_SCORING_LINEAGE_FIELDS = frozenset({
    "handoff_id", "operation_id", "profile_id", "profile_version",
    "sequence", "started_event_id", "attempt_count", "attempt_event_id",
    "scope", "post_match_digest",
})
_SCORING_LINEAGE_SCOPES = frozenset({"FULL", "SCOPED"})


def _bounded_text(value, *, field, maximum=128):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"MATCH_HANDOFF_{field}_INVALID")
    return value


def _json_bytes(value, *, field, maximum):
    try:
        encoded = json.dumps(
            value, sort_keys=True, ensure_ascii=False, allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ValueError(f"MATCH_HANDOFF_{field}_INVALID") from None
    data = encoded.encode("utf-8")
    if len(data) > maximum:
        raise ValueError(f"MATCH_HANDOFF_{field}_INVALID")
    return data


def _bounded_operation_attempt(operation_attempt):
    if operation_attempt is None:
        return None
    if type(operation_attempt) is not int or operation_attempt < 1:
        raise ValueError(MATCH_HANDOFF_CUTOFF)
    return operation_attempt


def _live_lease(lease_expires_at):
    if not isinstance(lease_expires_at, str) or not lease_expires_at:
        return False
    try:
        lease = datetime.fromisoformat(lease_expires_at)
        current = datetime.fromisoformat(now())
    except ValueError:
        return False
    if lease.tzinfo is None or lease.utcoffset() is None:
        return False
    if current.tzinfo is None or current.utcoffset() is None:
        return False
    return lease > current


def _validate_operation_cutoff(connection, handoff, *, require_running,
                               expected_attempt, lock=False,
                               observed_operation=_UNSET):
    """Cut off expired, cancelled, or superseded operation attempts.

    Standalone handoff fixtures without an operation row keep their existing
    contract. A live operation row must belong to this DISCOVER lineage; while
    RUNNING it must carry an unexpired lease and no cancellation request.
    Worker calls pass their authority check and must remain on the current
    RUNNING attempt, including replayed consumption after a restarted attempt.
    """
    query = select(
        m.operations.c.kind,
        m.operations.c.entity_id,
        m.operations.c.state,
        m.operations.c.attempt_count,
        m.operations.c.cancel_requested,
        m.operations.c.lease_expires_at,
    ).where(m.operations.c.id == handoff["operation_id"])
    if lock and connection.dialect.name == "postgresql":
        query = query.with_for_update()
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        if (observed_operation is not _UNSET
                and observed_operation is not None):
            raise ValueError(MATCH_HANDOFF_CUTOFF)
        return None
    if row["kind"] != "DISCOVER" or row["entity_id"] != handoff["profile_id"]:
        raise ValueError("MATCH_HANDOFF_SCOPE_MISMATCH")
    if row["state"] == "RUNNING":
        if (bool(row["cancel_requested"])
                or type(row["attempt_count"]) is not int
                or row["attempt_count"] < 1
                or not _live_lease(row["lease_expires_at"])):
            raise ValueError(MATCH_HANDOFF_CUTOFF)
    elif require_running:
        raise ValueError(MATCH_HANDOFF_CUTOFF)
    if (expected_attempt is not None
            and row["attempt_count"] != expected_attempt):
        raise ValueError(MATCH_HANDOFF_CUTOFF)
    snapshot = (
        row["state"], row["attempt_count"], bool(row["cancel_requested"]),
        row["lease_expires_at"],
    )
    if (observed_operation is not _UNSET
            and observed_operation != snapshot):
        raise ValueError(MATCH_HANDOFF_CUTOFF)
    return snapshot


def _validate_job_ids(job_ids):
    if (not isinstance(job_ids, (list, tuple))
            or len(job_ids) > MAX_HANDOFF_JOB_IDS):
        raise ValueError("MATCH_HANDOFF_JOB_IDS_INVALID")
    normalized = []
    for job_id in job_ids:
        if (not isinstance(job_id, str) or not job_id
                or len(job_id) > MAX_JOB_ID_LENGTH):
            raise ValueError("MATCH_HANDOFF_JOB_IDS_INVALID")
        normalized.append(job_id)
    return sorted(set(normalized))


def validate_scoring_criteria(scoring_criteria):
    if not isinstance(scoring_criteria, dict):
        raise ValueError("MATCH_HANDOFF_CRITERIA_INVALID")
    _json_bytes(scoring_criteria, field="CRITERIA", maximum=MAX_CRITERIA_BYTES)
    return scoring_criteria


def validate_collection_summary(collection_summary):
    if (not isinstance(collection_summary, dict)
            or set(collection_summary) != _SUMMARY_FIELDS):
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    jobs_seen = collection_summary.get("jobs_seen")
    duplicates = collection_summary.get("duplicates")
    if type(jobs_seen) is not int or jobs_seen < 0:
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    if type(duplicates) is not int or duplicates < 0:
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    posting_activity = collection_summary.get("posting_activity")
    if not isinstance(posting_activity, dict) or any(
            not isinstance(key, str) or type(value) is not int or value < 0
            for key, value in posting_activity.items()):
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    validation = collection_summary.get("collection_result")
    if validation is not None and not isinstance(validation, dict):
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    baseline = collection_summary.get("baseline_match_counts")
    if not isinstance(baseline, dict) or any(
            not isinstance(profile_id, str) or not profile_id
            or type(count) is not int or count < 0
            for profile_id, count in baseline.items()):
        raise ValueError("MATCH_HANDOFF_SUMMARY_INVALID")
    _json_bytes(
        collection_summary, field="SUMMARY", maximum=MAX_SUMMARY_BYTES,
    )
    return collection_summary


def _handoff_payload(*, handoff_id, operation_id, profile_id, profile_version,
                     source_id, search_profile_id, job_ids, scoring_criteria,
                     collection_summary):
    return {
        "schema_version": _SCHEMA_VERSION,
        "handoff_id": handoff_id,
        "operation_id": operation_id,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "source_id": source_id,
        "search_profile_id": search_profile_id,
        "job_ids": job_ids,
        "scoring_criteria": scoring_criteria,
        "collection_summary": collection_summary,
        "external_submission_enabled": False,
    }


def _validated_payload(payload):
    if (not isinstance(payload, dict)
            or set(payload) != _STAGED_FIELDS
            or payload.get("schema_version") != _SCHEMA_VERSION
            or payload.get("external_submission_enabled") is not False):
        raise ValueError("MATCH_HANDOFF_INVALID")
    handoff_id = _bounded_text(payload.get("handoff_id"), field="ID")
    operation_id = _bounded_text(payload.get("operation_id"), field="OPERATION")
    profile_id = _bounded_text(payload.get("profile_id"), field="PROFILE")
    profile_version = _bounded_text(
        payload.get("profile_version"), field="PROFILE_VERSION",
    )
    source_id = _bounded_text(payload.get("source_id"), field="SOURCE")
    search_profile_id = payload.get("search_profile_id")
    if search_profile_id is not None:
        search_profile_id = _bounded_text(
            search_profile_id, field="SEARCH_PROFILE",
        )
    job_ids = _validate_job_ids(payload.get("job_ids"))
    scoring_criteria = validate_scoring_criteria(
        payload.get("scoring_criteria"),
    )
    collection_summary = validate_collection_summary(
        payload.get("collection_summary"),
    )
    return _handoff_payload(
        handoff_id=handoff_id, operation_id=operation_id,
        profile_id=profile_id, profile_version=profile_version,
        source_id=source_id, search_profile_id=search_profile_id,
        job_ids=job_ids, scoring_criteria=scoring_criteria,
        collection_summary=collection_summary,
    )


def _append_once(connection, event_id, entity_id, action, payload,
                 timestamp=None):
    values = {
        "id": event_id,
        "entity_id": entity_id,
        "action": action,
        "payload": payload,
        "timestamp": timestamp or now(),
    }
    dialect = connection.dialect.name
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id],
        )
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id],
        )
    else:
        if connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == event_id)).first() is not None:
            return False
        connection.execute(m.audit.insert().values(**values))
        return True
    return connection.execute(statement).rowcount > 0


def _consumed_event(connection, handoff_id, *, operation_id=None,
                    profile_id=None):
    consumed_id = identity(
        "pipeline-match-handoff-consumed-v1", handoff_id,
    )
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == consumed_id,
    )).mappings().one_or_none()
    if row is None:
        return None
    payload = row["payload"]
    if (row["action"] != MATCH_HANDOFF_CONSUMED_ACTION
            or not isinstance(payload, dict)
            or payload.get("schema_version") != _SCHEMA_VERSION
            or payload.get("handoff_id") != handoff_id
            or payload.get("external_submission_enabled") is not False):
        raise ValueError("MATCH_HANDOFF_INVALID")
    if operation_id is not None and (
            row["entity_id"] != operation_id
            or payload.get("operation_id") != operation_id):
        raise ValueError("MATCH_HANDOFF_INVALID")
    if profile_id is not None and payload.get("profile_id") != profile_id:
        raise ValueError("MATCH_HANDOFF_INVALID")
    matched_count = payload.get("matched_count")
    if type(matched_count) is not int or matched_count < 0:
        raise ValueError("MATCH_HANDOFF_INVALID")
    consumed_at = payload.get("consumed_at")
    if not isinstance(consumed_at, str) or not consumed_at:
        raise ValueError("MATCH_HANDOFF_INVALID")
    return {
        "event_id": consumed_id,
        "entity_id": row["entity_id"],
        "payload": payload,
        "consumed_at": consumed_at,
    }


def _matched_event_id(handoff_id):
    return identity("pipeline-match-handoff-matched-v1", handoff_id)


def _matched_payload(handoff):
    return {
        "schema_version": _SCHEMA_VERSION,
        "handoff_id": handoff["handoff_id"],
        "operation_id": handoff["operation_id"],
        "profile_id": handoff["profile_id"],
        "profile_version": handoff["profile_version"],
        "job_ids": list(handoff["job_ids"]),
        "matched_count": len(handoff["job_ids"]),
        "external_submission_enabled": False,
    }


def _matched_event(connection, handoff):
    """Return the durable completed matching result for one handoff, or None."""
    matched_id = _matched_event_id(handoff["handoff_id"])
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == matched_id,
    )).mappings().one_or_none()
    if row is None:
        return None
    payload = row["payload"]
    if (row["action"] != MATCH_HANDOFF_MATCHED_ACTION
            or row["entity_id"] != handoff["operation_id"]
            or not isinstance(payload, dict)
            or set(payload) != _MATCHED_FIELDS
            or payload.get("schema_version") != _SCHEMA_VERSION
            or payload.get("handoff_id") != handoff["handoff_id"]
            or payload.get("operation_id") != handoff["operation_id"]
            or payload.get("profile_id") != handoff["profile_id"]
            or payload.get("profile_version") != handoff["profile_version"]
            or payload.get("job_ids") != list(handoff["job_ids"])
            or payload.get("matched_count") != len(handoff["job_ids"])
            or payload.get("external_submission_enabled") is not False):
        raise ValueError("MATCH_HANDOFF_INVALID")
    return payload


def _started_event_id(handoff_id, sequence):
    return identity(
        "pipeline-match-handoff-started-v1", handoff_id, str(sequence),
    )


def _attempt_lineage_event_id(connection, operation_id, attempt_count):
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.payload,
    ).where(
        m.audit.c.entity_id == operation_id,
        m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
    ).order_by(
        m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
    ).limit(101)).mappings()
    for row in rows:
        payload = row["payload"]
        if (isinstance(payload, dict)
                and set(payload) == {"attempt_count"}
                and type(payload["attempt_count"]) is int
                and payload["attempt_count"] == attempt_count):
            return row["id"]
    return None


def _started_entries(connection, handoff):
    rows = list(connection.execute(select(m.audit).where(
        m.audit.c.entity_id == handoff["operation_id"],
        m.audit.c.action == MATCH_HANDOFF_STARTED_ACTION,
    ).order_by(
        m.audit.c.timestamp.asc(), m.audit.c.id.asc(),
    )).mappings())
    entries = []
    seen_sequences = set()
    for row in rows:
        payload = row["payload"]
        if (not isinstance(payload, dict)
                or set(payload) != _STARTED_FIELDS
                or payload.get("schema_version") != _SCHEMA_VERSION
                or payload.get("handoff_id") != handoff["handoff_id"]
                or payload.get("operation_id") != handoff["operation_id"]
                or payload.get("profile_id") != handoff["profile_id"]
                or payload.get("profile_version") != handoff["profile_version"]
                or payload.get("job_ids") != list(handoff["job_ids"])
                or payload.get("external_submission_enabled") is not False):
            raise ValueError("MATCH_HANDOFF_INVALID")
        sequence = payload.get("sequence")
        if (type(sequence) is not int or sequence < 1
                or sequence in seen_sequences):
            raise ValueError("MATCH_HANDOFF_INVALID")
        attempt_count = payload.get("attempt_count")
        attempt_event_id = payload.get("attempt_event_id")
        if type(attempt_count) is not int or attempt_count < 0:
            raise ValueError("MATCH_HANDOFF_INVALID")
        if attempt_count == 0:
            if attempt_event_id is not None:
                raise ValueError("MATCH_HANDOFF_INVALID")
        elif not isinstance(attempt_event_id, str) or not attempt_event_id:
            raise ValueError("MATCH_HANDOFF_INVALID")
        digest = payload.get("pre_match_digest")
        if (not isinstance(digest, str) or len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)):
            raise ValueError("MATCH_HANDOFF_INVALID")
        if row["id"] != _started_event_id(handoff["handoff_id"], sequence):
            raise ValueError("MATCH_HANDOFF_INVALID")
        seen_sequences.add(sequence)
        entries.append({
            "row_id": row["id"],
            "timestamp": row["timestamp"],
            "payload": payload,
        })
    entries.sort(key=lambda entry: entry["payload"]["sequence"])
    if [entry["payload"]["sequence"] for entry in entries] != list(
            range(1, len(entries) + 1)):
        raise ValueError("MATCH_HANDOFF_INVALID")
    return entries


def _candidate_match_state(connection, handoff):
    job_ids = list(handoff["job_ids"])
    existing_job_ids = set()
    matched_job_ids = set()
    records = []
    for offset in range(0, len(job_ids), 500):
        chunk = job_ids[offset:offset + 500]
        existing_job_ids.update(connection.execute(select(
            m.jobs.c.id,
        ).where(m.jobs.c.id.in_(chunk))).scalars())
        for row in connection.execute(select(
            m.matches.c.id,
            m.matches.c.job_id,
            m.matches.c.profile_id,
            m.matches.c.profile_version,
            m.matches.c.score,
            m.matches.c.missing,
            m.matches.c.components,
        ).where(
            m.matches.c.profile_id == handoff["profile_id"],
            m.matches.c.profile_version == handoff["profile_version"],
            m.matches.c.job_id.in_(chunk),
        )).mappings():
            matched_job_ids.add(row["job_id"])
            records.append({
                "id": row["id"],
                "job_id": row["job_id"],
                "profile_id": row["profile_id"],
                "profile_version": row["profile_version"],
                "score": row["score"],
                "missing": row["missing"],
                "components": row["components"],
            })
    records.sort(key=lambda record: (record["job_id"], record["id"]))
    try:
        encoded = json.dumps(
            records, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise ValueError("MATCH_HANDOFF_INVALID") from None
    return (
        existing_job_ids, matched_job_ids,
        hashlib.sha256(encoded).hexdigest(),
    )


def _validate_started_lineage(connection, handoff, entry, observed_operation):
    payload = entry["payload"]
    attempt_count = payload["attempt_count"]
    if attempt_count == 0:
        return observed_operation is None or observed_operation[1] == 0
    if observed_operation is None:
        return False
    current_attempt = observed_operation[1]
    if type(current_attempt) is not int or current_attempt < attempt_count:
        return False
    row = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.id == payload["attempt_event_id"],
        m.audit.c.entity_id == handoff["operation_id"],
        m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
    )).scalar_one_or_none()
    return (
        isinstance(row, dict)
        and set(row) == {"attempt_count"}
        and type(row["attempt_count"]) is int
        and row["attempt_count"] == attempt_count
    )


def _valid_digest(value):
    return (
        isinstance(value, str) and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _scoring_lineage(payload):
    """Return lineage-bearing scoring metadata, or None for a plain audit."""
    if not isinstance(payload, dict):
        raise ValueError("MATCH_HANDOFF_INVALID")
    if "match_handoff" not in payload:
        return None
    lineage = payload["match_handoff"]
    if (not isinstance(lineage, dict)
            or set(lineage) != _SCORING_LINEAGE_FIELDS
            or payload.get("profile_version")
            != lineage.get("profile_version")):
        raise ValueError("MATCH_HANDOFF_INVALID")
    handoff_id = _bounded_text(lineage.get("handoff_id"), field="ID")
    operation_id = _bounded_text(
        lineage.get("operation_id"), field="OPERATION",
    )
    profile_id = _bounded_text(lineage.get("profile_id"), field="PROFILE")
    profile_version = _bounded_text(
        lineage.get("profile_version"), field="PROFILE_VERSION",
    )
    sequence = lineage.get("sequence")
    if type(sequence) is not int or sequence < 1:
        raise ValueError("MATCH_HANDOFF_INVALID")
    started_event_id = lineage.get("started_event_id")
    if started_event_id != _started_event_id(handoff_id, sequence):
        raise ValueError("MATCH_HANDOFF_INVALID")
    attempt_count = lineage.get("attempt_count")
    attempt_event_id = lineage.get("attempt_event_id")
    if type(attempt_count) is not int or attempt_count < 0:
        raise ValueError("MATCH_HANDOFF_INVALID")
    if attempt_count == 0:
        if attempt_event_id is not None:
            raise ValueError("MATCH_HANDOFF_INVALID")
    elif not isinstance(attempt_event_id, str) or not attempt_event_id:
        raise ValueError("MATCH_HANDOFF_INVALID")
    scope = lineage.get("scope")
    if scope not in _SCORING_LINEAGE_SCOPES:
        raise ValueError("MATCH_HANDOFF_INVALID")
    if not _valid_digest(lineage.get("post_match_digest")):
        raise ValueError("MATCH_HANDOFF_INVALID")
    return {
        "handoff_id": handoff_id,
        "operation_id": operation_id,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "sequence": sequence,
        "started_event_id": started_event_id,
        "attempt_count": attempt_count,
        "attempt_event_id": attempt_event_id,
        "scope": scope,
        "post_match_digest": lineage["post_match_digest"],
    }


def _profile_scoring_audits(connection, handoff):
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.timestamp, m.audit.c.payload,
    ).where(
        m.audit.c.entity_id == handoff["profile_id"],
        m.audit.c.action == "MATCHES_RECALCULATED",
    ).order_by(
        m.audit.c.timestamp.asc(), m.audit.c.id.asc(),
    )).mappings()
    audits = []
    for row in rows:
        payload = row["payload"]
        if (isinstance(payload, dict)
                and payload.get("profile_version")
                != handoff["profile_version"]):
            continue
        audits.append({
            "id": row["id"],
            "timestamp": row["timestamp"],
            "payload": payload,
        })
    return audits


def _lineage_started_job_ids(connection, lineage):
    row = connection.execute(select(
        m.audit.c.entity_id, m.audit.c.payload,
    ).where(
        m.audit.c.id == lineage["started_event_id"],
        m.audit.c.action == MATCH_HANDOFF_STARTED_ACTION,
    )).mappings().one_or_none()
    if row is None or row["entity_id"] != lineage["operation_id"]:
        return None
    payload = row["payload"]
    if (not isinstance(payload, dict)
            or set(payload) != _STARTED_FIELDS
            or payload.get("schema_version") != _SCHEMA_VERSION
            or payload.get("handoff_id") != lineage["handoff_id"]
            or payload.get("operation_id") != lineage["operation_id"]
            or payload.get("profile_id") != lineage["profile_id"]
            or payload.get("profile_version") != lineage["profile_version"]
            or payload.get("sequence") != lineage["sequence"]
            or payload.get("attempt_count") != lineage["attempt_count"]
            or payload.get("attempt_event_id") != lineage["attempt_event_id"]
            or payload.get("external_submission_enabled") is not False):
        return None
    try:
        return set(_validate_job_ids(payload.get("job_ids")))
    except ValueError:
        return None


def _build_scoring_lineage(connection, handoff, entry, *, scope):
    payload = entry["payload"]
    _, _, digest = _candidate_match_state(connection, handoff)
    return {
        "handoff_id": handoff["handoff_id"],
        "operation_id": handoff["operation_id"],
        "profile_id": handoff["profile_id"],
        "profile_version": handoff["profile_version"],
        "sequence": payload["sequence"],
        "started_event_id": entry["row_id"],
        "attempt_count": payload["attempt_count"],
        "attempt_event_id": payload["attempt_event_id"],
        "scope": scope,
        "post_match_digest": digest,
    }


def _committed_match_result(connection, handoff, entry, observed_operation):
    """Detect a matching result proven by lineage-bound scoring evidence.

    Returns whether this handoff's own completed result is proven and, if so,
    the staged candidates whose rows may have been touched by later overlapping
    handoff work and therefore need scoped recalculation. Non-handoff scoring,
    malformed lineage, or changed candidates outside attributable handoff
    overlap fail closed to a full staged recalculation.
    """
    entry_payload = entry["payload"]
    if not _validate_started_lineage(
            connection, handoff, entry, observed_operation):
        return False, ()
    audits = _profile_scoring_audits(connection, handoff)
    parsed = []
    own_full_index = None
    own_full = None
    for index, audit in enumerate(audits):
        try:
            lineage = _scoring_lineage(audit["payload"])
        except ValueError:
            parsed.append((audit, None, True))
            continue
        parsed.append((audit, lineage, False))
        if lineage is None:
            continue
        if (lineage["handoff_id"] == handoff["handoff_id"]
                and lineage["operation_id"] == handoff["operation_id"]
                and lineage["profile_id"] == handoff["profile_id"]
                and lineage["profile_version"] == handoff["profile_version"]
                and lineage["sequence"] == entry_payload["sequence"]
                and lineage["started_event_id"] == entry["row_id"]
                and lineage["attempt_count"] == entry_payload["attempt_count"]
                and lineage["attempt_event_id"]
                == entry_payload["attempt_event_id"]
                and lineage["scope"] == "FULL"):
            own_full_index = index
            own_full = lineage
    if own_full_index is None or own_full is None:
        return False, ()
    existing_job_ids, matched_job_ids, digest = _candidate_match_state(
        connection, handoff,
    )
    if not existing_job_ids <= matched_job_ids:
        return False, ()
    staged_job_ids = set(handoff["job_ids"])
    overlap = set()
    for _, lineage, malformed in parsed[own_full_index + 1:]:
        if malformed or lineage is None:
            return False, ()
        if (lineage["handoff_id"] == handoff["handoff_id"]
                and lineage["operation_id"] == handoff["operation_id"]
                and lineage["profile_id"] == handoff["profile_id"]
                and lineage["profile_version"] == handoff["profile_version"]):
            if _lineage_started_job_ids(connection, lineage) is None:
                return False, ()
            continue
        other_job_ids = _lineage_started_job_ids(connection, lineage)
        if other_job_ids is None:
            return False, ()
        overlap.update(staged_job_ids & other_job_ids)
    if digest == own_full["post_match_digest"]:
        return True, ()
    if not overlap:
        return False, ()
    return True, tuple(sorted(overlap))


def _write_started_event(store, handoff, observed_operation):
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        entries = _started_entries(connection, handoff)
        sequence = (entries[-1]["payload"]["sequence"] + 1) if entries else 1
        attempt_count = (
            observed_operation[1] if observed_operation is not None else 0
        )
        if type(attempt_count) is not int or attempt_count < 0:
            raise ValueError("MATCH_HANDOFF_INVALID")
        attempt_event_id = None
        if attempt_count > 0:
            attempt_event_id = _attempt_lineage_event_id(
                connection, handoff["operation_id"], attempt_count,
            )
            if attempt_event_id is None:
                raise ValueError("MATCH_HANDOFF_INVALID")
        _, _, pre_match_digest = _candidate_match_state(connection, handoff)
        payload = {
            "schema_version": _SCHEMA_VERSION,
            "handoff_id": handoff["handoff_id"],
            "operation_id": handoff["operation_id"],
            "profile_id": handoff["profile_id"],
            "profile_version": handoff["profile_version"],
            "job_ids": list(handoff["job_ids"]),
            "sequence": sequence,
            "attempt_count": attempt_count,
            "attempt_event_id": attempt_event_id,
            "pre_match_digest": pre_match_digest,
            "external_submission_enabled": False,
        }
        _append_once(
            connection,
            _started_event_id(handoff["handoff_id"], sequence),
            handoff["operation_id"], MATCH_HANDOFF_STARTED_ACTION,
            payload, timestamp=now(),
        )
        stored = _started_entries(connection, handoff)
        if (not stored
                or stored[-1]["payload"]["sequence"] != sequence):
            raise ValueError("MATCH_HANDOFF_INVALID")
        return stored[-1]


def _project(payload, *, state, consumed_at=None):
    return {
        "handoff_id": payload["handoff_id"],
        "operation_id": payload["operation_id"],
        "profile_id": payload["profile_id"],
        "profile_version": payload["profile_version"],
        "source_id": payload["source_id"],
        "search_profile_id": payload["search_profile_id"],
        "job_ids": list(payload["job_ids"]),
        "scoring_criteria": payload["scoring_criteria"],
        "collection_summary": payload["collection_summary"],
        "state": state,
        "consumed_at": consumed_at,
        "external_submission_enabled": False,
    }


def stage_match_handoff(connection, *, operation_id, profile_id, profile_version,
                        source_id, search_profile_id=None, scoring_criteria,
                        job_ids, collection_summary, created_at=None):
    """Persist one idempotent normalization/dedupe -> matching handoff.

    Callers invoke this inside the collection transaction that committed the
    normalized, deduplicated canonical jobs. Re-staging the same lineage is
    accepted only when the complete handoff payload is identical.
    """
    operation_id = _bounded_text(operation_id, field="OPERATION")
    profile_id = _bounded_text(profile_id, field="PROFILE")
    profile_version = _bounded_text(
        profile_version, field="PROFILE_VERSION",
    )
    source_id = _bounded_text(source_id, field="SOURCE")
    if search_profile_id is not None:
        search_profile_id = _bounded_text(
            search_profile_id, field="SEARCH_PROFILE",
        )
    normalized_job_ids = _validate_job_ids(job_ids)
    validate_scoring_criteria(scoring_criteria)
    validate_collection_summary(collection_summary)
    handoff_id = identity(
        "pipeline-match-handoff-staged-v1", operation_id, profile_id,
        source_id, search_profile_id or "",
    )
    payload = _handoff_payload(
        handoff_id=handoff_id, operation_id=operation_id,
        profile_id=profile_id, profile_version=profile_version,
        source_id=source_id, search_profile_id=search_profile_id,
        job_ids=normalized_job_ids, scoring_criteria=scoring_criteria,
        collection_summary=collection_summary,
    )
    _append_once(
        connection, handoff_id, operation_id,
        MATCH_HANDOFF_STAGED_ACTION, payload, timestamp=created_at,
    )
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == handoff_id,
    )).mappings().one_or_none()
    if (row is None
            or row["action"] != MATCH_HANDOFF_STAGED_ACTION
            or row["entity_id"] != operation_id):
        raise ValueError("MATCH_HANDOFF_CONFLICT")
    existing = _validated_payload(row["payload"])
    if _json_bytes(
            existing, field="CONFLICT", maximum=2_000_000,
    ) != _json_bytes(payload, field="CONFLICT", maximum=2_000_000):
        raise ValueError("MATCH_HANDOFF_CONFLICT")
    consumed = _consumed_event(
        connection, handoff_id, operation_id=operation_id,
        profile_id=profile_id,
    )
    return _project(
        payload,
        state=MATCH_HANDOFF_CONSUMED if consumed else MATCH_HANDOFF_PENDING,
        consumed_at=consumed["consumed_at"] if consumed else None,
    )


def read_match_handoff(store, handoff_id):
    """Return one durable handoff and its current state, or None."""
    handoff_id = _bounded_text(handoff_id, field="ID")
    with store.engine.connect() as connection:
        row = connection.execute(select(m.audit).where(
            m.audit.c.id == handoff_id,
        )).mappings().one_or_none()
        if row is None:
            return None
        if row["action"] != MATCH_HANDOFF_STAGED_ACTION:
            raise ValueError("MATCH_HANDOFF_INVALID")
        payload = _validated_payload(row["payload"])
        if (payload["handoff_id"] != handoff_id
                or payload["operation_id"] != row["entity_id"]):
            raise ValueError("MATCH_HANDOFF_INVALID")
        consumed = _consumed_event(
            connection, handoff_id,
            operation_id=payload["operation_id"],
            profile_id=payload["profile_id"],
        )
    return _project(
        payload,
        state=MATCH_HANDOFF_CONSUMED if consumed else MATCH_HANDOFF_PENDING,
        consumed_at=consumed["consumed_at"] if consumed else None,
    )


def find_operation_match_handoff(store, operation_id):
    """Return the single staged handoff for one operation attempt, if any."""
    operation_id = _bounded_text(operation_id, field="OPERATION")
    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.audit).where(
            m.audit.c.entity_id == operation_id,
            m.audit.c.action == MATCH_HANDOFF_STAGED_ACTION,
        ).order_by(
            m.audit.c.timestamp.asc(), m.audit.c.id.asc(),
        )).mappings())
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError("MATCH_HANDOFF_SCOPE_MISMATCH")
        row = rows[0]
        payload = _validated_payload(row["payload"])
        if (payload["handoff_id"] != row["id"]
                or payload["operation_id"] != operation_id):
            raise ValueError("MATCH_HANDOFF_INVALID")
        consumed = _consumed_event(
            connection, row["id"], operation_id=operation_id,
            profile_id=payload["profile_id"],
        )
    return _project(
        payload,
        state=MATCH_HANDOFF_CONSUMED if consumed else MATCH_HANDOFF_PENDING,
        consumed_at=consumed["consumed_at"] if consumed else None,
    )


def consume_match_handoff(store, handoff_id, *, check=None,
                          profile_version=None,
                          allow_source_less_discovery=False,
                          recalculate_fn=None,
                          scoring_options=None,
                          operation_attempt=None):
    """Score the staged deduplicated candidates and acknowledge the handoff.

    Matching writes and the handoff acknowledgement are separate transactions.
    Replaying after the matching commit but before acknowledgement is safe
    because ``recalculate`` upserts each match and the acknowledgement event
    has a deterministic ID. Cancellation, pause, an expired lease, or a
    superseded attempt is cut off before work and again in the acknowledgement
    transaction, leaving the handoff PENDING for an idempotent retry instead
    of recording a consumed receipt for an unauthorized attempt.
    """
    operation_attempt = _bounded_operation_attempt(operation_attempt)
    authority_check = check
    check = check or (lambda: None)
    handoff = read_match_handoff(store, handoff_id)
    if handoff is None:
        raise ValueError("MATCH_HANDOFF_NOT_FOUND")
    check()
    # Consumption always scores the profile snapshot admitted when the handoff
    # was staged. A caller-supplied version may confirm that snapshot but may
    # never substitute a later profile edit after pause or process restart.
    if (profile_version is not None
            and profile_version != handoff["profile_version"]):
        raise ValueError("MATCH_HANDOFF_CONFLICT")
    require_running = authority_check is not None or operation_attempt is not None
    with store.engine.connect() as connection:
        observed_operation = _validate_operation_cutoff(
            connection, handoff, require_running=require_running,
            expected_attempt=operation_attempt,
        )
        matched_marker = _matched_event(connection, handoff)
        started_entries = _started_entries(connection, handoff)
        scoped_recalculate_ids = ()
        if started_entries:
            committed_result, scoped_recalculate_ids = _committed_match_result(
                connection, handoff, started_entries[-1],
                observed_operation,
            )
        else:
            committed_result = False
    if handoff["state"] == MATCH_HANDOFF_CONSUMED:
        return _consumed_result(handoff, replayed=True)
    if handoff["state"] != MATCH_HANDOFF_PENDING:
        raise ValueError("MATCH_HANDOFF_INVALID")
    recalculate_job_ids = None
    scoring_entry = None
    scoring_scope = None
    if not committed_result:
        scoring_entry = _write_started_event(
            store, handoff, observed_operation,
        )
        # A collection handoff contains only postings observed in that run.
        # Keep the source's prior active jobs in the scoring set as ordinary
        # discovery does, so edits to saved-search criteria refresh old scores.
        source_jobs = ()
        if handoff["search_profile_id"] is not None:
            from sqlalchemy.exc import NoResultFound
            from services.discovery.search_profiles import get_search_profile
            from workers.tasks import _saved_search_candidate_job_ids
            try:
                search_profile = get_search_profile(store, handoff["search_profile_id"])
            except NoResultFound:
                search_profile = None
            if (search_profile is not None
                    and search_profile["profile_id"] == handoff["profile_id"]):
                search_profile = {
                    **search_profile,
                    "criteria": handoff["scoring_criteria"],
                }
                source_jobs = _saved_search_candidate_job_ids(
                    store, handoff["source_id"], search_profile,
                )
        recalculate_job_ids = sorted(set(handoff["job_ids"]) | set(source_jobs))
        scoring_scope = "FULL"
    elif scoped_recalculate_ids:
        recalculate_job_ids = list(scoped_recalculate_ids)
        scoring_entry = started_entries[-1]
        scoring_scope = "SCOPED"
    if recalculate_job_ids is not None:
        if recalculate_fn is None:
            from services.discovery.matching import recalculate as recalculate_fn

        def scoring_lineage(connection):
            return _build_scoring_lineage(
                connection, handoff, scoring_entry, scope=scoring_scope,
            )

        recalculate_fn(
            store, handoff["profile_id"],
            profile_version=handoff["profile_version"],
            check=check, candidate_job_ids=recalculate_job_ids,
            scoring_criteria=handoff["scoring_criteria"],
            allow_source_less_discovery=allow_source_less_discovery,
            scoring_lineage=scoring_lineage,
            **(scoring_options or {}),
        )
    if matched_marker is None:
        # Record completed matching durably before acknowledgement so a later
        # restarted attempt replays the result even if acknowledgement rolls
        # back, cancellation pauses the retry boundary, or a process stops
        # between the committed matching transaction and this marker write.
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            _append_once(
                connection, _matched_event_id(handoff["handoff_id"]),
                handoff["operation_id"], MATCH_HANDOFF_MATCHED_ACTION,
                _matched_payload(handoff), timestamp=now(),
            )
            stored_result = _matched_event(connection, handoff)
            if stored_result is None:
                raise ValueError("MATCH_HANDOFF_INVALID")
    check()
    consumed_at = now()
    consumed_id = identity(
        "pipeline-match-handoff-consumed-v1", handoff["handoff_id"],
    )
    consumed_payload = {
        "schema_version": _SCHEMA_VERSION,
        "handoff_id": handoff["handoff_id"],
        "operation_id": handoff["operation_id"],
        "profile_id": handoff["profile_id"],
        "profile_version": handoff["profile_version"],
        "matched_count": len(handoff["job_ids"]),
        "consumed_at": consumed_at,
        "external_submission_enabled": False,
    }
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _validate_operation_cutoff(
            connection, handoff, require_running=require_running,
            expected_attempt=operation_attempt, lock=True,
            observed_operation=observed_operation,
        )
        inserted = _append_once(
            connection, consumed_id, handoff["operation_id"],
            MATCH_HANDOFF_CONSUMED_ACTION, consumed_payload,
            timestamp=consumed_at,
        )
        row = connection.execute(select(m.audit).where(
            m.audit.c.id == consumed_id,
        )).mappings().one_or_none()
        if row is None or row["action"] != MATCH_HANDOFF_CONSUMED_ACTION:
            raise ValueError("MATCH_HANDOFF_INVALID")
        existing_consumed = _consumed_event(
            connection, handoff["handoff_id"],
            operation_id=handoff["operation_id"],
            profile_id=handoff["profile_id"],
        )
        if existing_consumed is None:
            raise ValueError("MATCH_HANDOFF_INVALID")
        payload = existing_consumed["payload"]
        if (existing_consumed["entity_id"] != handoff["operation_id"]
                or payload.get("operation_id") != handoff["operation_id"]
                or payload.get("profile_id") != handoff["profile_id"]
                or payload.get("matched_count") != len(handoff["job_ids"])):
            raise ValueError("MATCH_HANDOFF_CONFLICT")
        consumed_at = existing_consumed["consumed_at"]
    return _consumed_result(
        {**handoff, "consumed_at": consumed_at},
        replayed=not inserted,
    )


def _consumed_result(handoff, *, replayed):
    return {
        "handoff_id": handoff["handoff_id"],
        "operation_id": handoff["operation_id"],
        "profile_id": handoff["profile_id"],
        "profile_version": handoff["profile_version"],
        "source_id": handoff["source_id"],
        "search_profile_id": handoff["search_profile_id"],
        "state": MATCH_HANDOFF_CONSUMED,
        "matched_job_ids": list(handoff["job_ids"]),
        "consumed_at": handoff["consumed_at"],
        "replayed": replayed,
        "external_submission_enabled": False,
    }


__all__ = [
    "MATCH_HANDOFF_CONSUMED",
    "MATCH_HANDOFF_CONSUMED_ACTION",
    "MATCH_HANDOFF_CUTOFF",
    "MATCH_HANDOFF_MATCHED_ACTION",
    "MATCH_HANDOFF_PENDING",
    "MATCH_HANDOFF_STAGED_ACTION",
    "MATCH_HANDOFF_STARTED_ACTION",
    "consume_match_handoff",
    "find_operation_match_handoff",
    "read_match_handoff",
    "stage_match_handoff",
    "validate_collection_summary",
    "validate_scoring_criteria",
]
