"""Profile-scoped source attribution projections over saved discovery evidence."""
from collections import defaultdict
from datetime import datetime, timezone
from statistics import median

from sqlalchemy import and_, func, select

from packages.persistence import models as m


MAX_ANALYTICS_JOBS = 5000
_AUTHORITIES = {"VERIFIED_ATS", "VERIFIED_EMPLOYER", "TRUSTED_INTEGRATED_BOARD",
                "DIRECT_EMPLOYER", "AGGREGATOR", "UNKNOWN"}


def _observed_time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso(value):
    return value.isoformat() if value is not None else None


def _source_label(value):
    if not isinstance(value, str):
        return None
    clean = "".join(character for character in value.strip() if character.isprintable())[:200]
    return clean or None


def source_attribution_analytics(store, profile_id):
    """Return bounded source history without exposing source URLs or raw postings."""
    with store.engine.connect() as connection:
        total_jobs = int(connection.execute(select(func.count()).select_from(m.jobs)).scalar_one())
        job_rows = [dict(row) for row in connection.execute(
            select(m.jobs.c.id, m.jobs.c.title, m.jobs.c.attributes,
                   m.companies.c.name.label("company"))
            .select_from(m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id))
            .order_by(m.jobs.c.id).limit(MAX_ANALYTICS_JOBS + 1)
        ).mappings()]
        truncated = len(job_rows) > MAX_ANALYTICS_JOBS
        job_rows = job_rows[:MAX_ANALYTICS_JOBS]
        job_ids = [row["id"] for row in job_rows]

        candidates = []
        if job_ids:
            candidates = [dict(row) for row in connection.execute(
                select(m.postings.c.job_id, m.posting_value_candidates.c.posting_id,
                       m.posting_value_candidates.c.observed_at,
                       m.posting_value_candidates.c.normalized,
                       m.posting_value_candidates.c.application_url)
                .select_from(m.posting_value_candidates.join(
                    m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
                .where(m.postings.c.job_id.in_(job_ids))
                .order_by(m.postings.c.job_id, m.posting_value_candidates.c.observed_at,
                          m.posting_value_candidates.c.id)
            ).mappings()]
        source_ids = {
            attrs.get("source_id")
            for row in candidates
            for attrs in [(row.get("normalized") or {}).get("attributes") or {}]
            if isinstance(attrs.get("source_id"), str) and attrs.get("source_id")
        }
        labels = {}
        if source_ids:
            source_rows = [dict(row) for row in connection.execute(
                select(m.job_sources.c.id, m.job_sources.c.name, m.job_sources.c.provider)
                    .where(m.job_sources.c.id.in_(source_ids))).mappings()]
            names = defaultdict(list)
            for row in source_rows:
                name = _source_label(row["name"])
                if name:
                    names[name.casefold()].append(row)
            for row in source_rows:
                name = _source_label(row["name"])
                if not name:
                    labels[row["id"]] = None
                elif len(names[name.casefold()]) == 1:
                    labels[row["id"]] = name
                else:
                    labels[row["id"]] = _source_label(f"{name} ({row['provider']})")

        applications = {}
        if job_ids:
            applications = {
                row["job_id"]: dict(row)
                for row in connection.execute(
                    select(m.applications.c.job_id, m.applications.c.state,
                           m.routes.c.provider, m.routes.c.tenant, m.routes.c.url)
                    .select_from(m.applications.outerjoin(
                        m.jobs, m.jobs.c.id == m.applications.c.job_id).outerjoin(
                        m.routes, and_(
                            m.routes.c.id == m.applications.c.route_id,
                            m.routes.c.job_id == m.applications.c.job_id,
                            m.routes.c.company_id == m.jobs.c.company_id,
                        )))
                    .where(m.applications.c.profile_id == profile_id,
                           m.applications.c.job_id.in_(job_ids))
                    .order_by(m.applications.c.created_at, m.applications.c.id)
                ).mappings()
            }

    job_times = defaultdict(dict)
    candidate_routes = defaultdict(lambda: defaultdict(set))
    posting_sources = defaultdict(lambda: defaultdict(set))
    for row in candidates:
        normalized = row.get("normalized")
        normalized = normalized if isinstance(normalized, dict) else {}
        attributes = normalized.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        source_id = attributes.get("source_id")
        if not isinstance(source_id, str) or not source_id:
            continue
        timestamp = _observed_time(row.get("observed_at"))
        if timestamp is not None:
            prior = job_times[row["job_id"]].get(source_id)
            if prior is None or timestamp < prior:
                job_times[row["job_id"]][source_id] = timestamp
        candidate_routes[row["job_id"]][source_id].add((
            attributes.get("provider"), attributes.get("tenant"),
            row.get("application_url"),
        ))
        posting_sources[row["job_id"]][row["posting_id"]].add(source_id)

    source_stats = defaultdict(lambda: {
        "observed_jobs": 0, "first_discoveries": 0,
        "tied_first_discoveries": 0, "compared_jobs": 0, "lags": [],
    })
    compared_jobs = 0
    tied_jobs = 0
    for observed_all in job_times.values():
        observed = {source_id: timestamp for source_id, timestamp in observed_all.items()
                    if labels.get(source_id)}
        if len(observed) < 2:
            for source_id in observed:
                source_stats[source_id]["observed_jobs"] += 1
            continue
        compared_jobs += 1
        earliest = min(observed.values())
        winners = {source_id for source_id, timestamp in observed.items()
                   if timestamp == earliest}
        if len(winners) > 1:
            tied_jobs += 1
        for source_id, timestamp in observed.items():
            stats = source_stats[source_id]
            stats["observed_jobs"] += 1
            stats["compared_jobs"] += 1
            stats["lags"].append((timestamp - earliest).total_seconds())
            if source_id in winners:
                if len(winners) > 1:
                    stats["tied_first_discoveries"] += 1
                else:
                    stats["first_discoveries"] += 1

    ranked = sorted(source_stats, key=lambda source_id: (
        -source_stats[source_id]["first_discoveries"],
        -source_stats[source_id]["observed_jobs"],
        (labels.get(source_id) or "Unknown source").casefold(), source_id,
    ))
    leader = None
    if compared_jobs and ranked:
        best_wins = source_stats[ranked[0]]["first_discoveries"]
        next_wins = source_stats[ranked[1]]["first_discoveries"] if len(ranked) > 1 else -1
        if best_wins > 0 and best_wins > next_wins and labels.get(ranked[0]):
            leader = labels[ranked[0]]
    speed = {
        "compared_jobs": compared_jobs,
        "tied_jobs": tied_jobs,
        "leader": leader,
        "sources": [{
            "source": labels.get(source_id) or "Unknown source",
            "observed_jobs": source_stats[source_id]["observed_jobs"],
            "first_discoveries": source_stats[source_id]["first_discoveries"],
            "tied_first_discoveries": source_stats[source_id]["tied_first_discoveries"],
            "compared_jobs": source_stats[source_id]["compared_jobs"],
            "median_lag_seconds": round(median(source_stats[source_id]["lags"]), 2)
            if source_stats[source_id]["lags"] else None,
        } for source_id in ranked],
    }

    jobs = []
    first_discovered_count = 0
    authoritative_count = 0
    application_count = 0
    for row in job_rows:
        job_id = row["id"]
        observed = job_times.get(job_id, {})
        first_discovered = None
        if observed:
            earliest = min(observed.values())
            first_sources = sorted(source_id for source_id, timestamp in observed.items()
                                   if timestamp == earliest)
            first_names = sorted({labels.get(source_id) or "Unknown source"
                                  for source_id in first_sources})
            first_discovered = {
                "source": first_names[0] if len(first_sources) == 1 and first_names[0] != "Unknown source" else None,
                "sources": first_names,
                "observed_at": _iso(earliest),
                "tied": len(first_sources) > 1,
            }
            first_discovered_count += 1

        attributes = row.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        resolution = attributes.get("source_resolution")
        resolution = resolution if isinstance(resolution, dict) else {}
        selected_posting = resolution.get("selected_posting_id")
        selected_sources = posting_sources.get(job_id, {}).get(selected_posting, set())
        selected_labels = {labels.get(source_id) for source_id in selected_sources if labels.get(source_id)}
        authority = resolution.get("authority")
        authoritative = None
        if selected_posting and selected_sources:
            authoritative = {
                "source": next(iter(selected_labels)) if len(selected_labels) == 1 else None,
                "authority": authority if authority in _AUTHORITIES else "UNKNOWN",
            }
            authoritative_count += 1

        application_source = None
        application = applications.get(job_id)
        if application:
            route_identity = (application.get("provider"), application.get("tenant"),
                              application.get("url"))
            route_is_usable = all(isinstance(value, str) and value.strip()
                                  for value in route_identity)
            route_sources = {
                source_id for source_id, identities in candidate_routes.get(job_id, {}).items()
                if route_is_usable and route_identity in identities
            }
            route_labels = {labels.get(source_id) for source_id in route_sources if labels.get(source_id)}
            application_source = {
                "source": next(iter(route_labels)) if len(route_labels) == 1 and len(route_sources) == 1 else None,
                "application_state": application["state"]
                if application["state"] in m.APPLICATION_STATES else "UNKNOWN",
            }
            if application_source["source"]:
                application_count += 1

        jobs.append({
            "job_id": job_id,
            "title": row["title"],
            "company": row["company"],
            "first_discovered": first_discovered,
            "authoritative_posting": authoritative,
            "application_source": application_source,
        })

    return {
        "profile_id": profile_id,
        "total_jobs": total_jobs,
        "sampled_jobs": len(job_rows),
        "truncated": truncated,
        "coverage": {
            "total_jobs": total_jobs,
            "sampled_jobs": len(job_rows),
            "first_discovered": first_discovered_count,
            "authoritative_posting": authoritative_count,
            "application_source": application_count,
        },
        "fastest_discovery": speed,
        "jobs": jobs,
    }
