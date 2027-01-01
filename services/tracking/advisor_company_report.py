"""Read-only, profile-scoped company milestones for advisor summaries."""
from datetime import date, datetime, timezone

from sqlalchemy import select

from packages.persistence import models as m
from services.tracking.applications import list_application_tracking


MILESTONE_STATUSES = (
    "APPLIED", "RECRUITER_CONTACT", "INTERVIEW", "TECHNICAL_INTERVIEW",
    "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN",
)
_MILESTONE_SET = frozenset(MILESTONE_STATUSES)
_USER_REPORTED_ATTRIBUTION = frozenset({"USER_REPORTED", "EXTERNAL_USER_REPORTED"})
_APPLICATION_BATCH_ROWS = 500


def _utc_event_date(value):
    """Return the UTC calendar date for an audit timestamp, or None if invalid."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).date()


def advisor_company_report(store, profile_id: str, start_date: date,
                           end_date: date) -> dict:
    """Summarize application creation and reported milestones by company.

    Each application contributes at most once per milestone status in the
    selected window, so a repeated status update does not inflate the report.
    Only append-only user-reported pipeline events are considered; internal
    application state and submission attempts are not evidence of a milestone.
    """
    if not isinstance(start_date, date) or not isinstance(end_date, date):
        raise ValueError("ADVISOR_REPORT_DATE_INVALID")
    if start_date > end_date:
        raise ValueError("ADVISOR_REPORT_WINDOW_INVALID")

    store.profile(profile_id)
    companies = {}
    with store.engine.connect() as connection:
        last_id = None
        while True:
            statement = (
                select(m.applications.c.id, m.applications.c.created_at,
                       m.jobs.c.company_id, m.companies.c.name.label("company"))
                .select_from(m.applications.join(
                    m.jobs, m.jobs.c.id == m.applications.c.job_id).join(
                    m.companies, m.companies.c.id == m.jobs.c.company_id))
                .where(m.applications.c.profile_id == profile_id)
            )
            if last_id is not None:
                statement = statement.where(m.applications.c.id > last_id)
            batch = list(connection.execute(
                statement.order_by(m.applications.c.id)
                .limit(_APPLICATION_BATCH_ROWS)
            ).mappings())
            if not batch:
                break
            last_id = batch[-1]["id"]
            tracking = list_application_tracking(
                store, profile_id, [row["id"] for row in batch])
            for row in batch:
                company = companies.setdefault(row["company_id"], {
                    "company_id": row["company_id"], "company": row["company"],
                    "applications_created": 0,
                    "milestone_application_count": 0, "milestones": {},
                })
                created = _utc_event_date(row["created_at"])
                if created is not None and start_date <= created <= end_date:
                    company["applications_created"] += 1
                statuses = set()
                for event in tracking[row["id"]]["history"]:
                    if (event.get("type") != "status"
                            or event.get("status") not in _MILESTONE_SET
                            or event.get("attribution") not in _USER_REPORTED_ATTRIBUTION):
                        continue
                    event_date = _utc_event_date(event.get("timestamp"))
                    if event_date is None or not start_date <= event_date <= end_date:
                        continue
                    statuses.add(event["status"])
                if statuses:
                    company["milestone_application_count"] += 1
                    for status in statuses:
                        company["milestones"][status] = (
                            company["milestones"].get(status, 0) + 1
                        )
            if len(batch) < _APPLICATION_BATCH_ROWS:
                break

    report_companies = []
    for company in companies.values():
        if (not company["applications_created"]
                and not company["milestone_application_count"]):
            continue
        milestones = {
            status: company["milestones"][status]
            for status in MILESTONE_STATUSES
            if company["milestones"].get(status)
        }
        report_companies.append({
            "company_id": company["company_id"],
            "company": company["company"],
            "applications_created": company["applications_created"],
            "milestone_application_count": company["milestone_application_count"],
            "milestones": milestones,
        })

    report_companies.sort(key=lambda item: (item["company"].casefold(), item["company_id"]))
    return {
        "window": {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        "evidence_basis": {
            "applications_created": "PERSISTED_APPLICATION_RECORDS",
            "milestones": "USER_REPORTED_APPLICATION_PIPELINE_STATUS",
        },
        "companies": report_companies,
    }
