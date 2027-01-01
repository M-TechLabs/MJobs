"""Immutable captured match batches for one owned saved-search context.

This persistence primitive does not choose membership, calculate scores, enqueue
work or make the existing Jobs/explanation consumers search scoped.
"""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from math import isfinite
import re

from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.matching.scoring_profiles import resolve_role_scoring_profile


MAX_RESULTS = 10_000
MAX_BATCH_BYTES = 16 * 1024 * 1024
_QUERY_CHUNK = 500
_HASH = re.compile(r"^[0-9a-f]{64}$")
_CONTEXT_FIELDS = {
    "schema_version", "profile_id", "profile_version", "profile_input_sha256",
    "search_profile_id", "search_input_sha256", "scoring_profile_id",
    "scoring_profile_version", "scoring_profile_sha256",
    "feedback_preferences_sha256",
}
_LEGACY_CONTEXT_FIELDS = _CONTEXT_FIELDS - {"feedback_preferences_sha256"}
_RESULT_FIELDS = {"job_id", "job_input_sha256", "score", "missing", "components"}


def _json(value, depth=0):
    if depth > 32:
        raise ValueError("SEARCH_MATCH_JSON_INVALID")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float and isfinite(value):
        return
    if type(value) is list:
        for item in value:
            _json(item, depth + 1)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _json(item, depth + 1)
        return
    raise ValueError("SEARCH_MATCH_JSON_INVALID")


def _bytes(value):
    _json(value)
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _hash(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _token(value, maximum=128):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > maximum):
        raise ValueError("SEARCH_MATCH_IDENTIFIER_INVALID")
    return value


def _digest(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError("SEARCH_MATCH_DIGEST_INVALID")
    return value


def _instant(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("SEARCH_MATCH_EVALUATION_TIME_INVALID") from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("SEARCH_MATCH_EVALUATION_TIME_INVALID")
    return value.astimezone(timezone.utc).isoformat()


def job_input_sha256(job):
    """Hash the complete persisted canonical-job row used by the current scorer."""
    # SQLAlchemy RowMapping column keys can be quoted_name string subclasses.
    # Normalize only this row boundary; nested JSON and nonstring keys retain
    # the strict validator, and every column value still contributes to identity.
    row = {str(key) if isinstance(key, str) else key: value
           for key, value in dict(job).items()}
    return _hash(row)


def _locked_scope(connection, profile_id, search_profile_id, *, shared=False):
    profile_id, search_profile_id = _token(profile_id), _token(search_profile_id)
    owner = connection.execute(select(m.profiles.c.id).where(
        m.profiles.c.id == profile_id,
    ).with_for_update(read=shared)).scalar_one_or_none()
    if owner is None:
        raise NoResultFound("Saved search not found")
    search = connection.execute(select(m.search_profiles).where(
        m.search_profiles.c.id == search_profile_id,
        m.search_profiles.c.profile_id == profile_id,
    ).with_for_update(read=shared)).mappings().one_or_none()
    deleted = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == search_profile_id,
        m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED",
    ).limit(1)).first()
    if search is None or deleted is not None:
        raise NoResultFound("Saved search not found")
    return dict(search)


def _current_context(store, connection, search):
    profile = store.profile(search["profile_id"], connection=connection)
    from services.matching.user_match_feedback import list_feedback_preferences
    feedback_preferences = list_feedback_preferences(
        store, search["profile_id"], connection=connection,
    )["items"]
    return context_from_inputs(store, search, profile, feedback_preferences)


