"""Grounded, profile/job-scoped resume impact review and decision history."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any
from uuid import uuid4

from sqlalchemy import MetaData, Table, select, text
from sqlalchemy.exc import NoSuchTableError

from packages.persistence import models as m
from services.documents.tailor import eligible_rows, target_fingerprint
from services.normalization.jobs import canonical_job_view


ANALYZER_VERSION = 1
_BULLET_KINDS = frozenset({"responsibility", "experience", "project", "accomplishment"})
_NUMBER = r"(?:\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
_METRIC_PATTERNS = (
    re.compile(rf"(?<![\w])(?:[$€£]\s*{_NUMBER}(?:\s*(?:k|m|b|million|billion|thousand))?)(?![\w])", re.I),
    re.compile(rf"(?<![\w])(?:{_NUMBER}\s*(?:%|percent|users?|customers?|clients?|tickets?|incidents?|requests?|records?|systems?|servers?|sites?|locations?|teams?|employees?|projects?|hours?|days?|weeks?|months?|years?|calls?|cases?|applications?|deployments?|releases?|transactions?|dollars?))(?![\w])", re.I),
    re.compile(rf"\b(?:by|from|to|saved|reduced|increased|improved|cut|grew|lowered|raised)\s+({_NUMBER})(?![\w])", re.I),
)
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_GENERAL_ACTION = re.compile(r"\b(?:helped|assisted|supported|responsible for|worked on|involved in|participated in)\b", re.I)
_OUTCOME = re.compile(r"\b(?:increased|improved|reduced|saved|cut|grew|raised|lowered|delivered|launched|built|completed|resolved|automated|recovered|eliminated|accelerated|expanded|achieved|decreased|prevented|converted|generated|processed)\b", re.I)
_WORD = re.compile(r"\b[\w'-]+\b", re.UNICODE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_TABLE_NAME = "resume_impact_analysis_revisions"
_DECISIONS = frozenset({"ACKNOWLEDGED", "DISMISSED"})


class ResumeImpactAnalysisError(ValueError):
    """Sanitized service error for resume impact analysis operations."""

    def __init__(self, code: str, message: str, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _fail(code: str, message: str, status_code: int = 422):
    raise ResumeImpactAnalysisError(code, message, status_code)


def _identity(value: Any, field: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > 128:
        _fail("RESUME_IMPACT_INVALID", f"A valid {field} is required")
    return value


def _stable_id(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _has_exact_metric(metric: str, evidence_text: str) -> bool:
    normalized = re.sub(r"\s+", " ", evidence_text).casefold()
    expression = re.escape(re.sub(r"\s+", " ", metric).casefold()).replace(r"\ ", r"\s+")
    right_boundary = r"(?![\d.,])" if metric[-1].isdigit() else r"(?![\w])"
    return re.search(rf"(?<![\d.,]){expression}{right_boundary}", normalized) is not None


def _metrics(text_value: str, evidence_text: str, evidence_fact_id: str) -> list[dict[str, Any]]:
    found: list[tuple[int, int, str]] = []
    for pattern in _METRIC_PATTERNS:
        for match in pattern.finditer(text_value):
            value = match.group(1) if match.lastindex else match.group(0)
            value = re.sub(r"\s+", " ", value.strip())
            bare_number = re.sub(r"\D", "", value)
            if _YEAR.fullmatch(bare_number) and not re.search(r"[%$€£]|percent|users?|customers?|clients?|tickets?|incidents?|requests?|records?|systems?|servers?|sites?|locations?|teams?|employees?|projects?|hours?|days?|weeks?|months?|years?|calls?|cases?|applications?|deployments?|releases?|transactions?|dollars?", value, re.I):
                continue
            start, end = match.span(1) if match.lastindex else match.span()
            found.append((start, end, value))
    found.sort(key=lambda item: (item[0], -item[1]))
    unique: list[tuple[int, int, str]] = []
    for item in found:
        if any(item[0] >= prior[0] and item[1] <= prior[1] for prior in unique):
            continue
        if not unique or item[0] >= unique[-1][1]:
            unique.append(item)
    return [{
        "value": value,
        "evidence_status": "SOURCE_MATCH" if _has_exact_metric(value, evidence_text) else "NEEDS_EVIDENCE",
        "evidence_fact_id": evidence_fact_id if _has_exact_metric(value, evidence_text) else None,
        "prompt": None if _has_exact_metric(value, evidence_text)
        else "Confirm this number against its source or attach supporting evidence. No number was inferred.",
    } for _, _, value in unique]


def _row_finding(profile_id: str, job_id: str, fact: dict[str, Any]) -> dict[str, Any]:
    fact_id = str(fact.get("fact_id", fact.get("id", "")))
    fact_text = fact["text"].strip()
    source_text = fact["source"].strip()
    source_hash = hashlib.sha256(fact_text.encode("utf-8")).hexdigest()
    metrics = _metrics(fact_text, source_text, fact_id)
    general = bool(_GENERAL_ACTION.search(fact_text))
    outcome = bool(_OUTCOME.search(fact_text))
    word_count = len(_WORD.findall(fact_text))
    sentence_count = len([part for part in _SENTENCE.split(fact_text) if part.strip()])
    assessments = {
        "specificity": "REVIEW_GENERAL_WORDING" if general else "NO_GENERAL_WORDING_MATCHED",
        "impact": "EVIDENCE_LINKED" if any(item["evidence_status"] == "SOURCE_MATCH" for item in metrics)
        else "NEEDS_EVIDENCE" if any(item["evidence_status"] == "NEEDS_EVIDENCE" for item in metrics)
        else "OUTCOME_STATED" if outcome else "NO_OUTCOME_MEASURE_FOUND",
        "readability": "REVIEW_LONG_BULLET" if word_count > 36 or sentence_count > 2 else "NO_LENGTH_FLAG",
    }
    prompts = []
    if general:
        prompts.append("Review whether this wording names the work you personally performed.")
    if not outcome and not metrics:
        prompts.append("No result or measurable impact is stated. Add only an outcome you can support with evidence.")
    if any(item["evidence_status"] == "NEEDS_EVIDENCE" for item in metrics):
        prompts.append("One or more numbers need source confirmation before use.")
    if word_count > 36 or sentence_count > 2:
        prompts.append("Review whether this bullet can be shortened while preserving the verified fact.")
    return {
        "finding_id": _stable_id("resume-impact-v1", profile_id, job_id, fact_id, source_hash,
                                 hashlib.sha256(source_text.encode("utf-8")).hexdigest()),
        "source_fact_id": fact_id,
        "source_fact_kind": fact["kind"],
        "source_fact_text": fact_text,
        "source_text_sha256": source_hash,
        "evidence_source": source_text,
        "evidence_source_fact_id": fact_id,
        "verified": fact["verified"] is True,
        "user_approved": fact["user_approved"] is True,
        "confidence": fact["confidence"],
        "metrics": metrics,
        "assessments": assessments,
        "word_count": word_count,
        "prompts": prompts,
        "decision_options": ["ACKNOWLEDGED", "DISMISSED"],
    }


def analyze_resume_impact(profile: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Analyze only approved, verified bullet facts; never draft replacement claims."""
    if type(profile) is not dict or type(job) is not dict:
        _fail("RESUME_IMPACT_INVALID", "Profile and job snapshots are required")
    profile_id = _identity(profile.get("id"), "profile")
    profile_version = _identity(profile.get("version"), "profile version")
    job_id = _identity(job.get("id"), "job")
    try:
        job_fingerprint = target_fingerprint(job)
    except (KeyError, TypeError, ValueError):
        _fail("RESUME_IMPACT_INVALID", "The saved job snapshot is unavailable")
    raw_facts = profile.get("facts")
    if type(raw_facts) is not list:
        _fail("RESUME_IMPACT_INVALID", "The saved profile facts are unavailable")
    try:
        eligible = eligible_rows(profile)
    except (KeyError, TypeError, AttributeError):
        _fail("RESUME_IMPACT_INVALID", "The approved profile facts are unavailable")
    bullets = [fact for fact in eligible if fact.get("kind") in _BULLET_KINDS
               and isinstance(fact.get("text"), str) and fact.get("text", "").strip()
               and isinstance(fact.get("source"), str) and fact.get("source", "").strip()]
    findings = [_row_finding(profile_id, job_id, fact) for fact in bullets]
    return {
        "profile_id": profile_id,
        "profile_version": profile_version,
        "job_id": job_id,
        "job_fingerprint": job_fingerprint,
        "analyzer_version": ANALYZER_VERSION,
        "read_only": True,
        "findings": findings,
        "skipped_unapproved_fact_count": sum(
            1 for fact in raw_facts if isinstance(fact, dict)
            and fact.get("kind") in _BULLET_KINDS
            and (fact.get("verified") is not True or fact.get("user_approved") is not True
                 or type(fact.get("confidence")) not in (int, float) or fact.get("confidence", 0) < 80
                 or not isinstance(fact.get("source"), str) or not fact.get("source", "").strip())
        ),
    }


