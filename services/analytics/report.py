"""Read-only analytics derived from persisted profile and source observations."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
import math

from sqlalchemy import DateTime, and_, case, cast, func, literal, or_, select

from packages.persistence import models as m
from packages.persistence.store import identity
from services.applications.user_confirmation import active_report_ids


_INTERVIEW_STATUSES = {"INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW"}
_OUTCOME_STATUSES = {
    "APPLIED", "RECRUITER_CONTACT", "INTERVIEW", "TECHNICAL_INTERVIEW",
    "FINAL_INTERVIEW", "OFFER", "REJECTED", "WITHDRAWN",
}
_SUBMISSION_OUTCOME_STATES = {"CONFIRMED", "SUBMISSION_UNCONFIRMED"}
_MANUAL_STATES = {"AUTH_REQUIRED", "REVIEW_REQUIRED", "USER_INTERVENTION_REQUIRED"}
_MAX_SOURCE_ROWS = 100
_MAX_SALARY_ROWS = 100
_MAX_APPLICATION_ROWS = 10_000
_TRACKING_TARGETS = ("MOCK", "REAL", "EXTERNAL_REPORTED")
_TRACKING_BATCH_ROWS = 500
_READ_BATCH_ROWS = 500
_ATTRIBUTION_JOB_BATCH_ROWS = 400
_SOURCE_LABEL_BATCH_ROWS = 250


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


def _daily_counts_from_map(counts: dict[str, int], first_day: date, days: int) -> list[dict]:
    return [
        {
            "date": (first_day + timedelta(days=offset)).isoformat(),
            "count": int(counts.get((first_day + timedelta(days=offset)).isoformat(), 0)),
        }
        for offset in range(days)
    ]


def _salary_distribution(jobs: Iterable[dict]) -> tuple[list[dict], int]:
    seen_groups: set[tuple[str, str]] = set()
    grouped: dict[tuple[str, str], list[float]] = {}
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
        key = (currency, period)
        seen_groups.add(key)
        if key in grouped:
            grouped[key].append(sample)
        elif len(grouped) < _MAX_SALARY_ROWS:
            grouped[key] = [sample]
        else:
            largest = max(grouped)
            if key < largest:
                del grouped[largest]
                grouped[key] = [sample]
    rows = []
    for currency, period in sorted(grouped):
        samples = grouped[(currency, period)]
        rows.append({
            "currency": currency,
            "period": period,
            "sample_size": len(samples),
            "minimum": min(samples),
            "median": _median(samples),
            "maximum": max(samples),
        })
    return rows, len(seen_groups)


def _global_source_expression(connection):
    """Return the string-typed global source id expression for this dialect."""
    normalized = m.posting_value_candidates.c.normalized
    if connection.dialect.name == "postgresql":
        source_json = func.json_extract_path(normalized, "attributes", "source_id")
        source_text = func.json_extract_path_text(normalized, "attributes", "source_id")
        is_string = func.json_typeof(source_json) == "string"
    else:
        source_text = func.json_extract(normalized, "$.attributes.source_id")
        is_string = func.json_type(normalized, "$.attributes.source_id") == "text"
    return source_text, and_(is_string, source_text.is_not(None), source_text != "")


def _application_utc_expression(connection):
    created_at = m.applications.c.created_at
    if connection.dialect.name == "postgresql":
        return cast(created_at, DateTime(timezone=True))
    return func.unixepoch(created_at, "subsec")


def _application_utc_date_expression(connection):
    created_at = m.applications.c.created_at
    if connection.dialect.name == "postgresql":
        return func.to_char(
            func.timezone("UTC", cast(created_at, DateTime(timezone=True))),
            "YYYY-MM-DD",
        )
    return func.strftime("%Y-%m-%d", created_at)


def _application_window_condition(connection, profile_id: str, start: datetime,
                                  end: datetime, query_start: str, query_end: str):
    utc_expression = _application_utc_expression(connection)
    if connection.dialect.name == "postgresql":
        lower, upper = start, end
    else:
        lower, upper = start.timestamp(), end.timestamp()
    return and_(
        m.applications.c.profile_id == profile_id,
        m.applications.c.created_at >= query_start,
        m.applications.c.created_at <= query_end,
        utc_expression >= lower,
        utc_expression <= upper,
    )


def _legacy_tracking_status_present(connection) -> bool:
    """Detect pre-ownership tracking events that need the hash-join fallback."""
    context = m.audit.c.payload["application_context"]
    return connection.execute(
        select(literal(1)).select_from(m.audit).where(
            m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
            or_(
                context["profile_id"].as_string().is_(None),
                context["application_id"].as_string().is_(None),
                context["target"].as_string().is_(None),
                context["target"].as_string().notin_(_TRACKING_TARGETS),
            ),
        ).limit(1)
    ).first() is not None


def _tracking_status_counts(connection, profile_id: str, application_window) -> dict:
    """Return latest pipeline-status counts for all applications in SQL."""
    context = m.audit.c.payload["application_context"]
    context_profile = context["profile_id"].as_string()
    context_application = context["application_id"].as_string()
    context_target = context["target"].as_string()
    status = m.audit.c.payload["status"].as_string()
    sequence = func.coalesce(m.audit.c.payload["sequence"].as_integer(), 0)
    ranked = (
        select(
            context_application.label("application_id"),
            status.label("status"),
            func.row_number().over(
                partition_by=context_application,
                order_by=(sequence.desc(), m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
            ).label("position"),
        )
        .select_from(m.audit.join(
            m.applications, m.applications.c.id == context_application,
        ))
        .where(
            m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
            context_profile == profile_id,
            context_target.in_(_TRACKING_TARGETS),
            application_window,
        )
        .subquery()
    )
    return {
        row["status"]: int(row["count"])
        for row in connection.execute(
            select(ranked.c.status.label("status"), func.count().label("count"))
            .where(ranked.c.position == 1)
            .group_by(ranked.c.status)
        ).mappings()
    }


def _legacy_tracking_status_counts(connection, profile_id: str,
                                   application_window) -> dict:
    """Aggregate hash-addressed tracking events in bounded application batches."""
    counts = defaultdict(int)
    last_id = None
    while True:
        query = select(m.applications.c.id).where(application_window)
        if last_id is not None:
            query = query.where(m.applications.c.id > last_id)
        application_ids = [
            row[0] for row in connection.execute(
                query.order_by(m.applications.c.id).limit(_TRACKING_BATCH_ROWS)
            )
        ]
        if not application_ids:
            break
        last_id = application_ids[-1]
        entities = [
            identity("application-tracking", profile_id, application_id)
            for application_id in application_ids
        ]
        status = m.audit.c.payload["status"].as_string()
        sequence = func.coalesce(m.audit.c.payload["sequence"].as_integer(), 0)
        ranked = (
            select(
                m.audit.c.entity_id.label("entity_id"),
                status.label("status"),
                func.row_number().over(
                    partition_by=m.audit.c.entity_id,
                    order_by=(sequence.desc(), m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
                ).label("position"),
            )
            .where(
                m.audit.c.entity_id.in_(entities),
                m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
            )
            .subquery()
        )
        for row in connection.execute(
            select(ranked.c.status.label("status"), func.count().label("count"))
            .where(ranked.c.position == 1)
            .group_by(ranked.c.status)
        ).mappings():
            counts[row["status"]] += int(row["count"])
    return counts


def _source_labels(connection, *,
                   source_kind: str, source_ids: Iterable[str]) -> dict[str, str]:
    """Load display labels in bounded batches for the same source strings."""
    ordered = sorted(source_ids)
    labels = {}
    for offset in range(0, len(ordered), _SOURCE_LABEL_BATCH_ROWS):
        chunk = ordered[offset:offset + _SOURCE_LABEL_BATCH_ROWS]
        if source_kind == "global":
            rows = connection.execute(
                select(m.job_sources.c.id, m.job_sources.c.provider, m.job_sources.c.name)
                .where(m.job_sources.c.id.in_(chunk))
            ).mappings()
            for row in rows:
                if row["provider"] is not None and row["name"] is not None:
                    labels[row["id"]] = f"{row['provider']} · {row['name']}"
        else:
            rows = connection.execute(
                select(m.company_sources.c.id, m.company_sources.c.provider,
                       m.companies.c.name)
                .select_from(m.company_sources.outerjoin(
                    m.companies, m.companies.c.id == m.company_sources.c.company_id,
                ))
                .where(m.company_sources.c.id.in_(chunk))
            ).mappings()
            for row in rows:
                if row["name"] is not None and row["provider"] is not None:
                    labels[row["id"]] = f"{row['name']} · {row['provider']}"
    return labels


def _bounded_source_attribution(
    connection,
    *,
    source_expression,
    valid_source,
    source_kind: str,
    job_ids: set[str],
    application_job_ids: set[str],
) -> tuple[list[dict], int, int]:
    """Return bounded top source rows, total distinct sources and attributed jobs.

    Top rows are selected in SQL rather than hydrating every distinct source
    into Python response rows. The total source count and attributed job count
    remain exact so truncation is explicit.
    """
    if not job_ids:
        return [], 0, 0
    join_source = m.posting_value_candidates.join(
        m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id,
    )
    ordered_job_ids = sorted(job_ids)
    jobs_by_source: dict[str, int] = {}
    attributed_jobs = 0
    for offset in range(0, len(ordered_job_ids), _ATTRIBUTION_JOB_BATCH_ROWS):
        chunk = ordered_job_ids[offset:offset + _ATTRIBUTION_JOB_BATCH_ROWS]
        for row in connection.execute(
            select(
                source_expression.label("source_id"),
                func.count(func.distinct(m.postings.c.job_id)).label("jobs"),
            )
            .select_from(join_source)
            .where(m.postings.c.job_id.in_(chunk), valid_source)
            .group_by(source_expression)
        ).mappings():
            source_id = row["source_id"]
            jobs_by_source[source_id] = jobs_by_source.get(source_id, 0) + int(row["jobs"])
        attributed_jobs += int(connection.execute(
            select(func.count(func.distinct(m.postings.c.job_id)))
            .select_from(join_source)
            .where(m.postings.c.job_id.in_(chunk), valid_source)
        ).scalar_one() or 0)
    total_sources = len(jobs_by_source)
    if not total_sources:
        return [], 0, attributed_jobs
    labels = _source_labels(
        connection, source_kind=source_kind, source_ids=jobs_by_source,
    )
    ranked_source_ids = sorted(
        jobs_by_source,
        key=lambda source_id: (
            -jobs_by_source[source_id],
            (labels.get(source_id) or "Unknown source").casefold(),
            source_id,
        ),
    )
    top_source_ids = ranked_source_ids[:_MAX_SOURCE_ROWS]
    overlap_job_ids = sorted(job_ids & application_job_ids)
    jobs_with_applications: dict[str, int] = {}
    if top_source_ids and overlap_job_ids:
        for offset in range(0, len(overlap_job_ids), _ATTRIBUTION_JOB_BATCH_ROWS):
            chunk = overlap_job_ids[offset:offset + _ATTRIBUTION_JOB_BATCH_ROWS]
            for row in connection.execute(
                select(
                    source_expression.label("source_id"),
                    func.count(func.distinct(m.postings.c.job_id)).label("job_count"),
                )
                .select_from(join_source)
                .where(
                    m.postings.c.job_id.in_(chunk),
                    source_expression.in_(top_source_ids),
                    valid_source,
                )
                .group_by(source_expression)
            ).mappings():
                source_id = row["source_id"]
                jobs_with_applications[source_id] = (
                    jobs_with_applications.get(source_id, 0) + int(row["job_count"])
                )
    rows = [
        {
            "source_id": source_id,
            "source": labels.get(source_id) or "Unknown source",
            "jobs": jobs_by_source[source_id],
            "jobs_with_applications": jobs_with_applications.get(source_id, 0),
            "application_rate": _rate(
                jobs_with_applications.get(source_id, 0), jobs_by_source[source_id],
            ),
        }
        for source_id in top_source_ids
    ]
    rows.sort(key=lambda row: (-row["jobs"], row["source"].casefold(), row["source_id"]))
    return rows, total_sources, attributed_jobs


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
        last_timestamp = None
        last_id = None
        while True:
            discovery_query = select(
                m.audit.c.id, m.audit.c.timestamp, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == profile_id,
                m.audit.c.action == "JOB_DISCOVERED",
                m.audit.c.timestamp >= query_start,
                m.audit.c.timestamp <= query_end,
            )
            if last_id is not None:
                discovery_query = discovery_query.where(or_(
                    m.audit.c.timestamp > last_timestamp,
                    and_(m.audit.c.timestamp == last_timestamp,
                         m.audit.c.id > last_id),
                ))
            rows = connection.execute(
                discovery_query.order_by(m.audit.c.timestamp, m.audit.c.id)
                .limit(_READ_BATCH_ROWS)
            ).mappings().all()
            if not rows:
                break
            for row in rows:
                occurred = _timestamp(row["timestamp"])
                payload = row["payload"]
                job_id = payload.get("job_id") if isinstance(payload, dict) else None
                if occurred and start <= occurred <= end and isinstance(job_id, str) and job_id:
                    previous = job_discoveries.get(job_id)
                    if previous is None or occurred < previous:
                        job_discoveries[job_id] = occurred
            last_timestamp = rows[-1]["timestamp"]
            last_id = rows[-1]["id"]
            if len(rows) < _READ_BATCH_ROWS:
                break

        job_ids = set(job_discoveries)
        job_times = list(job_discoveries.values())

        application_window = _application_window_condition(
            connection, profile_id, start, end, query_start, query_end,
        )
        application_utc_expression = _application_utc_expression(connection)
        application_day_expression = _application_utc_date_expression(connection)
        application_day_rows = connection.execute(
            select(
                application_day_expression.label("day"),
                func.count().label("count"),
            )
            .where(application_window)
            .group_by(application_day_expression)
        ).mappings()
        application_day_counts = {
            row["day"]: int(row["count"])
            for row in application_day_rows
            if row["day"] is not None
        }
        applications_total = sum(application_day_counts.values())
        application_timeline = _daily_counts_from_map(
            application_day_counts, first_day, days,
        )
        application_state_rows = connection.execute(
            select(
                m.applications.c.state,
                func.count().label("count"),
            )
            .where(application_window)
            .group_by(m.applications.c.state)
        ).mappings()
        application_state_counts = {
            row["state"]: int(row["count"])
            for row in application_state_rows
        }
        submission_outcomes_count = sum(
            application_state_counts.get(state, 0)
            for state in _SUBMISSION_OUTCOME_STATES
        )
        confirmed_count = application_state_counts.get("CONFIRMED", 0)
        manual_row = connection.execute(
            select(
                func.count(func.distinct(m.applications.c.id)).label("denominator"),
                func.count(func.distinct(case(
                    (m.applications.c.state.in_(_MANUAL_STATES), m.applications.c.id),
                    else_=None,
                ))).label("manual"),
            )
            .select_from(m.applications.join(
                m.attempts, m.attempts.c.application_id == m.applications.c.id,
            ))
            .where(application_window)
        ).mappings().one()
        manual_denominator = int(manual_row["denominator"] or 0)
        manual_count = int(manual_row["manual"] or 0)
        if applications_total:
            if _legacy_tracking_status_present(connection):
                tracking_status_counts = _legacy_tracking_status_counts(
                    connection, profile_id, application_window,
                )
            else:
                tracking_status_counts = _tracking_status_counts(
                    connection, profile_id, application_window,
                )
        else:
            tracking_status_counts = {}
        outcome_count = sum(
            tracking_status_counts.get(status, 0) for status in _OUTCOME_STATUSES
        )
        interview_count = sum(
            tracking_status_counts.get(status, 0) for status in _INTERVIEW_STATUSES
        )
        rejected_count = tracking_status_counts.get("REJECTED", 0)
        applications = [dict(row) for row in connection.execute(
            select(
                m.applications.c.id,
                m.applications.c.job_id,
            )
            .where(application_window)
            .order_by(application_utc_expression.desc(), m.applications.c.id.desc())
            .limit(_MAX_APPLICATION_ROWS)
        ).mappings()]
        application_ids = [row["id"] for row in applications]
        reported = active_report_ids(connection, profile_id, application_ids)
        application_job_ids = {row["job_id"] for row in applications}

        salary_distribution = []
        salary_total = 0
        if job_ids:
            ordered_job_ids = sorted(job_ids)

            def salary_rows():
                for offset in range(0, len(ordered_job_ids), _READ_BATCH_ROWS):
                    batch = ordered_job_ids[offset:offset + _READ_BATCH_ROWS]
                    with connection.execute(
                        select(m.jobs.c.id, m.jobs.c.attributes)
                        .where(m.jobs.c.id.in_(batch))
                        .order_by(m.jobs.c.id)
                        .limit(_READ_BATCH_ROWS)
                        .execution_options(yield_per=_READ_BATCH_ROWS)
                    ) as result:
                        for row in result.mappings():
                            yield dict(row)

            salary_distribution, salary_total = _salary_distribution(salary_rows())
            match_scores = []
            seen_match_jobs = set()
            for offset in range(0, len(ordered_job_ids), _READ_BATCH_ROWS):
                batch = ordered_job_ids[offset:offset + _READ_BATCH_ROWS]
                last_job = None
                last_match_id = None
                while True:
                    match_query = select(
                        m.matches.c.id, m.matches.c.job_id, m.matches.c.score,
                    ).where(
                        m.matches.c.profile_id == profile_id,
                        m.matches.c.profile_version == profile["version"],
                        m.matches.c.job_id.in_(batch),
                    )
                    if last_match_id is not None:
                        match_query = match_query.where(or_(
                            m.matches.c.job_id > last_job,
                            and_(m.matches.c.job_id == last_job,
                                 m.matches.c.id > last_match_id),
                        ))
                    match_rows = connection.execute(
                        match_query.order_by(m.matches.c.job_id, m.matches.c.id)
                        .limit(_READ_BATCH_ROWS)
                    ).mappings().all()
                    if not match_rows:
                        break
                    for row in match_rows:
                        if row["score"] is not None and row["job_id"] not in seen_match_jobs:
                            seen_match_jobs.add(row["job_id"])
                            match_scores.append(float(row["score"]))
                    last_job = match_rows[-1]["job_id"]
                    last_match_id = match_rows[-1]["id"]
                    if len(match_rows) < _READ_BATCH_ROWS:
                        break
        else:
            match_scores = []

        source_expression, valid_source = _global_source_expression(connection)
        source_effectiveness, source_total, globally_attributed_count = _bounded_source_attribution(
            connection,
            source_expression=source_expression,
            valid_source=valid_source,
            source_kind="global",
            job_ids=job_ids,
            application_job_ids=application_job_ids,
        )
        company_source_expression = m.posting_value_candidates.c.company_source_id
        company_source_effectiveness, company_source_total, company_attributed_count = (
            _bounded_source_attribution(
                connection,
                source_expression=company_source_expression,
                valid_source=and_(
                    company_source_expression.is_not(None), company_source_expression != "",
                ),
                source_kind="company",
                job_ids=job_ids,
                application_job_ids=application_job_ids,
            )
        )
    score_values = match_scores
    source_truncated = source_total > _MAX_SOURCE_ROWS
    company_source_truncated = company_source_total > _MAX_SOURCE_ROWS
    salary_truncated = salary_total > _MAX_SALARY_ROWS
    applications_truncated = applications_total > len(applications)
    attribution_note = (
        "A job may appear under multiple observed sources; those associations are not causal. "
        "Interview and rejection rates use applications with a user-reported pipeline outcome. "
        "ATS success uses applications with a confirmed or unconfirmed submission outcome. "
        "Manual intervention reflects applications currently in a review or authentication state."
    )
    if source_truncated:
        attribution_note += (
            f" Source effectiveness is limited to the top {_MAX_SOURCE_ROWS} of "
            f"{source_total:,} sources by jobs in this window."
        )
    if company_source_truncated:
        attribution_note += (
            f" Company-source effectiveness is limited to the top {_MAX_SOURCE_ROWS} of "
            f"{company_source_total:,} company sources by jobs in this window."
        )
    if salary_truncated:
        attribution_note += (
            f" Salary distribution is limited to the first {_MAX_SALARY_ROWS} of "
            f"{salary_total:,} salary currency/period groups in sorted order."
        )
    if applications_truncated:
        attribution_note += (
            f" Application total, timeline, state/attempt-based and tracking-status rates "
            f"are exact; attribution uses the newest {len(applications):,} of "
            f"{applications_total:,} applications in this window. Confirmation count uses "
            f"the same eligible sample: numerator {len(reported):,}, denominator "
            f"{len(applications):,} applications (of {applications_total:,} total)."
        )
    else:
        attribution_note += (
            f" Confirmation count uses all {len(applications):,} eligible applications in "
            f"this window: numerator {len(reported):,}, denominator {len(applications):,}."
        )

    return {
        "profile_id": profile_id,
        "window_days": days,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "jobs": {"total": len(job_ids), "timeline": _daily_counts(job_times, first_day, days)},
        "applications": {"total": applications_total, "timeline": application_timeline},
        "applications_sample_size": len(applications),
        "applications_truncated": applications_truncated,
        "confirmations_reported_by_you": len(reported),
        "confirmations_reported_by_you_sample": {
            "numerator": len(reported),
            "denominator": len(applications),
            "total_applications": applications_total,
            "truncated": applications_truncated,
        },
        "source_effectiveness": source_effectiveness,
        "source_effectiveness_total_count": source_total,
        "source_effectiveness_truncated": source_truncated,
        "company_source_effectiveness": company_source_effectiveness,
        "company_source_effectiveness_total_count": company_source_total,
        "company_source_effectiveness_truncated": company_source_truncated,
        "source_attribution_coverage": {
            "jobs_with_global_source": globally_attributed_count,
            "jobs_without_global_source": len(job_ids) - globally_attributed_count,
            "jobs_with_company_source": company_attributed_count,
            "jobs_without_company_source": len(job_ids) - company_attributed_count,
        },
        "average_match": {
            "value": round(sum(score_values) / len(score_values), 1) if score_values else None,
            "sample_size": len(score_values),
        },
        "interview_rate": {
            "value": _rate(interview_count, outcome_count),
            "numerator": interview_count, "denominator": outcome_count,
        },
        "rejection_rate": {
            "value": _rate(rejected_count, outcome_count),
            "numerator": rejected_count, "denominator": outcome_count,
        },
        "salary_distribution": salary_distribution,
        "salary_distribution_total_count": salary_total,
        "salary_distribution_truncated": salary_truncated,
        "ats_success_rate": {
            "value": _rate(confirmed_count, submission_outcomes_count),
            "numerator": confirmed_count, "denominator": submission_outcomes_count,
        },
        "manual_intervention_rate": {
            "value": _rate(manual_count, manual_denominator),
            "numerator": manual_count, "denominator": manual_denominator,
        },
        "attribution_note": attribution_note,
    }