def context_from_inputs(store, search, profile, feedback_preferences):
    """Bind the exact profile and ordered feedback supplied to the scorer."""
    if profile["id"] != search["profile_id"]:
        raise ValueError("SEARCH_MATCH_CONTEXT_INVALID")
    criteria, source_ids = search["criteria"], search["source_ids"]
    if not isinstance(criteria, dict) or not isinstance(source_ids, list):
        raise ValueError("SEARCH_MATCH_SEARCH_INPUTS_INVALID")
    source_ids = sorted({_token(source_id) for source_id in source_ids})
    configured = criteria.get("role_scoring_profile")
    if configured is None:
        scoring = None
    else:
        if not isinstance(configured, dict):
            raise ValueError("SEARCH_MATCH_SEARCH_INPUTS_INVALID")
        family = configured.get("role_family")
        if not isinstance(family, str):
            raise ValueError("SEARCH_MATCH_SEARCH_INPUTS_INVALID")
        scoring = resolve_role_scoring_profile(family, {family: configured}).profile
        if scoring is None:
            raise ValueError("SEARCH_MATCH_SEARCH_INPUTS_INVALID")
    return {
        "schema_version": 1,
        "profile_id": search["profile_id"],
        "profile_version": profile["version"],
        "profile_input_sha256": _hash(store._profile_version_projection(profile)),
        "search_profile_id": search["id"],
        "search_input_sha256": _hash({"criteria": criteria, "source_ids": source_ids}),
        "scoring_profile_id": scoring["id"] if scoring else None,
        "scoring_profile_version": scoring["version"] if scoring else None,
        "scoring_profile_sha256": _hash(scoring) if scoring else None,
        "feedback_preferences_sha256": _hash(feedback_preferences),
    }


def capture_context(store, profile_id, search_profile_id):
    """Capture current owned inputs; disabled saved views remain eligible."""
    with store.read_snapshot() as connection:
        search = _locked_scope(connection, profile_id, search_profile_id, shared=True)
        return _current_context(store, connection, search)


def _context(value):
    if (not isinstance(value, dict) or type(value.get("schema_version")) is not int
            or value["schema_version"] != 1):
        raise ValueError("SEARCH_MATCH_CONTEXT_INVALID")
    fields = set(value)
    if fields == _CONTEXT_FIELDS:
        digest_keys = (
            "profile_version", "profile_input_sha256", "search_input_sha256",
            "feedback_preferences_sha256",
        )
    elif fields == _LEGACY_CONTEXT_FIELDS:
        digest_keys = (
            "profile_version", "profile_input_sha256", "search_input_sha256",
        )
    else:
        raise ValueError("SEARCH_MATCH_CONTEXT_INVALID")
    for key in ("profile_id", "search_profile_id"):
        _token(value[key])
    for key in digest_keys:
        _digest(value[key])
    scoring = [value[key] for key in
               ("scoring_profile_id", "scoring_profile_version", "scoring_profile_sha256")]
    if any(item is not None for item in scoring):
        _token(scoring[0], 200)
        _token(scoring[1], 200)
        _digest(scoring[2])
    return deepcopy(value)


def _context_matches(current, stored):
    if current == stored:
        return True
    if (isinstance(stored, dict) and set(stored) == _LEGACY_CONTEXT_FIELDS
            and current.get("feedback_preferences_sha256") == _hash([])):
        return all(current.get(key) == stored.get(key) for key in _LEGACY_CONTEXT_FIELDS)
    return False


def _results(value):
    if not isinstance(value, list) or len(value) > MAX_RESULTS:
        raise ValueError("SEARCH_MATCH_RESULT_BOUND")
    result, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != _RESULT_FIELDS:
            raise ValueError("SEARCH_MATCH_RESULT_INVALID")
        job_id = _token(row["job_id"])
        if job_id in seen:
            raise ValueError("SEARCH_MATCH_DUPLICATE_JOB")
        seen.add(job_id)
        _digest(row["job_input_sha256"])
        score = row["score"]
        if type(score) not in (int, float) or not 0 <= score <= 100 or not isfinite(score):
            raise ValueError("SEARCH_MATCH_SCORE_INVALID")
        if (not isinstance(row["missing"], list)
                or any(not isinstance(item, str) for item in row["missing"])
                or not isinstance(row["components"], dict)):
            raise ValueError("SEARCH_MATCH_RESULT_INVALID")
        result.append({**deepcopy(row), "score": float(score)})
    result.sort(key=lambda row: row["job_id"])
    if len(_bytes(result)) > MAX_BATCH_BYTES:
        raise ValueError("SEARCH_MATCH_RESULT_BOUND")
    return result


