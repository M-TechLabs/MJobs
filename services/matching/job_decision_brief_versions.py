"""Persist and read immutable job decision brief versions (MJ-REF-053)."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any

from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.job_decision_briefs import (
    job_decision_brief_versions as versions,
)


_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MAX_ID = 200


class JobDecisionBriefVersionError(ValueError):
    def __init__(self, code: str, *, status_code: int = 409):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validated_scope(brief: Any) -> dict[str, Any]:
    if not isinstance(brief, Mapping):
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    schema_version = brief.get("schema_version")
    if type(schema_version) is not int or schema_version < 1:
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    scope = brief.get("scope")
    if not isinstance(scope, Mapping):
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    job_id = scope.get("job_id")
    profile_id = scope.get("profile_id")
    if (not isinstance(job_id, str) or not job_id.strip() or len(job_id) > _MAX_ID
            or not isinstance(profile_id, str) or not profile_id.strip()
            or len(profile_id) > _MAX_ID):
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    for field in ("source_version", "source_sha256", "profile_version"):
        if not isinstance(scope.get(field), str) or not _HEX64.fullmatch(scope[field]):
            raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    content_sha256 = brief.get("content_sha256")
    if not isinstance(content_sha256, str) or not _HEX64.fullmatch(content_sha256):
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    expected = _digest({key: value for key, value in brief.items() if key != "content_sha256"})
    if expected != content_sha256:
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_HASH_MISMATCH")
    return {
        "job_id": job_id,
        "profile_id": profile_id,
        "source_version": scope["source_version"],
        "source_sha256": scope["source_sha256"],
        "profile_version": scope["profile_version"],
        "content_sha256": content_sha256,
        "schema_version": schema_version,
    }


def _summary(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "sequence": row["sequence"],
        "source_version": row["source_version"],
        "source_sha256": row["source_sha256"],
        "profile_version": row["profile_version"],
        "content_sha256": row["content_sha256"],
        "schema_version": row["schema_version"],
        "recorded_at": row["recorded_at"],
    }


def _require_job(connection, job_id: str) -> None:
    exists = connection.execute(
        select(m.jobs.c.id).where(m.jobs.c.id == job_id)
    ).first()
    if exists is None:
        raise JobDecisionBriefVersionError("JOB_DECISION_BRIEF_JOB_NOT_FOUND", status_code=404)


def record_job_decision_brief_version(
    store, brief: Mapping[str, Any], *, recorded_at: str | None = None,
) -> dict[str, Any]:
    """Append one immutable version, or return the existing identical version."""
    data = deepcopy(dict(brief))
    scope = _validated_scope(data)
    # Force canonical JSON validation before entering a write transaction.
    _canonical_bytes(data)
    row_id = _digest([
        "job-decision-brief-version", scope["job_id"], scope["profile_id"],
        scope["source_version"], scope["profile_version"], scope["content_sha256"],
    ])
    timestamp = recorded_at or _utc_now()
    if not isinstance(timestamp, str) or not timestamp.strip() or len(timestamp) > 64:
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_INVALID")
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Serialize version sequence allocation for one job across writers.
        connection.execute(
            select(m.jobs.c.id).where(m.jobs.c.id == scope["job_id"]).with_for_update()
        ).one_or_none()
        _require_job(connection, scope["job_id"])
        existing = connection.execute(
            select(versions).where(versions.c.id == row_id)
        ).mappings().one_or_none()
        if existing is not None:
            if existing["brief"] != data:
                raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_CONFLICT")
            return _summary(existing)
        current_max = connection.execute(
            select(func.max(versions.c.sequence)).where(
                versions.c.profile_id == scope["profile_id"],
                versions.c.job_id == scope["job_id"],
            )
        ).scalar_one_or_none()
        sequence = (current_max or 0) + 1
        row = {
            "id": row_id,
            "profile_id": scope["profile_id"],
            "job_id": scope["job_id"],
            "source_version": scope["source_version"],
            "source_sha256": scope["source_sha256"],
            "profile_version": scope["profile_version"],
            "content_sha256": scope["content_sha256"],
            "schema_version": scope["schema_version"],
            "sequence": sequence,
            "brief": data,
            "recorded_at": timestamp,
        }
        connection.execute(versions.insert().values(**row))
        return _summary(row)


def list_job_decision_brief_versions(
    store, profile_id: str, job_id: str,
) -> list[dict[str, Any]]:
    with store.engine.connect() as connection:
        _require_job(connection, job_id)
        rows = connection.execute(
            select(versions)
            .where(versions.c.profile_id == profile_id, versions.c.job_id == job_id)
            .order_by(versions.c.sequence.asc())
        ).mappings().all()
    return [_summary(row) for row in rows]


def read_job_decision_brief_version(
    store, profile_id: str, job_id: str, sequence: int,
) -> dict[str, Any]:
    if type(sequence) is not int or sequence < 1:
        raise JobDecisionBriefVersionError("JOB_DECISION_BRIEF_VERSION_NOT_FOUND", status_code=404)
    with store.engine.connect() as connection:
        _require_job(connection, job_id)
        row = connection.execute(
            select(versions).where(
                versions.c.profile_id == profile_id,
                versions.c.job_id == job_id,
                versions.c.sequence == sequence,
            )
        ).mappings().one_or_none()
    if row is None:
        raise JobDecisionBriefVersionError("JOB_DECISION_BRIEF_VERSION_NOT_FOUND", status_code=404)
    brief = deepcopy(row["brief"])
    scope = _validated_scope(brief)
    if (scope["job_id"] != row["job_id"] or scope["profile_id"] != row["profile_id"]
            or scope["content_sha256"] != row["content_sha256"]
            or scope["source_version"] != row["source_version"]
            or scope["source_sha256"] != row["source_sha256"]
            or scope["profile_version"] != row["profile_version"]):
        raise JobDecisionBriefVersionError("DECISION_BRIEF_VERSION_CORRUPT")
    return {**_summary(row), "brief": brief}
