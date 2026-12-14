"""Deterministic, bounded poll-interval learning from source and match history."""
from datetime import datetime, timedelta, timezone
from math import isfinite


MIN_POLL_SECONDS = 300
MAX_POLL_SECONDS = 604800
STRONG_MATCH_MINIMUM = 75
PRODUCTIVE_MATCH_THRESHOLD = 3
UNPRODUCTIVE_HISTORY_DAYS = 175
UNPRODUCTIVE_REFRESH_THRESHOLD = 3


def derive_schedule(*, baseline_seconds, sampled_jobs_90d, strong_matches_90d,
                    strong_matches_180d, successful_refreshes_180d,
                    history_span_days, unscored_jobs_180d=0):
    """Adjust a configured interval only when source history supports a signal.

    Current strong matches shorten the baseline by half. A source with a
    sustained, roughly six-month observation history and no strong matches
    doubles it. Sparse, stale, or ambiguous history leaves the baseline intact.
    """
    if (type(baseline_seconds) is not int
            or not MIN_POLL_SECONDS <= baseline_seconds <= MAX_POLL_SECONDS):
        raise ValueError("SOURCE_LEARNING_BASELINE_INVALID")
    counts = (sampled_jobs_90d, strong_matches_90d, strong_matches_180d,
              successful_refreshes_180d, unscored_jobs_180d)
    if any(type(value) is not int or value < 0 for value in counts):
        raise ValueError("SOURCE_LEARNING_COUNTS_INVALID")
    if (not isinstance(history_span_days, (int, float))
            or isinstance(history_span_days, bool)
            or not isfinite(history_span_days)
            or history_span_days < 0):
        raise ValueError("SOURCE_LEARNING_SPAN_INVALID")
    if strong_matches_90d > sampled_jobs_90d or strong_matches_180d < strong_matches_90d:
        raise ValueError("SOURCE_LEARNING_COUNTS_INCONSISTENT")

    if sampled_jobs_90d >= PRODUCTIVE_MATCH_THRESHOLD and strong_matches_90d >= PRODUCTIVE_MATCH_THRESHOLD:
        mode = "PRODUCTIVE"
        raw_interval = baseline_seconds // 2
        reason = (f"{strong_matches_90d} strong matches among {sampled_jobs_90d} distinct source jobs "
                  "in the last 90 days support more frequent checks.")
    elif (successful_refreshes_180d >= UNPRODUCTIVE_REFRESH_THRESHOLD
          and history_span_days >= UNPRODUCTIVE_HISTORY_DAYS
          and strong_matches_180d == 0 and unscored_jobs_180d == 0):
        mode = "UNPRODUCTIVE"
        raw_interval = baseline_seconds * 2
        reason = ("No strong matches were found in roughly six months of successful source checks. "
                  "Less frequent checks can reduce unnecessary requests.")
    else:
        mode = "BASELINE"
        raw_interval = baseline_seconds
        reason = "There is not enough recent source and match history to adjust your configured interval."

    effective = max(MIN_POLL_SECONDS, min(MAX_POLL_SECONDS, raw_interval))
    if mode != "BASELINE" and effective == baseline_seconds:
        reason += " The configured interval is already at the scheduling limit."
    return {
        "mode": mode,
        "baseline_seconds": baseline_seconds,
        "effective_seconds": effective,
        "sampled_jobs_90d": sampled_jobs_90d,
        "strong_matches_90d": strong_matches_90d,
        "strong_matches_180d": strong_matches_180d,
        "unscored_jobs_180d": unscored_jobs_180d,
        "successful_refreshes_180d": successful_refreshes_180d,
        "history_span_days": float(history_span_days),
        "reason": reason,
    }


