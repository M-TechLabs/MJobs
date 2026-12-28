"""Grounded admission snapshots and deterministic, aging preparation priority.

Redis is transport only. The durable category-serialized claim is authoritative.
At most five hourly promotions put any eligible waiting preparation in tier zero;
immutable enqueue time then puts it ahead of later arrivals. Running work is never
preempted. Retry delays and cancellation remain independent eligibility gates.
"""
from datetime import datetime, timezone
import re

from services.discovery.matching import score_ordinary_match
from services.documents.tailor import target_fingerprint
from services.matching.queue_priority import calculate_job_queue_priority


POLICY = "fresh-preparation-v1"
AGING_SECONDS = 3600
_PUBLIC_QUEUE_PRIORITIES = frozenset({
    "CRITICAL", "HIGH", "NORMAL", "DEFERRED", "STALE", "BACKGROUND",
})
_PUBLIC_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,32})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)


def admission_snapshot(job, profile, timestamp, *, feedback_preferences=None):
    """Freeze the queue decision and its date evidence at admission.

    Provenance is additive to the v1 snapshot. Later job edits or passing time
    do not reinterpret this evidence; only waiting-time aging changes priority.
    """
    explanation = score_ordinary_match(
        job, profile, feedback_preferences=feedback_preferences,
    )
    coverage = explanation["components"]["skill_evidence_coverage"]
    score = explanation["score"] if coverage["possible_weight"] > 0 else None
    priority = calculate_job_queue_priority(job, score, now=timestamp)
    return {"policy": POLICY, "tier": priority["tier"],
            "queue_priority": priority["queue_priority"], "match_score": score,
            "freshness_band": priority["freshness_band"], "enqueued_at": timestamp,
            "timestamp_source": priority["timestamp_source"],
            "timestamp_kind": priority["timestamp_kind"],
            "timestamp_state": priority["timestamp_state"],
            "profile_version": profile["version"], "job_fingerprint": target_fingerprint(job)}


def _instant(value):
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _public_enqueued_at(value):
    if (type(value) is not str or _PUBLIC_INSTANT.fullmatch(value) is None
            or _instant(value) is None):
        return None
    return value


def public_priority_scalar(key, value):
    """Validate the two scheduling scalars shared by public readbacks."""
    if key == "queue_priority":
        return value if type(value) is str and value in _PUBLIC_QUEUE_PRIORITIES else None
    if key == "enqueued_at":
        return _public_enqueued_at(value)
    raise ValueError("UNSUPPORTED_PRIORITY_SCALAR")


def scheduling_key(row, timestamp):
    snapshot = (row["params"] or {}).get("preparation_priority") or {}
    valid = (snapshot.get("policy") == POLICY and type(snapshot.get("tier")) is int
             and 0 <= snapshot["tier"] <= 5)
    # Legacy rows keep their old timestamp and normal priority until completed.
    tier = snapshot["tier"] if valid else 2
    instant = _instant(timestamp)
    enqueued = _instant(snapshot.get("enqueued_at")) if valid else None
    enqueued = enqueued or _instant(row["updated_at"]) or instant
    waited = max(0, (instant - enqueued).total_seconds())
    return max(0, tier - int(waited // AGING_SECONDS)), enqueued, row["id"]


def public_priority(row, timestamp):
    """Expose bounded, frozen date provenance without inferring missing history.

    Older v1 snapshots retain their scheduling fields but have UNKNOWN date
    evidence. First-seen/creation recency is not publication age; future or
    invalid evidence remains unknown even after the supplied date has passed.
    """
    params = row.get("params")
    snapshot = params.get("preparation_priority") if isinstance(params, dict) else None
    if (row.get("kind") != "PREPARE" or not isinstance(snapshot, dict)
            or snapshot.get("policy") != POLICY):
        return None
    tier = snapshot.get("tier")
    queue_priority = public_priority_scalar("queue_priority", snapshot.get("queue_priority"))
    enqueued_at = public_priority_scalar("enqueued_at", snapshot.get("enqueued_at"))
    if (type(tier) is not int or not 0 <= tier <= 5
            or queue_priority is None
            or enqueued_at is None):
        return None
    source = snapshot.get("timestamp_source", "UNKNOWN")
    kind = snapshot.get("timestamp_kind", "UNKNOWN")
    state = snapshot.get("timestamp_state", "UNKNOWN")
    source_kinds = {
        "attributes.reported_posted_at": "POSTED",
        "attributes.reported_posted_at_raw": "POSTED",
        "job.posted_at": "POSTED",
        "attributes.first_seen_at": "FIRST_SEEN",
        "job.created_at": "CREATED",
    }
    if (not isinstance(source, str) or source_kinds.get(source) != kind
            or state not in ("KNOWN", "INVALID", "FUTURE")
            or (source == "attributes.reported_posted_at_raw" and state != "INVALID")):
        source = kind = state = "UNKNOWN"
    date_basis = {
        "POSTED": "POSTING_AGE", "FIRST_SEEN": "FIRST_SEEN_RECENCY",
        "CREATED": "RECORD_CREATION_RECENCY",
    }.get(kind, "UNKNOWN_RECENCY") if state == "KNOWN" else "UNKNOWN_RECENCY"
    return {"tier": tier, "effective_tier": scheduling_key(row, timestamp)[0],
            "queue_priority": queue_priority, "enqueued_at": enqueued_at,
            "aging_interval_seconds": AGING_SECONDS,
            "timestamp_source": source, "timestamp_kind": kind, "timestamp_state": state,
            "basis": f"APPROVED_SKILL_EVIDENCE_AND_{date_basis}"}
