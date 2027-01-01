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
_BATCH_ROWS = 500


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

        state_rows = connection.execute(
            select(m.applications.c.state, func.count().label("count"))
            .where(m.applications.c.profile_id == profile_id)
            .group_by(m.applications.c.state)
        ).mappings()
        state_counts = {row["state"]: int(row["count"]) for row in state_rows}
        applications_prepared = sum(
            count for state, count in state_counts.items()
            if state != "EXTERNALLY_APPLIED"
        )
        manual_reviews = sum(
            state_counts.get(state, 0) for state in _MANUAL_REVIEW_STATES
        )

        confirmations_reported = 0
        applications_submitted = 0
        interviews = 0
        offers = 0
        last_id = None
        while True:
            query = select(m.applications.c.id).where(
                m.applications.c.profile_id == profile_id,
            )
            if last_id is not None:
                query = query.where(m.applications.c.id > last_id)
            batch_ids = [
                row[0] for row in connection.execute(
                    query.order_by(m.applications.c.id).limit(_BATCH_ROWS)
                )
            ]
            if not batch_ids:
                break
            last_id = batch_ids[-1]
            confirmations_reported += len(
                active_report_ids(connection, profile_id, batch_ids)
            )
            entities = {
                identity("application-tracking", profile_id, application_id): application_id
                for application_id in batch_ids
            }
            entity_ids = list(entities)
            ranked = (
                select(
                    m.audit.c.entity_id.label("entity_id"),
                    m.audit.c.payload["status"].as_string().label("status"),
                    m.audit.c.payload["attribution"].as_string().label("attribution"),
                    func.row_number().over(
                        partition_by=m.audit.c.entity_id,
                        order_by=(
                            func.coalesce(
                                m.audit.c.payload["sequence"].as_integer(), 0,
                            ).desc(),
                            m.audit.c.timestamp.desc(),
                            m.audit.c.id.desc(),
                        ),
                    ).label("position"),
                )
                .where(
                    m.audit.c.entity_id.in_(entity_ids),
                    m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
                )
                .subquery()
            )
            submitted = set()
            for row in connection.execute(
                select(m.audit.c.entity_id).where(
                    m.audit.c.entity_id.in_(entity_ids),
                    m.audit.c.action == "EXTERNAL_APPLICATION_REPORTED",
                ).distinct().limit(len(entity_ids))
            ):
                submitted.add(entities[row[0]])
            for row in connection.execute(
                select(ranked.c.entity_id, ranked.c.status, ranked.c.attribution)
                .where(ranked.c.position == 1)
            ).mappings():
                if row["attribution"] not in {"USER_REPORTED", "EXTERNAL_USER_REPORTED"}:
                    continue
                status = row["status"]
                if status in _INTERVIEW_STATUSES:
                    interviews += 1
                elif status == "OFFER":
                    offers += 1
                if status == "APPLIED":
                    submitted.add(entities[row["entity_id"]])
            applications_submitted += len(submitted)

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
            "applications_prepared": applications_prepared,
            "applications_submitted": applications_submitted,
            "confirmations_reported_by_you": confirmations_reported,
            "manual_reviews": manual_reviews,
            "interviews": interviews,
            "offers": offers,
        },
    }


__all__ = ["dashboard_metrics"]
