"""Deterministic automatic priority for discovered company sources (MJ-REQ-074).

``evaluate_source_priority`` is a pure function of seven persisted signals:
relevant jobs, average match score, new-job frequency, application success,
interview outcomes, user preference and recency. ``recompute_source_priorities``
gathers those signals with bounded set queries for one career profile and
persists the class, recording the reason and evidence in the audit log.

Safety rules (fail-safe defaults):
* ``USER_PINNED`` is sticky and never evaluated or overwritten.
* Only automatically discovered, user-unwatched sources are re-ranked.
* Missing, unparseable or foreign evidence contributes nothing; with no
  evidence at all the class is ``NORMAL`` (never invented demotion/promotion).
* ``DORMANT`` requires positive evidence of staleness (jobs were once seen but
  none within ``DORMANT_AFTER_DAYS``) and no application/interview activity.
* A ``PREFERRED`` company is at least ``HIGH``; a ``BLACKLISTED`` company is
  ``DORMANT``. Neither changes ``enabled`` or any other source control.

Documented scoring (0-100): relevant jobs 0-25 (5 each, cap 5); average match
0-20 (linear 50->0 .. 90->20); new jobs in the last 30 days 0-15 (3 each, cap
5); application success 0-10 (5 per recruiter contact/offer/interview, cap 2);
interview outcomes 0-15 (7 per interview, offer 15, cap 15); recency 0-15
(<=14d 15, <=30d 10, <=60d 5). Rejections with no interview subtract 5 each
(cap 10). Class: >=60 HIGH, >=30 NORMAL, >=10 LOW, otherwise LOW if there is
any evidence (DORMANT only under the staleness rule above).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.matching.engine import CATEGORY_THRESHOLDS

AUTO_CLASSES = ("HIGH", "NORMAL", "LOW", "DORMANT")
HIGH_MINIMUM = 60
NORMAL_MINIMUM = 30
LOW_MINIMUM = 10
NEW_JOB_WINDOW_DAYS = 30
DORMANT_AFTER_DAYS = 90
RELEVANT_MATCH_MINIMUM = next(
    threshold for threshold, category, _label in CATEGORY_THRESHOLDS if category == "POSSIBLE")
_INTERVIEW = {"INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW"}
_POSITIVE = {"RECRUITER_CONTACT"} | _INTERVIEW | {"OFFER"}
_SUBMITTED_STATES = {"CONFIRMED", "EXTERNALLY_APPLIED"}


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def _parse(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def evaluate_source_priority(signals: dict, *, at: datetime) -> dict:
    """Return ``{priority, score, reason, evidence}`` for one source's signals.

    ``signals`` keys (all optional; invalid values are ignored): ``jobs_total``,
    ``relevant_jobs``, ``average_match`` (0-100 or None), ``new_jobs_30d``,
    ``applications_submitted``, ``positive_outcomes``, ``interviews``,
    ``offers``, ``rejections``, ``preference`` (PREFERRED/BLACKLISTED/NEUTRAL),
    ``last_seen`` (ISO timestamp or None).
    """
    jobs_total = _count(signals.get("jobs_total"))
    relevant = min(_count(signals.get("relevant_jobs")), jobs_total) if jobs_total else 0
    average = signals.get("average_match")
    average = float(average) if type(average) in (int, float) and math.isfinite(average) \
        and 0 <= average <= 100 else None
    new_jobs = _count(signals.get("new_jobs_30d"))
    submitted = _count(signals.get("applications_submitted"))
    positive = _count(signals.get("positive_outcomes"))
    interviews = _count(signals.get("interviews"))
    offers = _count(signals.get("offers"))
    rejections = _count(signals.get("rejections"))
    preference = signals.get("preference") if signals.get("preference") in {"PREFERRED", "BLACKLISTED"} else "NEUTRAL"
    last_seen = _parse(signals.get("last_seen"))
    age_days = None if last_seen is None else max(0.0, (at - last_seen).total_seconds() / 86400)

    parts = {
        "relevant_jobs": 5 * min(relevant, 5),
        "average_match": 0 if average is None else round(max(0.0, min(20.0, (average - 50) / 2)), 2),
        "new_job_frequency": 3 * min(new_jobs, 5),
        "application_success": 5 * min(positive + offers, 2),
        "interview_outcomes": 15 if offers else min(15, 7 * interviews),
        "recency": 0 if age_days is None else (15 if age_days <= 14 else 10 if age_days <= 30
                                              else 5 if age_days <= 60 else 0),
    }
    penalty = 0 if interviews or offers else min(10, 5 * rejections)
    score = round(max(0.0, sum(parts.values()) - penalty), 2)
    evidence = {"signals": {
        "jobs_total": jobs_total, "relevant_jobs": relevant, "average_match": average,
        "new_jobs_30d": new_jobs, "applications_submitted": submitted,
        "positive_outcomes": positive, "interviews": interviews, "offers": offers,
        "rejections": rejections, "preference": preference,
        "days_since_last_seen": None if age_days is None else round(age_days, 1)},
        "points": parts, "penalty": penalty, "score": score}
    has_evidence = bool(jobs_total or submitted or positive or interviews or offers or rejections)
    activity = bool(submitted or positive or interviews or offers)

    if preference == "BLACKLISTED":
        return {"priority": "DORMANT", "score": score, "reason": "USER_BLACKLISTED", "evidence": evidence}
    if (jobs_total and age_days is not None and age_days > DORMANT_AFTER_DAYS
            and not relevant and not activity):
        priority, reason = "DORMANT", "NO_RECENT_JOBS"
    elif not has_evidence:
        priority, reason = "NORMAL", "INSUFFICIENT_EVIDENCE"
    elif score >= HIGH_MINIMUM:
        priority, reason = "HIGH", "SCORE_HIGH"
    elif score >= NORMAL_MINIMUM:
        priority, reason = "NORMAL", "SCORE_NORMAL"
    else:
        priority, reason = "LOW", "SCORE_LOW"
    if preference == "PREFERRED" and priority != "HIGH":
        priority, reason = "HIGH", "USER_PREFERRED"
    return {"priority": priority, "score": score, "reason": reason, "evidence": evidence}


def gather_source_signals(connection, tracking, profile_id, profile_version, sources, *, at):
    """Bounded signal queries for ``sources`` scoped to one profile."""
    ids = [row["id"] for row in sources]
    company_ids = {row["company_id"] for row in sources}
    signals = {row["id"]: {} for row in sources}
    if not ids:
        return signals
    posting_sources = m.postings.outerjoin(
        m.posting_value_candidates, m.posting_value_candidates.c.posting_id == m.postings.c.id)
    linked = m.company_sources.join(posting_sources, (
        (m.postings.c.source == ("company-feed:" + m.company_sources.c.id))
        | (m.posting_value_candidates.c.company_source_id == m.company_sources.c.id))).join(
        m.jobs, (m.jobs.c.id == m.postings.c.job_id) & (m.jobs.c.company_id == m.company_sources.c.company_id)
    ).outerjoin(m.matches, (m.matches.c.job_id == m.jobs.c.id) & (m.matches.c.profile_id == profile_id)
                & (m.matches.c.profile_version == profile_version))
    per_job = {}
    for source_id, job_id, seen, score in connection.execute(select(
            m.company_sources.c.id, m.jobs.c.id, func.max(m.postings.c.fetched_at), func.max(m.matches.c.score)
    ).select_from(linked).where(m.company_sources.c.id.in_(ids)).group_by(
            m.company_sources.c.id, m.jobs.c.id)):
        per_job.setdefault(source_id, []).append((seen, score))
    cutoff = (at - timedelta(days=NEW_JOB_WINDOW_DAYS)).isoformat()
    new_jobs = {}
    for source_id, payload, stamp in connection.execute(select(
            m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp).where(
            m.audit.c.entity_id.in_(ids), m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
            m.audit.c.timestamp >= cutoff)):
        if isinstance(payload, dict) and payload.get("company_source_id") == source_id:
            new_jobs[source_id] = new_jobs.get(source_id, 0) + _count(payload.get("new_postings"))
    by_company = {company: {"submitted": 0, "positive": 0, "interviews": 0, "offers": 0, "rejections": 0}
                  for company in company_ids}
    applications = connection.execute(select(m.applications.c.id, m.applications.c.state, m.jobs.c.company_id)
        .select_from(m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id))
        .where(m.applications.c.profile_id == profile_id, m.jobs.c.company_id.in_(company_ids))).all()
    statuses = tracking([row[0] for row in applications]) if applications else {}
    for application_id, state, company_id in applications:
        status = (statuses.get(application_id) or {}).get("status")
        bucket = by_company[company_id]
        if state in _SUBMITTED_STATES or status in {"APPLIED"} | _POSITIVE:
            bucket["submitted"] += 1
        if status in _POSITIVE:
            bucket["positive"] += 1
        if status in _INTERVIEW:
            bucket["interviews"] += 1
        if status == "OFFER":
            bucket["offers"] += 1
        if status == "REJECTED" or state == "REJECTED":
            bucket["rejections"] += 1
    from services.matching.company_preferences import _latest_by_company
    preferences = _latest_by_company(connection.execute(select(
        m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp).where(
        m.audit.c.entity_id == profile_id, m.audit.c.action == "COMPANY_PREFERENCE")).mappings().all())
    for row in sources:
        jobs = per_job.get(row["id"], [])
        scores = [float(score) for _seen, score in jobs if score is not None]
        seen = [stamp for stamp in (_parse(s) for s, _ in jobs) if stamp is not None]
        outcome = by_company[row["company_id"]]
        signals[row["id"]] = {
            "jobs_total": len(jobs),
            "relevant_jobs": sum(1 for value in scores if value >= RELEVANT_MATCH_MINIMUM),
            "average_match": sum(scores) / len(scores) if scores else None,
            "new_jobs_30d": new_jobs.get(row["id"], 0),
            "applications_submitted": outcome["submitted"], "positive_outcomes": outcome["positive"],
            "interviews": outcome["interviews"], "offers": outcome["offers"],
            "rejections": outcome["rejections"],
            "preference": (preferences.get(row["company_id"]) or {}).get("status"),
            "last_seen": max(seen).isoformat() if seen else row.get("last_success"),
        }
    return signals


def recompute_source_priorities(store: Store, profile_id: str, *, source_ids=None, at=None) -> list[dict]:
    """Re-evaluate eligible sources for one profile and persist its classes.

    Returns one record per evaluated source. ``USER_PINNED`` and user-watched
    sources are skipped; pre-existing source controls are otherwise untouched.
    """
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("SOURCE_PRIORITY_TIME_INVALID")
    at = at.astimezone(timezone.utc)
    from services.tracking.applications import list_application_tracking
    profile = store.profile(profile_id)
    results = []
    with store.engine.begin() as connection:
        query = select(m.company_sources).where(
            m.company_sources.c.priority != "USER_PINNED",
            m.company_sources.c.origin == "AUTO_DISCOVERED",
            m.company_sources.c.discovered_automatically.is_(True),
        ).order_by(m.company_sources.c.id)
        if source_ids is not None:
            query = query.where(m.company_sources.c.id.in_(list(source_ids)))
        rows = [dict(row) for row in connection.execute(query).mappings()]
        previous_priorities = {row["company_source_id"]: row["priority"] for row in connection.execute(
            select(m.company_source_profile_priorities.c.company_source_id,
                   m.company_source_profile_priorities.c.priority).where(
                m.company_source_profile_priorities.c.profile_id == profile_id,
                m.company_source_profile_priorities.c.company_source_id.in_([row["id"] for row in rows]),
            )).mappings()} if rows else {}
        signals = gather_source_signals(
            connection, lambda ids: list_application_tracking(store, profile_id, ids),
            profile_id, profile["version"], rows, at=at)
        for row in rows:
            verdict = evaluate_source_priority(signals[row["id"]], at=at)
            previous = previous_priorities.get(row["id"], "NORMAL")
            changed = verdict["priority"] != previous
            # The global control can change while signals are being gathered.
            # Recheck it before writing profile-derived state so a new pin or
            # watch always wins.
            live = connection.execute(select(m.company_sources.c.priority, m.company_sources.c.origin).where(
                m.company_sources.c.id == row["id"])).one_or_none()
            if live is None or live.priority == "USER_PINNED" or live.origin != "AUTO_DISCOVERED":
                continue
            upsert(connection, m.company_source_profile_priorities, {
                "id": identity("company-source-profile-priority", profile_id, row["id"]),
                "profile_id": profile_id,
                "company_source_id": row["id"],
                "priority": verdict["priority"],
                "score": verdict["score"],
                "reason": verdict["reason"],
                "evidence": verdict["evidence"],
                "evaluated_at": at.isoformat(),
            }, replace=True)
            if changed:
                store._audit(connection, row["id"], "COMPANY_SOURCE_PRIORITY_EVALUATED", {
                    "company_source_id": row["id"], "profile_id": profile_id, "previous": previous,
                    "value": verdict["priority"], "reason": verdict["reason"],
                    "score": verdict["score"], "evidence": verdict["evidence"],
                    "evaluated_at": at.isoformat()})
            results.append({"source_id": row["id"], "previous": previous,
                            "priority": verdict["priority"],
                            "changed": changed, "reason": verdict["reason"], "score": verdict["score"]})
    return results


def recompute_company_source_priorities(store: Store, profile_id: str, company_id: str, *, at=None) -> list[dict]:
    """Recompute the automatic source rows for one profile and company."""
    with store.engine.connect() as connection:
        source_ids = list(connection.execute(select(m.company_sources.c.id).where(
            m.company_sources.c.company_id == company_id,
            m.company_sources.c.origin == "AUTO_DISCOVERED",
            m.company_sources.c.discovered_automatically.is_(True),
        ).order_by(m.company_sources.c.id)).scalars())
    if not source_ids:
        return []
    return recompute_source_priorities(store, profile_id, source_ids=source_ids, at=at)


def recompute_application_company_source_priorities(
        store: Store, profile_id: str, application_id: str, *, at=None) -> list[dict]:
    """Refresh source priorities for the profile/company of one application."""
    with store.engine.connect() as connection:
        company_id = connection.execute(select(m.jobs.c.company_id).select_from(
            m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
        ).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )).scalar_one_or_none()
    if company_id is None:
        return []
    return recompute_company_source_priorities(store, profile_id, company_id, at=at)
