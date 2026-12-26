"""Truthful, profile-scoped counters for the Dashboard Metrics view."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.store import identity
from services.applications.user_confirmation import active_report_ids


_MANUAL_REVIEW_STATES = {
    "REVIEW_REQUIRED", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
    "SUBMISSION_UNCONFIRMED", "UNKNOWN",
}
_INTERVIEW_STATUSES = {"INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW"}
_TRACKING_ACTIONS = {"APPLICATION_PIPELINE_STATUS", "EXTERNAL_APPLICATION_REPORTED"}


def dashboard_metrics(store, profile_id: str) -> dict:
    """Return dashboard totals from durable records without inferring outcomes.

    Day-based collection/discovery counts use UTC timestamps. Job discovery
    uses canonical first-seen timestamps because posting fetch times change on
    refresh. "Strong" follows the product's existing 75-point match category
    boundary. Applications are counted from persisted profile records;
    submitted outcomes require an explicit user-reported APPLIED state or
    external application report. Local MOCK confirmations are not presented as
    employer submissions.
    """
    profile = store.profile(profile_id)
    now = datetime.now(timezone.utc)
    today = now.date()
    start = datetime.combine(today, time.min, tzinfo=timezone.utc).isoformat()
    tomorrow = datetime.combine(today + timedelta(days=1), time.min,
                                tzinfo=timezone.utc).isoformat()

    with store.engine.connect() as connection:
        first_seen_at = m.jobs.c.attributes["first_seen_at"].as_string()
        jobs_discovered_today = connection.execute(select(
            func.count(func.distinct(m.jobs.c.id))
        ).select_from(m.jobs.join(
            m.postings, m.postings.c.job_id == m.jobs.c.id,
        )).where(
            first_seen_at >= start,
            first_seen_at < tomorrow,
        )).scalar_one()

        unique_jobs = connection.execute(select(func.count()).select_from(m.jobs)).scalar_one()
        duplicate_postings = select(
            m.postings.c.job_id,
            func.count().label("posting_count"),
        ).group_by(m.postings.c.job_id).having(func.count() > 1).subquery()
        duplicates_merged = connection.execute(select(
            func.coalesce(func.sum(duplicate_postings.c.posting_count - 1), 0)
        )).scalar_one()

        company_id_expr = m.audit.c.payload["company_id"].as_string()
        new_companies = connection.execute(select(
            func.count(func.distinct(company_id_expr))
        ).where(
            m.audit.c.action == "COMPANY_DISCOVERED",
            m.audit.c.timestamp >= start,
            m.audit.c.timestamp < tomorrow,
        )).scalar_one()

        direct_company_sources_added = connection.execute(select(
            func.count(func.distinct(m.company_sources.c.id))
        ).where(m.company_sources.c.origin == "USER_WATCHED")).scalar_one()

        strong_matches = connection.execute(select(
            func.count(func.distinct(m.matches.c.job_id))
        ).where(
            m.matches.c.profile_id == profile_id,
            m.matches.c.profile_version == profile["version"],
            m.matches.c.score >= 75,
        )).scalar_one()

        applications = list(connection.execute(select(
            m.applications.c.id,
            m.applications.c.state,
            m.applications.c.submitted_at,
            m.applications.c.confirmation,
        ).where(m.applications.c.profile_id == profile_id)).mappings())

        application_ids = {row["id"] for row in applications}
        reported = active_report_ids(connection, profile_id, application_ids)
        application_entities = {
            identity("application-tracking", profile_id, application_id): application_id
            for application_id in application_ids
        }
        tracking_rows = []
        entity_ids = list(application_entities)
        for offset in range(0, len(entity_ids), 500):
            tracking_rows.extend(connection.execute(select(
                m.audit.c.entity_id, m.audit.c.action, m.audit.c.payload,
                m.audit.c.timestamp, m.audit.c.id,
            ).where(
                m.audit.c.entity_id.in_(entity_ids[offset:offset + 500]),
                m.audit.c.action.in_(_TRACKING_ACTIONS),
            )).mappings())

    submitted = set()

    latest_statuses = {}
    for row in tracking_rows:
        application_id = application_entities[row["entity_id"]]
        payload = row["payload"]
        if row["action"] == "EXTERNAL_APPLICATION_REPORTED":
            submitted.add(application_id)
        elif row["action"] == "APPLICATION_PIPELINE_STATUS":
            sequence = payload.get("sequence", 0)
            previous = latest_statuses.get(application_id)
            ordering = (sequence, row["timestamp"], row["id"])
            if previous is None or ordering > previous[0]:
                latest_statuses[application_id] = (ordering, payload)

    interviews = 0
    offers = 0
    for application_id, (_, payload) in latest_statuses.items():
        if payload.get("attribution") not in {"USER_REPORTED", "EXTERNAL_USER_REPORTED"}:
            continue
        status = payload.get("status")
        if status in _INTERVIEW_STATUSES:
            interviews += 1
        elif status == "OFFER":
            offers += 1
        if status == "APPLIED":
            submitted.add(application_id)

    return {
        "profile_id": profile_id,
        "as_of_date_utc": today.isoformat(),
        "metrics": {
            "jobs_discovered_today": int(jobs_discovered_today),
            "unique_jobs": int(unique_jobs),
            "duplicates_merged": int(duplicates_merged),
            "new_companies": int(new_companies),
            "direct_company_sources_added": int(direct_company_sources_added),
            "strong_matches": int(strong_matches),
            "applications_prepared": sum(
                application["state"] != "EXTERNALLY_APPLIED"
                for application in applications
            ),
            "applications_submitted": len(submitted & application_ids),
            "confirmations_reported_by_you": len(reported),
            "manual_reviews": sum(row["state"] in _MANUAL_REVIEW_STATES
                                   for row in applications),
            "interviews": interviews,
            "offers": offers,
        },
    }


__all__ = ["dashboard_metrics"]