def _scope_snapshot(connection, store, profile_id: str, job_id: str):
    try:
        profile = store.profile(profile_id, connection=connection)
        row = connection.execute(
            select(m.jobs, m.companies.c.name.label("company"))
            .join(m.companies, m.jobs.c.company_id == m.companies.c.id)
            .where(m.jobs.c.id == job_id)
        ).mappings().one_or_none()
    except Exception as error:  # noqa: BLE001 - hide storage and profile diagnostics at the API boundary.
        raise ResumeImpactAnalysisError("RESUME_IMPACT_SCOPE_UNAVAILABLE", "The requested profile or job is unavailable", 404) from error
    if row is None:
        _fail("RESUME_IMPACT_SCOPE_UNAVAILABLE", "The requested profile or job is unavailable", 404)
    return profile, canonical_job_view(dict(row))


def _table(connection):
    try:
        return Table(_TABLE_NAME, MetaData(), autoload_with=connection)
    except NoSuchTableError as error:
        raise ResumeImpactAnalysisError("RESUME_IMPACT_STORAGE_UNAVAILABLE", "Impact review history is unavailable", 503) from error


def _require_snapshot(profile: dict, job: dict, profile_version: str, job_fingerprint: str):
    if profile.get("version") != profile_version:
        _fail("RESUME_IMPACT_PROFILE_STALE", "The career profile changed; refresh before reviewing", 409)
    if target_fingerprint(job) != job_fingerprint:
        _fail("RESUME_IMPACT_JOB_STALE", "The saved job changed; refresh before reviewing", 409)