def _jobs_match(connection, results, *, shared=False):
    """Fence persisted job rows in a deterministic order, then verify inputs."""
    expected = {row["job_id"]: row["job_input_sha256"] for row in results}
    ids = sorted(expected)
    found = {}
    order = m.jobs.c.id.collate("C") if connection.dialect.name == "postgresql" else m.jobs.c.id
    for offset in range(0, len(ids), _QUERY_CHUNK):
        rows = connection.execute(select(m.jobs).where(
            m.jobs.c.id.in_(ids[offset:offset + _QUERY_CHUNK]),
        ).order_by(order).with_for_update(read=shared)).mappings()
        for row in rows:
            found[row["id"]] = job_input_sha256(row)
    if found != expected:
        raise ValueError("SEARCH_MATCH_JOB_INPUTS_STALE")


def _payload(context, evaluated_at, results):
    return {"context": context, "evaluated_at": evaluated_at, "results": results}


def _receipt(connection, snapshot):
    context = _context(snapshot["context"])
    request_id = _token(snapshot["request_id"], 64)
    if (snapshot["id"] != identity("selected-search-match-snapshot", context["profile_id"], request_id)
            or type(snapshot["sequence"]) is not int or snapshot["sequence"] < 1
            or context["profile_id"] != snapshot["profile_id"]
            or context["search_profile_id"] != snapshot["search_profile_id"]
            or context["profile_version"] != snapshot["profile_version"]
            or _hash(context) != snapshot["context_sha256"]):
        raise ValueError("SEARCH_MATCH_SNAPSHOT_CORRUPT")
    count = connection.scalar(select(func.count()).select_from(
        m.selected_search_match_results,
    ).where(m.selected_search_match_results.c.snapshot_id == snapshot["id"]))
    if count != snapshot["result_count"] or count > MAX_RESULTS:
        raise ValueError("SEARCH_MATCH_SNAPSHOT_CORRUPT")
    rows = list(connection.execute(select(m.selected_search_match_results).where(
        m.selected_search_match_results.c.snapshot_id == snapshot["id"],
    )).mappings())
    if any(row["id"] != identity("selected-search-match-result", snapshot["id"], row["job_id"])
           for row in rows):
        raise ValueError("SEARCH_MATCH_SNAPSHOT_CORRUPT")
    results = _results([{key: row[key] for key in _RESULT_FIELDS} for row in rows])
    evaluated_at = _instant(snapshot["evaluated_at"])
    if _hash(_payload(context, evaluated_at, results)) != snapshot["batch_sha256"]:
        raise ValueError("SEARCH_MATCH_SNAPSHOT_CORRUPT")
    return {
        "snapshot_id": snapshot["id"], "request_id": snapshot["request_id"],
        "sequence": snapshot["sequence"], "context": context, "evaluated_at": evaluated_at,
        "batch_sha256": snapshot["batch_sha256"], "result_count": count,
        "created_at": snapshot["created_at"], "results": results,
    }


