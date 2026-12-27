"""Read-only analytics derived from persisted profile and source observations."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
import math

from sqlalchemy import select

from packages.persistence import models as m
from services.applications.user_confirmation import active_report_ids
from services.tracking.applications import list_application_tracking


_INTERVIEW_STATUSES = {"INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW"}
_OUTCOME_STATUSES = {
    "APPLIED", "RECRUITER_CONTACT", "INTERVIEW", "TECHNICAL_INTERVIEW",
    "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN",
}
_SUBMISSION_OUTCOME_STATES = {"CONFIRMED", "SUBMISSION_UNCONFIRMED"}
_MANUAL_STATES = {"AUTH_REQUIRED", "REVIEW_REQUIRED", "USER_INTERVENTION_REQUIRED"}


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _measured_match_scores(match_rows) -> list[float]:
    """Return one measured score per job, excluding unavailable evidence."""
    scores_by_job = {}
    for row in sorted(match_rows, key=lambda item: item["job_id"]):
        score = row["score"]
        if score is not None:
            scores_by_job.setdefault(row["job_id"], float(score))
    return list(scores_by_job.values())


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except OverflowError:
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _midpoint(left: float, right: float) -> float:
    """Average two finite nonnegative values without overflowing their sum."""
    return left + (right - left) / 2


def _median(samples: list[float]) -> float:
    ordered = sorted(samples)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return _midpoint(ordered[middle - 1], ordered[middle])


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator * 100 / denominator, 1) if denominator else None


def _daily_counts(values: list[datetime], first_day: date, days: int) -> list[dict]:
    counts = defaultdict(int)
    for value in values:
        counts[value.date()] += 1
    return [
        {"date": (first_day + timedelta(days=offset)).isoformat(),
         "count": counts[first_day + timedelta(days=offset)]}
        for offset in range(days)
    ]


def _salary_distribution(jobs: list[dict]) -> list[dict]:
    grouped: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in jobs:
        attributes = row.get("attributes") or {}
        if not isinstance(attributes, dict):
            continue
        low = _number(attributes.get("salary_min"))
        high = _number(attributes.get("salary_max"))
        sample = _midpoint(low, high) if low is not None and high is not None else low if low is not None else high
        if sample is None:
            continue
        currency = attributes.get("salary_currency")
        period = attributes.get("salary_period")
        currency = currency.strip().upper() if isinstance(currency, str) and currency.strip() else "UNKNOWN"
        period = period.strip().upper() if isinstance(period, str) and period.strip() else "UNKNOWN"
        grouped[(currency, period)].append(sample)
    return [
        {
            "currency": currency,
            "period": period,
            "sample_size": len(samples),
            "minimum": min(samples),
            "median": _median(samples),
            "maximum": max(samples),
        }
        for (currency, period), samples in sorted(grouped.items())
    ]


def _source_metrics(job_source_ids: dict[str, set[str]],
                    application_job_ids: set[str], labels: dict[str, str]) -> list[dict]:
    rows = []
    for source_id, job_ids in job_source_ids.items():
        jobs_with_applications = len(job_ids & application_job_ids)
        rows.append({
            "source_id": source_id,
            "source": labels.get(source_id, "Unknown source"),
            "jobs": len(job_ids),
            "jobs_with_applications": jobs_with_applications,
            "application_rate": _rate(jobs_with_applications, len(job_ids)),
        })
    return sorted(rows, key=lambda row: (-row["jobs"], row["source"].casefold(), row["source_id"]))


def build_analytics_report(store, profile_id: str, *, days: int = 90,
                           as_of: datetime | None = None) -> dict:
    """Build one bounded report from persisted profile-owned records.

    Source associations describe observed exposure only. A job associated with
    multiple sources is counted in each source row; no causal attribution is
    inferred from those associations.
    """
    if isinstance(days, bool) or not isinstance(days, int) or not 7 <= days <= 365:
        raise ValueError("ANALYTICS_DAYS_OUT_OF_RANGE")
    profile = store.profile(profile_id)
    end = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    first_day = end.date() - timedelta(days=days - 1)
    start = datetime.combine(first_day, time.min, tzinfo=timezone.utc)
    # Persisted timestamps are ISO strings and may carry offsets. The one-day
    # padding keeps every valid offset for an in-window instant in the SQL
    # candidate range; _timestamp below still applies the exact UTC window.
    query_start = (start - timedelta(days=1)).isoformat()
    query_end = (end + timedelta(days=1)).isoformat()
    job_discoveries: dict[str, datetime] = {}

    with store.engine.connect() as connection:
        for row in connection.execute(select(m.audit.c.timestamp, m.audit.c.payload).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "JOB_DISCOVERED",
                m.audit.c.timestamp >= query_start,
                m.audit.c.timestamp <= query_end)).mappings():
            occurred = _timestamp(row["timestamp"])
            payload = row["payload"]
            job_id = payload.get("job_id") if isinstance(payload, dict) else None
            if occurred and start <= occurred <= end and isinstance(job_id, str) and job_id:
                previous = job_discoveries.get(job_id)
                if previous is None or occurred < previous:
                    job_discoveries[job_id] = occurred

        job_ids = set(job_discoveries)
        job_times = list(job_discoveries.values())

        app_rows = [dict(row) for row in connection.execute(select(
            m.applications.c.id, m.applications.c.job_id, m.applications.c.state,
            m.applications.c.created_at, m.applications.c.target,
        ).where(m.applications.c.profile_id == profile_id,
                m.applications.c.created_at >= query_start,
                m.applications.c.created_at <= query_end)).mappings()]
        applications = []
        application_times: list[datetime] = []
        for row in app_rows:
            occurred = _timestamp(row["created_at"])
            if occurred and start <= occurred <= end:
                row["created_at_parsed"] = occurred
                applications.append(row)
                application_times.append(occurred)
        application_ids = [row["id"] for row in applications]
        reported = active_report_ids(connection, profile_id, application_ids)
        application_job_ids = {row["job_id"] for row in applications}

        job_rows = [dict(row) for row in connection.execute(select(
            m.jobs.c.id, m.jobs.c.attributes,
        ).where(m.jobs.c.id.in_(job_ids))).mappings()] if job_ids else []
        match_rows = list(connection.execute(select(
            m.matches.c.job_id, m.matches.c.score,
        ).where(m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == profile["version"],
                m.matches.c.job_id.in_(job_ids))).mappings()) if job_ids else []
        posting_rows = list(connection.execute(select(
            m.postings.c.id, m.postings.c.job_id,
        ).where(m.postings.c.job_id.in_(job_ids))).mappings()) if job_ids else []

        source_job_ids: dict[str, set[str]] = defaultdict(set)
        company_source_job_ids: dict[str, set[str]] = defaultdict(set)
        source_ids = set()
        company_source_ids = set()
        posting_to_job = {row["id"]: row["job_id"] for row in posting_rows}
        if posting_to_job:
            candidate_rows = connection.execute(select(
                m.posting_value_candidates.c.posting_id,
                m.posting_value_candidates.c.company_source_id,
                m.posting_value_candidates.c.normalized,
            ).where(m.posting_value_candidates.c.posting_id.in_(posting_to_job))).mappings()
            for candidate in candidate_rows:
                job_id = posting_to_job[candidate["posting_id"]]
                normalized = candidate["normalized"] or {}
                attributes = normalized.get("attributes") if isinstance(normalized, dict) else None
                source_id = attributes.get("source_id") if isinstance(attributes, dict) else None
                if isinstance(source_id, str) and source_id:
                    source_job_ids[source_id].add(job_id)
                    source_ids.add(source_id)
                company_source_id = candidate["company_source_id"]
                if isinstance(company_source_id, str) and company_source_id:
                    company_source_job_ids[company_source_id].add(job_id)
                    company_source_ids.add(company_source_id)

        source_labels = {}
        if source_ids:
            source_labels = {
                row["id"]: f"{row['provider']} · {row['name']}"
                for row in connection.execute(select(
                    m.job_sources.c.id, m.job_sources.c.provider, m.job_sources.c.name,
                ).where(m.job_sources.c.id.in_(source_ids))).mappings()
            }
        company_source_labels = {}
        if company_source_ids:
            company_source_labels = {
                row["id"]: f"{row['company']} · {row['provider']}"
                for row in connection.execute(select(
                    m.company_sources.c.id, m.company_sources.c.provider,
                    m.companies.c.name.label("company"),
                ).select_from(m.company_sources.join(
                    m.companies, m.companies.c.id == m.company_sources.c.company_id,
                )).where(m.company_sources.c.id.in_(company_source_ids))).mappings()
            }
        attempt_application_ids = set(connection.execute(select(
            m.attempts.c.application_id,
        ).where(m.attempts.c.application_id.in_(application_ids))).scalars()) if application_ids else set()

    tracking = list_application_tracking(store, profile_id, application_ids) if application_ids else {}
    statuses = {application_id: row.get("status") for application_id, row in tracking.items()}
    outcome_applications = [row for row in applications if statuses.get(row["id"]) in _OUTCOME_STATUSES]
    interview_count = sum(statuses.get(row["id"]) in _INTERVIEW_STATUSES for row in outcome_applications)
    rejected_count = sum(statuses.get(row["id"]) == "REJECTED" for row in outcome_applications)
    submission_outcomes = [row for row in applications if row["state"] in _SUBMISSION_OUTCOME_STATES]
    confirmed_count = sum(row["state"] == "CONFIRMED" for row in submission_outcomes)
    manual_denominator = len(attempt_application_ids)
    manual_count = sum(row["id"] in attempt_application_ids and row["state"] in _MANUAL_STATES
                       for row in applications)
    score_values = _measured_match_scores(match_rows)
    globally_attributed_jobs = set().union(*source_job_ids.values()) if source_job_ids else set()
    company_attributed_jobs = (
        set().union(*company_source_job_ids.values()) if company_source_job_ids else set()
    )

    return {
        "profile_id": profile_id,
        "window_days": days,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "jobs": {"total": len(job_ids), "timeline": _daily_counts(job_times, first_day, days)},
        "applications": {"total": len(applications), "timeline": _daily_counts(application_times, first_day, days)},
        "confirmations_reported_by_you": len(reported),
        "source_effectiveness": _source_metrics(source_job_ids, application_job_ids, source_labels),
        "company_source_effectiveness": _source_metrics(
            company_source_job_ids, application_job_ids, company_source_labels,
        ),
        "source_attribution_coverage": {
            "jobs_with_global_source": len(globally_attributed_jobs),
            "jobs_without_global_source": len(job_ids - globally_attributed_jobs),
            "jobs_with_company_source": len(company_attributed_jobs),
            "jobs_without_company_source": len(job_ids - company_attributed_jobs),
        },
        "average_match": {
            "value": round(sum(score_values) / len(score_values), 1) if score_values else None,
            "sample_size": len(score_values),
        },
        "interview_rate": {
            "value": _rate(interview_count, len(outcome_applications)),
            "numerator": interview_count, "denominator": len(outcome_applications),
        },
        "rejection_rate": {
            "value": _rate(rejected_count, len(outcome_applications)),
            "numerator": rejected_count, "denominator": len(outcome_applications),
        },
        "salary_distribution": _salary_distribution(job_rows),
        "ats_success_rate": {
            "value": _rate(confirmed_count, len(submission_outcomes)),
            "numerator": confirmed_count, "denominator": len(submission_outcomes),
        },
        "manual_intervention_rate": {
            "value": _rate(manual_count, manual_denominator),
            "numerator": manual_count, "denominator": manual_denominator,
        },
        "attribution_note": (
            "A job may appear under multiple observed sources; those associations are not causal. "
            "Interview and rejection rates use applications with a user-reported pipeline outcome. "
            "ATS success uses applications with a confirmed or unconfirmed submission outcome. "
            "Manual intervention reflects applications currently in a review or authentication state."
        ),
    }