def _present(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    for key in ("findings", "decisions"):
        if isinstance(result.get(key), str):
            result[key] = json.loads(result[key])
    return result


def _history(connection, table, profile_id: str, job_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(
        select(table).where(table.c.profile_id == profile_id, table.c.job_id == job_id)
        .order_by(table.c.revision.desc()).limit(100)
    ).mappings().all()
    return [_present(dict(row)) for row in rows]


def list_resume_impact_history(store, profile_id: str, job_id: str) -> dict[str, Any]:
    _identity(profile_id, "profile")
    _identity(job_id, "job")
    try:
        with store.engine.connect() as connection:
            profile, job = _scope_snapshot(connection, store, profile_id, job_id)
            table = _table(connection)
            history = _history(connection, table, profile_id, job_id)
        current = history[0] if history else None
        current_scope = (current is not None and current["profile_version"] == profile.get("version")
                         and current["job_fingerprint"] == target_fingerprint(job))
        return {"profile_id": profile_id, "job_id": job_id, "current": current,
                "history": history, "current_scope": current_scope}
    except ResumeImpactAnalysisError:
        raise
    except Exception as error:  # noqa: BLE001 - sanitized storage boundary.
        raise ResumeImpactAnalysisError("RESUME_IMPACT_STORAGE_UNAVAILABLE", "Impact review history is unavailable", 503) from error


def _lock_scope(connection, profile_id: str, job_id: str):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    elif connection.dialect.name == "postgresql":
        lock_key = int.from_bytes(hashlib.sha256(f"resume-impact\0{profile_id}\0{job_id}".encode()).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    else:
        _fail("RESUME_IMPACT_STORAGE_UNAVAILABLE", "The configured persistence backend is unsupported", 503)


def _latest(connection, table, profile_id: str, job_id: str):
    return connection.execute(select(table).where(
        table.c.profile_id == profile_id, table.c.job_id == job_id,
    ).order_by(table.c.revision.desc()).limit(1).with_for_update()).mappings().one_or_none()


def _append_revision(connection, table, *, profile_id: str, job_id: str, analysis_id: str,
                     profile_version: str, job_fingerprint: str, findings: list[dict],
                     decisions: dict[str, dict], request_id: str, expected_revision: int,
                     payload_fingerprint: str):
    existing = connection.execute(select(table).where(
        table.c.profile_id == profile_id, table.c.job_id == job_id,
        table.c.request_id == request_id,
    )).mappings().one_or_none()
    if existing is not None:
        if existing["payload_fingerprint"] != payload_fingerprint:
            _fail("RESUME_IMPACT_REQUEST_CONFLICT", "This request ID was already used for different content", 409)
        return _present(dict(existing)), True
    latest = _latest(connection, table, profile_id, job_id)
    actual_revision = int(latest["revision"]) if latest is not None else 0
    if type(expected_revision) is not int or expected_revision < 0 or actual_revision != expected_revision:
        _fail("RESUME_IMPACT_REVISION_STALE", "Impact review history changed; reload before saving", 409)
    row = {
        "id": uuid4().hex,
        "profile_id": profile_id,
        "job_id": job_id,
        "analysis_id": analysis_id,
        "revision": actual_revision + 1,
        "profile_version": profile_version,
        "job_fingerprint": job_fingerprint,
        "analyzer_version": ANALYZER_VERSION,
        "findings": findings,
        "decisions": decisions,
        "request_id": request_id,
        "payload_fingerprint": payload_fingerprint,
        "created_at": datetime.now(timezone.utc),
    }
    connection.execute(table.insert().values(**row))
    inserted = connection.execute(select(table).where(table.c.id == row["id"])).mappings().one()
    return _present(dict(inserted)), False


def run_resume_impact_analysis(store, *, profile_id: str, job_id: str,
                               expected_profile_version: str,
                               expected_job_fingerprint: str,
                               expected_revision: int, request_id: str) -> dict[str, Any]:
    profile_id = _identity(profile_id, "profile")
    job_id = _identity(job_id, "job")
    request_id = _identity(request_id, "request ID")
    if type(expected_profile_version) is not str or not expected_profile_version or type(expected_job_fingerprint) is not str or not expected_job_fingerprint:
        _fail("RESUME_IMPACT_INVALID", "Current profile and job versions are required")
    try:
        with store.engine.begin() as connection:
            _lock_scope(connection, profile_id, job_id)
            profile, job = _scope_snapshot(connection, store, profile_id, job_id)
            _require_snapshot(profile, job, expected_profile_version, expected_job_fingerprint)
            table = _table(connection)
            result = analyze_resume_impact(profile, job)
            decisions = {item["finding_id"]: {"status": "PENDING", "note": None}
                         for item in result["findings"]}
            # The caller's profile/job identity is checked by the database scope above.
            payload_hash = hashlib.sha256(json.dumps({
                "profile_version": expected_profile_version,
                "job_fingerprint": expected_job_fingerprint,
                "analyzer_version": ANALYZER_VERSION,
                "findings": result["findings"],
                "decisions": decisions,
            }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            row, replayed = _append_revision(
                connection, table, profile_id=profile_id, job_id=job_id,
                analysis_id=uuid4().hex, profile_version=expected_profile_version,
                job_fingerprint=expected_job_fingerprint, findings=result["findings"],
                decisions=decisions, request_id=request_id,
                expected_revision=expected_revision, payload_fingerprint=payload_hash,
            )
        return {"revision": row, "replayed": replayed,
                "analysis": result, "readback_verified": True}
    except ResumeImpactAnalysisError:
        raise
    except Exception as error:  # noqa: BLE001 - sanitized storage boundary.
        raise ResumeImpactAnalysisError("RESUME_IMPACT_STORAGE_UNAVAILABLE", "Impact analysis could not be saved", 503) from error


def record_resume_impact_decision(store, *, profile_id: str, job_id: str,
                                  analysis_id: str, finding_id: str,
                                  decision: str, note: str | None,
                                  expected_profile_version: str,
                                  expected_job_fingerprint: str,
                                  expected_revision: int, request_id: str) -> dict[str, Any]:
    profile_id = _identity(profile_id, "profile")
    job_id = _identity(job_id, "job")
    analysis_id = _identity(analysis_id, "analysis")
    finding_id = _identity(finding_id, "finding")
    request_id = _identity(request_id, "request ID")
    if decision not in _DECISIONS:
        _fail("RESUME_IMPACT_DECISION_INVALID", "Choose acknowledge or dismiss for this finding")
    if note is not None and (type(note) is not str or len(note) > 1000):
        _fail("RESUME_IMPACT_DECISION_INVALID", "Decision note must be at most 1000 characters")
    note = note.strip() if note else None
    if type(expected_profile_version) is not str or not expected_profile_version or type(expected_job_fingerprint) is not str or not expected_job_fingerprint:
        _fail("RESUME_IMPACT_INVALID", "Current profile and job versions are required")
    try:
        with store.engine.begin() as connection:
            _lock_scope(connection, profile_id, job_id)
            profile, job = _scope_snapshot(connection, store, profile_id, job_id)
            _require_snapshot(profile, job, expected_profile_version, expected_job_fingerprint)
            table = _table(connection)
            latest = _latest(connection, table, profile_id, job_id)
            if (latest is None or latest["analysis_id"] != analysis_id
                    or latest["profile_version"] != expected_profile_version
                    or latest["job_fingerprint"] != expected_job_fingerprint):
                _fail("RESUME_IMPACT_ANALYSIS_STALE", "Run the current analysis again before recording a decision", 409)
            findings = _present(dict(latest))["findings"]
            finding = next((item for item in findings if item.get("finding_id") == finding_id), None)
            if finding is None:
                _fail("RESUME_IMPACT_FINDING_NOT_FOUND", "Finding was not found in this analysis", 404)
            old_decisions = _present(dict(latest))["decisions"]
            decisions = dict(old_decisions)
            decisions[finding_id] = {"status": decision, "note": note}
            payload_hash = hashlib.sha256(json.dumps({
                "analysis_id": analysis_id, "finding_id": finding_id,
                "decision": decision, "note": note,
                "expected_revision": expected_revision,
            }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            row, replayed = _append_revision(
                connection, table, profile_id=profile_id, job_id=job_id,
                analysis_id=analysis_id, profile_version=expected_profile_version,
                job_fingerprint=expected_job_fingerprint, findings=findings,
                decisions=decisions, request_id=request_id,
                expected_revision=expected_revision, payload_fingerprint=payload_hash,
            )
        return {"revision": row, "replayed": replayed,
                "original_fact_preserved": True, "readback_verified": True}
    except ResumeImpactAnalysisError:
        raise
    except Exception as error:  # noqa: BLE001 - sanitized storage boundary.
        raise ResumeImpactAnalysisError("RESUME_IMPACT_STORAGE_UNAVAILABLE", "Impact decision could not be saved", 503) from error