def persist_captured_results(store, *, context, request_id, evaluated_at, results, connection=None):
    """Atomically store one trusted caller's completed scoring batch.

    Context/job freshness is checked under locks. Scorer correctness and complete
    membership are caller obligations; no user-facing consumer is enabled here.
    Exact replay returns the original receipt without promoting its sequence.
    A caller supplying a connection owns its active write transaction, including
    SQLite BEGIN IMMEDIATE, and must roll it back on failure.
    """
    context, results = _context(context), _results(results)
    request_id, evaluated_at = _token(request_id, 64), _instant(evaluated_at)
    batch_sha256 = _hash(_payload(context, evaluated_at, results))
    snapshot_id = identity("selected-search-match-snapshot", context["profile_id"], request_id)
    owned = connection is None
    if not owned and (connection.engine is not store.engine or not connection.in_transaction()):
        raise ValueError("SEARCH_MATCH_TRANSACTION_INVALID")
    with (store.engine.begin() if owned else nullcontext(connection)) as connection:
        if owned and connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        search = _locked_scope(
            connection, context["profile_id"], context["search_profile_id"],
        )
        existing = connection.execute(select(m.selected_search_match_snapshots).where(
            m.selected_search_match_snapshots.c.id == snapshot_id,
        )).mappings().one_or_none()
        if existing is not None:
            if (existing["profile_id"] != context["profile_id"]
                    or existing["search_profile_id"] != context["search_profile_id"]
                    or existing["request_id"] != request_id
                    or existing["batch_sha256"] != batch_sha256):
                raise ValueError("SEARCH_MATCH_REQUEST_CONFLICT")
            return {**_receipt(connection, existing), "replayed": True}
        if not _context_matches(_current_context(store, connection, search), context):
            raise ValueError("SEARCH_MATCH_CONTEXT_STALE")
        _jobs_match(connection, results)
        previous = connection.execute(select(m.selected_search_match_snapshots).where(
            m.selected_search_match_snapshots.c.profile_id == context["profile_id"],
            m.selected_search_match_snapshots.c.search_profile_id == context["search_profile_id"],
        ).order_by(m.selected_search_match_snapshots.c.sequence.desc()).limit(1)).mappings().first()
        if previous is not None and evaluated_at <= _instant(previous["evaluated_at"]):
            raise ValueError("SEARCH_MATCH_EVALUATION_NOT_NEWER")
        sequence = previous["sequence"] + 1 if previous else 1
        snapshot = {
            "id": snapshot_id, "profile_id": context["profile_id"],
            "search_profile_id": context["search_profile_id"],
            "profile_version": context["profile_version"], "context": context,
            "context_sha256": _hash(context), "request_id": request_id,
            "sequence": sequence, "evaluated_at": evaluated_at,
            "batch_sha256": batch_sha256, "result_count": len(results), "created_at": now(),
        }
        connection.execute(m.selected_search_match_snapshots.insert().values(**snapshot))
        for offset in range(0, len(results), _QUERY_CHUNK):
            connection.execute(m.selected_search_match_results.insert(), [{
                "id": identity("selected-search-match-result", snapshot_id, row["job_id"]),
                "snapshot_id": snapshot_id, **row,
            } for row in results[offset:offset + _QUERY_CHUNK]])
        return {**_receipt(connection, snapshot), "replayed": False}


def read_latest_captured_results(store, profile_id, search_profile_id):
    """Read only the newest batch matching current captured inputs, or None.

    This does not assert complete current-view membership. New jobs, lineage and
    visibility changes need the eventual selector/consumer integration.
    Serialization failures propagate; this primitive never silently retries.
    """
    with store.read_snapshot() as connection:
        search = _locked_scope(connection, profile_id, search_profile_id, shared=True)
        current = _current_context(store, connection, search)
        latest = connection.execute(select(m.selected_search_match_snapshots).where(
            m.selected_search_match_snapshots.c.profile_id == profile_id,
            m.selected_search_match_snapshots.c.search_profile_id == search_profile_id,
        ).order_by(m.selected_search_match_snapshots.c.sequence.desc()).limit(1)).mappings().first()
        if latest is None:
            return None
        receipt = _receipt(connection, latest)
        if not _context_matches(current, receipt["context"]):
            raise ValueError("SEARCH_MATCH_CONTEXT_STALE")
        _jobs_match(connection, receipt["results"], shared=True)
        return receipt