def source_schedule_learning(connection, baselines, profile_ids, *, at=None):
    """Project schedules in two grouped queries for the current feed endpoints."""
    from sqlalchemy import and_, func, select
    from packages.persistence import models as m

    if not baselines or not profile_ids:
        return {}
    reference = at or datetime.now(timezone.utc)
    if not isinstance(reference, datetime) or reference.tzinfo is None or reference.utcoffset() is None:
        raise ValueError("SOURCE_LEARNING_TIME_INVALID")
    reference = reference.astimezone(timezone.utc)
    recent = (reference - timedelta(days=90)).isoformat()
    start = (reference - timedelta(days=180)).isoformat()
    end = reference.isoformat()

    observations = m.source_quality_observations
    history = select(
        observations.c.id, observations.c.company_source_id, observations.c.observed_at,
    ).select_from(observations.join(m.company_sources, and_(
        observations.c.company_source_id == m.company_sources.c.id,
        observations.c.source_endpoint == m.company_sources.c.endpoint,
    ))).where(
        observations.c.company_source_id.in_(list(baselines)),
        observations.c.succeeded.is_(True),
        observations.c.observed_at.between(start, end),
    ).subquery()
    spans = {}
    for source, count, first, last in connection.execute(select(
        history.c.company_source_id, func.count(),
        func.min(history.c.observed_at), func.max(history.c.observed_at),
    ).group_by(history.c.company_source_id)):
        elapsed = (datetime.fromisoformat(last.replace("Z", "+00:00"))
                   - datetime.fromisoformat(first.replace("Z", "+00:00")))
        spans[source] = (count, max(0.0, elapsed.total_seconds() / 86400))

    candidates = m.posting_value_candidates
    current_scores = select(m.matches.c.job_id, m.matches.c.score).select_from(
        m.profiles.join(m.matches, and_(
            m.matches.c.profile_id == m.profiles.c.id,
            m.matches.c.profile_version == m.profiles.c.version,
        ))
    ).where(m.profiles.c.id.in_(profile_ids)).subquery()
    # Repeated sightings, alternate postings and multiple matching profiles
    # count only once per canonical job for the source.
    observed = history.join(candidates, and_(
        candidates.c.quality_observation_id == history.c.id,
        candidates.c.company_source_id == history.c.company_source_id,
    )).join(m.postings, m.postings.c.id == candidates.c.posting_id)
    sightings = select(
        history.c.company_source_id, m.postings.c.job_id,
        func.max(candidates.c.observed_at).label("seen"),
    ).select_from(observed).where(
        candidates.c.observed_at.between(start, end)
    ).group_by(history.c.company_source_id, m.postings.c.job_id).subquery()
    jobs = select(
        sightings.c.company_source_id, sightings.c.job_id, sightings.c.seen,
        func.max(current_scores.c.score).label("score"),
    ).select_from(sightings.outerjoin(
        current_scores, current_scores.c.job_id == sightings.c.job_id,
    )).group_by(sightings.c.company_source_id, sightings.c.job_id, sightings.c.seen).subquery()
    strong = jobs.c.score >= STRONG_MATCH_MINIMUM
    counts = {source: (total, fast, all_strong, unscored)
              for source, total, fast, all_strong, unscored in connection.execute(select(
                  jobs.c.company_source_id,
                  func.count().filter(jobs.c.seen >= recent),
                  func.count().filter(and_(jobs.c.seen >= recent, strong)),
                  func.count().filter(strong),
                  func.count().filter(jobs.c.score.is_(None)),
              ).group_by(jobs.c.company_source_id))}
    projected = {}
    for source, baseline in baselines.items():
        total, fast, all_strong, unscored = counts.get(source, (0, 0, 0, 0))
        refreshes, span = spans.get(source, (0, 0.0))
        projected[source] = derive_schedule(
            baseline_seconds=baseline, sampled_jobs_90d=total,
            strong_matches_90d=fast, strong_matches_180d=all_strong,
            successful_refreshes_180d=refreshes, history_span_days=span,
            unscored_jobs_180d=unscored,
        )
    return projected
