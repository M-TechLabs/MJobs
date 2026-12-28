"""Project persisted job, source and profile rows into a decision brief.

The projection reads only documented persisted lineage: the canonical job, its
latest immutable description revision, the revision's posting candidate (when
present) or a deterministically chosen posting with an immutable snapshot, the
current profile facts, and the current profile-scoped match row. It is
deterministic unless the caller injects a configured job-parsing router, whose
failures fall back to the deterministic summary. External description text is
never executed or treated as instructions; it is segmented into exact source
quotes whose pointers must resolve back to the immutable source snapshot.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

from packages.persistence import models as m
from services.ai.tasks import AITaskRouter
from services.matching.job_decision_brief import build_job_decision_brief
from services.matching.job_decision_support import (
    STRUCTURED_REQUIREMENT_FIELDS,
    STRUCTURED_SKILL_EVIDENCE,
)
from services.matching.job_description_summary import (
    DESCRIPTION_REF,
    classify_segment,
    segment_description,
)


_MAX_SECTION_ROWS = 12
_MAX_SOURCE_POSTINGS = 20


class JobDecisionBriefSourceError(ValueError):
    """A persisted source or scope needed by the decision brief is unavailable."""

    def __init__(self, code: str, *, status_code: int = 409):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def _latest_description_revision(connection, job_id: str) -> dict[str, Any]:
    revision = connection.execute(
        select(m.job_description_revisions)
        .where(m.job_description_revisions.c.job_id == job_id)
        .order_by(m.job_description_revisions.c.sequence.desc())
        .limit(1)
    ).mappings().one_or_none()
    if revision is None:
        raise JobDecisionBriefSourceError("JOB_DECISION_BRIEF_SOURCE_REVISION_MISSING")
    return _dict(revision)


def _posting_lineage(connection, job_id: str, revision: Mapping[str, Any]):
    candidate_id = revision.get("candidate_id")
    if candidate_id is not None:
        candidate = connection.execute(
            select(m.posting_value_candidates)
            .where(m.posting_value_candidates.c.id == candidate_id)
        ).mappings().one_or_none()
        if candidate is None:
            raise JobDecisionBriefSourceError("SOURCE_CANDIDATE_LINEAGE_INCOMPLETE")
        posting = connection.execute(
            select(m.postings)
            .where(
                m.postings.c.id == candidate["posting_id"],
                m.postings.c.job_id == job_id,
            )
        ).mappings().one_or_none()
        snapshot = connection.execute(
            select(m.posting_snapshots)
            .where(
                m.posting_snapshots.c.id == candidate["posting_snapshot_id"],
                m.posting_snapshots.c.posting_id == candidate["posting_id"],
            )
        ).mappings().one_or_none()
        if posting is None or snapshot is None:
            raise JobDecisionBriefSourceError("JOB_DECISION_BRIEF_SOURCE_LINEAGE_INCOMPLETE")
        return _dict(posting), _dict(snapshot), _dict(candidate)

    postings = connection.execute(
        select(m.postings)
        .where(m.postings.c.job_id == job_id)
        .order_by(m.postings.c.fetched_at.desc(), m.postings.c.id.desc())
        .limit(_MAX_SOURCE_POSTINGS)
    ).mappings().all()
    for posting in postings:
        snapshot = connection.execute(
            select(m.posting_snapshots)
            .where(m.posting_snapshots.c.posting_id == posting["id"])
            .order_by(
                m.posting_snapshots.c.retrieved_at.desc(),
                m.posting_snapshots.c.id.desc(),
            )
            .limit(1)
        ).mappings().one_or_none()
        if snapshot is not None:
            return _dict(posting), _dict(snapshot), None
    raise JobDecisionBriefSourceError("JOB_DECISION_BRIEF_SOURCE_LINEAGE_INCOMPLETE")


def _current_match(connection, profile_id: str, profile_version: str,
                   job_id: str) -> dict[str, Any]:
    match = connection.execute(
        select(m.matches)
        .where(
            m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile_id,
            m.matches.c.profile_version == profile_version,
        )
    ).mappings().one_or_none()
    if match is None:
        older = connection.execute(
            select(m.matches.c.id)
            .where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == profile_id,
            )
            .limit(1)
        ).first()
        if older is not None:
            raise JobDecisionBriefSourceError("JOB_DECISION_BRIEF_STALE_CONTEXT")
        raise JobDecisionBriefSourceError(
            "JOB_DECISION_BRIEF_MATCH_NOT_FOUND", status_code=404,
        )
    return _dict(match)


def _profile_snapshot(profile: Mapping[str, Any]) -> dict[str, Any]:
    facts = []
    raw_facts = profile.get("facts")
    for fact in raw_facts if isinstance(raw_facts, list) else []:
        if not isinstance(fact, Mapping):
            continue
        facts.append({
            key: fact.get(key)
            for key in (
                "profile_id", "version", "fact_id", "kind", "text", "source",
                "verified", "user_approved", "confidence",
            )
        })
    return {
        "id": profile.get("id"),
        "version": profile.get("version"),
        "facts": facts,
    }


def _description_sections(job: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    sections: dict[str, list[dict[str, Any]]] = {
        "responsibility": [], "requirement": [], "risk": [],
    }
    for quote in segment_description(job.get("description")):
        section = classify_segment(quote)
        if section is not None:
            sections[section].append({"text": quote, "evidence_ref": DESCRIPTION_REF})
    return sections


def _structured_requirements(job: Mapping[str, Any]) -> list[dict[str, Any]]:
    attributes = job.get("attributes")
    if (not isinstance(attributes, Mapping)
            or attributes.get("skill_evidence") not in STRUCTURED_SKILL_EVIDENCE):
        return []
    rows: list[dict[str, Any]] = []
    for field, strength in STRUCTURED_REQUIREMENT_FIELDS:
        values = attributes.get(field)
        if not isinstance(values, list):
            continue
        for index, value in enumerate(values):
            if not isinstance(value, str) or not value.strip():
                continue
            rows.append({
                "text": value.strip(),
                "evidence_ref": f"/canonical_job/attributes/{field}/{index}",
                "strength": strength,
            })
    return rows


def _quote_inputs(job: Mapping[str, Any]):
    """Cap each section and name the ones that lost rows to the cap."""
    described = _description_sections(job)
    sections = {
        "responsibilities": described["responsibility"],
        "requirements": _structured_requirements(job) + described["requirement"],
        "risks": described["risk"],
    }
    truncated = [name for name, rows in sections.items() if len(rows) > _MAX_SECTION_ROWS]
    capped = {name: rows[:_MAX_SECTION_ROWS] or None for name, rows in sections.items()}
    return capped, truncated


def build_persisted_job_decision_brief(
    connection, profile: Mapping[str, Any], job_id: str,
    *, router: AITaskRouter | None = None,
) -> dict[str, Any]:
    """Load one read-consistent persisted source/profile/match brief."""
    profile_id = profile.get("id")
    profile_version = profile.get("version")
    if not isinstance(profile_id, str) or not isinstance(profile_version, str):
        raise JobDecisionBriefSourceError("JOB_DECISION_BRIEF_PROFILE_INVALID")
    job_row = connection.execute(
        select(m.jobs).where(m.jobs.c.id == job_id)
    ).mappings().one_or_none()
    if job_row is None:
        raise JobDecisionBriefSourceError(
            "JOB_DECISION_BRIEF_JOB_NOT_FOUND", status_code=404,
        )
    job = _dict(job_row)
    match = _current_match(connection, profile_id, profile_version, job_id)
    revision = _latest_description_revision(connection, job_id)
    posting, posting_snapshot, candidate = _posting_lineage(
        connection, job_id, revision,
    )
    source_snapshot = {
        "canonical_job": job,
        "description_revision": revision,
        "posting": posting,
        "posting_snapshot": posting_snapshot,
        "posting_candidate": candidate,
    }
    sections, truncated = _quote_inputs(job)
    return build_job_decision_brief(
        source_snapshot=source_snapshot,
        profile_snapshot=_profile_snapshot(profile),
        profile_id=profile_id,
        profile_version=profile_version,
        match_snapshot=match,
        truncated_sections=truncated,
        router=router,
        **sections,
    )
