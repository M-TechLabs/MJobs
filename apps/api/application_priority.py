"""Read-only profile/job-scoped projection of advisory application priority."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Callable

from fastapi import APIRouter, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity
from services.company_discovery.domains import VERIFIED_METHODS, is_aggregator_domain, normalize_domain
from services.discovery.recruiter_classification import classify_recruiter
from services.matching.user_match_feedback import (
    EXPLICIT_EXPERIENCE_LEVELS, list_feedback_preferences,
)


_FACTOR_FIELDS = {"key", "label", "score", "contribution", "status", "explanation", "source"}
_PRIORITY_BANDS = {"UNKNOWN", "LOW", "NORMAL", "HIGH"}


def _error(status_code: int, code: str):
    raise HTTPException(status_code=status_code, detail={"code": code})


def _parse_aware(value: Any):
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (OverflowError, TypeError, ValueError):
        return None


def _profile(store, profile_id: str) -> dict:
    try:
        profile = store.profile(profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        _error(404, "APPLICATION_PRIORITY_PROFILE_NOT_FOUND")
    if not isinstance(profile, dict) or profile.get("id") != profile_id:
        _error(404, "APPLICATION_PRIORITY_PROFILE_NOT_FOUND")
    return profile


def _load_job_match(store, profile_id: str, profile_version: str, job_id: str):
    with store.engine.connect() as connection:
        job = connection.execute(select(m.jobs).where(
            m.jobs.c.id == job_id,
        )).mappings().one_or_none()
        if job is None:
            _error(404, "APPLICATION_PRIORITY_JOB_NOT_FOUND")
        match = connection.execute(select(m.matches).where(
            m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile_id,
            m.matches.c.profile_version == profile_version,
        )).mappings().one_or_none()
        if match is None:
            prior_match = connection.execute(select(m.matches.c.id).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == profile_id,
            ).limit(1)).first()
            if prior_match is not None:
                _error(409, "APPLICATION_PRIORITY_STALE_CONTEXT")
            _error(404, "APPLICATION_PRIORITY_JOB_NOT_FOUND")

        posting_times = connection.execute(select(m.postings.c.fetched_at).where(
            m.postings.c.job_id == job_id,
        ).order_by(m.postings.c.fetched_at.desc(), m.postings.c.id.asc())).scalars().all()
    return dict(job), dict(match), list(posting_times)


def _qualified_unavailable_application_routes(store, jobs):
    """Batch-qualify negative links against current routes and live source proof.

    The mutable job source-resolution summary is only a reference: candidate,
    current-source, employer-domain/ATS binding, and exact route facts are read
    again from their persisted authority tables. Native Greenhouse is the only
    ATS proof handled here; unsupported ATS bindings fail closed.
    """
    rows = [row for row in jobs if isinstance(row, Mapping) and isinstance(row.get("id"), str)]
    resolutions = {}
    for row in rows:
        attrs = row.get("attributes")
        resolution = attrs.get("source_resolution") if isinstance(attrs, Mapping) else None
        if not isinstance(resolution, Mapping):
            continue
        candidate_id = resolution.get("selected_candidate_id")
        if isinstance(candidate_id, str) and candidate_id:
            resolutions[row["id"]] = resolution
    candidate_ids = sorted({r["selected_candidate_id"] for r in resolutions.values()})
    job_ids = sorted({row["id"] for row in rows})
    if not candidate_ids or not job_ids:
        return set()

    latest_ranked = select(
        m.posting_value_candidates.c.id.label("candidate_id"),
        m.postings.c.job_id,
        m.posting_value_candidates.c.observed_at,
        func.row_number().over(
            partition_by=m.postings.c.job_id,
            order_by=(m.posting_value_candidates.c.observed_at.desc(),
                      m.posting_value_candidates.c.id.desc()),
        ).label("rank"),
    ).select_from(m.posting_value_candidates.join(
        m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id,
    )).where(m.postings.c.job_id.in_(job_ids)).subquery()

    with store.engine.connect() as connection:
        candidates = connection.execute(select(
            m.posting_value_candidates.c.id,
            m.posting_value_candidates.c.posting_id,
            m.posting_value_candidates.c.company_source_id,
            m.posting_value_candidates.c.application_url,
            m.posting_value_candidates.c.first_party_observed,
            m.posting_value_candidates.c.normalized,
            m.posting_value_candidates.c.observed_at.label("candidate_observed_at"),
            m.postings.c.job_id,
            m.source_application_link_observations.c.requested_url,
            m.source_application_link_observations.c.final_url,
            m.source_application_link_observations.c.result,
            m.source_application_link_observations.c.response_status,
            m.source_application_link_observations.c.observed_at.label("link_observed_at"),
            m.company_sources.c.company_id.label("source_company_id"),
            m.company_sources.c.provider.label("source_provider"),
            m.company_sources.c.tenant.label("source_tenant"),
            m.company_sources.c.endpoint.label("source_endpoint"),
            m.company_sources.c.enabled.label("source_enabled"),
            m.company_sources.c.collector_source_id,
            m.company_sources.c.ats_tenant_id,
            m.job_sources.c.provider.label("collector_provider"),
            m.job_sources.c.tenant.label("collector_tenant"),
            m.job_sources.c.enabled.label("collector_enabled"),
            m.company_ats_tenants.c.company_id.label("ats_company_id"),
            m.company_ats_tenants.c.provider.label("ats_provider"),
            m.company_ats_tenants.c.tenant_identifier.label("ats_tenant"),
        ).select_from(
            m.posting_value_candidates.join(m.postings,
                m.postings.c.id == m.posting_value_candidates.c.posting_id)
            .join(m.source_application_link_observations,
                m.source_application_link_observations.c.candidate_id == m.posting_value_candidates.c.id)
            .join(m.company_sources,
                m.company_sources.c.id == m.posting_value_candidates.c.company_source_id)
            .outerjoin(m.job_sources,
                m.job_sources.c.id == m.company_sources.c.collector_source_id)
            .outerjoin(m.company_ats_tenants,
                m.company_ats_tenants.c.id == m.company_sources.c.ats_tenant_id)
        ).where(m.posting_value_candidates.c.id.in_(candidate_ids))).mappings().all()
        latest = connection.execute(select(
            latest_ranked.c.candidate_id, latest_ranked.c.job_id,
            latest_ranked.c.observed_at, latest_ranked.c.rank,
        ).where(latest_ranked.c.rank <= 2)).mappings().all()
        routes = connection.execute(select(
            m.routes.c.job_id, m.routes.c.url,
        ).where(m.routes.c.job_id.in_(job_ids))).mappings().all()
        company_ids = sorted({row.get("company_id") for row in rows if row.get("company_id")})
        domains = connection.execute(select(
            m.company_domains.c.company_id, m.company_domains.c.domain,
            m.company_domains.c.verified, m.company_domains.c.verification_method,
            m.company_domains.c.evidence,
        ).where(m.company_domains.c.company_id.in_(company_ids))).mappings().all() if company_ids else []

    candidates_by_id = {row["id"]: row for row in candidates}
    routes_by_job = {}
    for route in routes:
        routes_by_job.setdefault(route["job_id"], []).append(route["url"])
    latest_by_job = {}
    for candidate in latest:
        latest_by_job.setdefault(candidate["job_id"], []).append(candidate)
    domains_by_company = {}
    for domain in domains:
        domains_by_company.setdefault(domain["company_id"], []).append(domain)
    jobs_by_id = {row["id"]: row for row in rows}
    unavailable = set()

    for job_id, resolution in resolutions.items():
        job = jobs_by_id[job_id]
        candidate_id = resolution.get("selected_candidate_id")
        candidate = candidates_by_id.get(candidate_id)
        authority = resolution.get("authority")
        route_url = resolution.get("selected_application_url")
        latest_rows = latest_by_job.get(job_id, [])
        if (candidate is None or candidate["job_id"] != job_id
                or candidate["posting_id"] != resolution.get("selected_posting_id")
                or resolution.get("route_review_required") is not False
                or not isinstance(route_url, str) or not route_url
                or len(routes_by_job.get(job_id, [])) != 1
                or routes_by_job[job_id][0] != route_url
                or len(latest_rows) < 1
                or latest_rows[0]["candidate_id"] != candidate_id
                or (len(latest_rows) > 1
                    and latest_rows[1]["observed_at"] == latest_rows[0]["observed_at"])):
            continue
        if (candidate["application_url"] != route_url
                or candidate["requested_url"] != route_url
                or candidate["final_url"] != route_url
                or candidate["result"] != "INACCURATE"
                or candidate["response_status"] not in {404, 410}):
            continue
        candidate_observed = _parse_aware(candidate["candidate_observed_at"])
        link_observed = _parse_aware(candidate["link_observed_at"])
        if (candidate_observed is None or link_observed is None
                or not 0 <= (candidate_observed - link_observed).total_seconds() <= 300):
            continue

        normalized = candidate["normalized"]
        attrs = normalized.get("attributes") if isinstance(normalized, Mapping) else None
        source_matches = (
            isinstance(attrs, Mapping)
            and attrs.get("source_endpoint") == candidate["source_endpoint"]
            and attrs.get("provider") == candidate["source_provider"]
            and attrs.get("tenant") == candidate["source_tenant"]
            and candidate["source_company_id"] == job.get("company_id")
            and candidate["source_enabled"] is True
        )
        if not source_matches:
            continue

        independently_verified = False
        if authority == "VERIFIED_EMPLOYER" and candidate["first_party_observed"] is True:
            source_domain = normalize_domain(candidate["source_endpoint"])
            independently_verified = bool(source_domain and not is_aggregator_domain(source_domain) and any(
                proof["domain"] == source_domain and proof["verified"] is True
                and proof["verification_method"] in VERIFIED_METHODS and proof["evidence"]
                for proof in domains_by_company.get(job.get("company_id"), [])
            ))
        elif authority == "VERIFIED_ATS":
            tenant = candidate["source_tenant"]
            exact_greenhouse_endpoint = (
                candidate["source_provider"] == "greenhouse"
                and candidate["source_endpoint"] == f"https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs"
                and candidate["source_company_id"] == identity("greenhouse", tenant)
                and candidate["collector_provider"] == "greenhouse"
                and candidate["collector_tenant"] == tenant
                and candidate["collector_enabled"] is True
                and candidate["ats_company_id"] == job.get("company_id")
                and candidate["ats_provider"] == "greenhouse"
                and candidate["ats_tenant"] == tenant
            )
            independently_verified = exact_greenhouse_endpoint
        if independently_verified:
            unavailable.add(job_id)
    return unavailable


def _salary_status(components: Any):
    if not isinstance(components, Mapping):
        return None
    factors = components.get("fit_factors")
    if not isinstance(factors, list):
        return None
    matches = [row for row in factors if isinstance(row, Mapping) and row.get("id") == "salary"]
    if len(matches) != 1:
        return None
    return matches[0].get("status")


def _fit_factor_status(components: Any, factor_id: str):
    if not isinstance(components, Mapping):
        return None
    factors = components.get("fit_factors")
    if not isinstance(factors, list):
        return None
    matches = [row for row in factors if isinstance(row, Mapping) and row.get("id") == factor_id]
    if len(matches) != 1:
        return None
    status = matches[0].get("status")
    return status if status in {"ALIGNS", "NO_DIRECT_MATCH"} else None


def _latest_source_freshness(values: list[Any]):
    # Rows are sorted newest-first by their persisted fetch timestamp. Leave a
    # malformed explicit value for the scorer to report as UNKNOWN.
    return values[0] if values else None


def _bounded_posting_dates(attributes: Mapping[str, Any]) -> dict[str, str | None]:
    """Expose only normalized, timezone-aware persisted posting dates."""
    fields = {
        "posted_at": "reported_posted_at",
        "updated_at": "updated_at",
        "first_seen_at": "first_seen_at",
    }
    result: dict[str, str | None] = {}
    for output, source in fields.items():
        value = attributes.get(source)
        if not isinstance(value, str) or not value or len(value) > 64:
            result[output] = None
            continue
        text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            result[output] = None
            continue
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            result[output] = None
            continue
        try:
            result[output] = parsed.astimezone(timezone.utc).isoformat()
        except (OverflowError, ValueError):
            # Legal ISO offsets at datetime's year boundaries can fall outside
            # Python's representable UTC range. Keep malformed/out-of-domain
            # persisted values unknown instead of failing the mounted response.
            result[output] = None
    return result


def _signals(job: Mapping[str, Any], match: Mapping[str, Any],
             posting_times: list[Any], job_id: str,
             applied_preferences: list[Mapping[str, Any]] | None = None,
             company_preferences: Mapping[str, str] | None = None,
             posting_dates: Mapping[str, str | None] | None = None,
             unavailable_route_jobs: set[str] | None = None) -> dict[str, Any]:
    signals: dict[str, Any] = {"match_score": match.get("score")}
    attributes = job.get("attributes")
    if not isinstance(attributes, Mapping):
        attributes = {}

    bounded_dates = posting_dates if posting_dates is not None else _bounded_posting_dates(attributes)
    if "reported_posted_at" in attributes:
        # Keep malformed and unrepresentable values out of the scorer. Its
        # existing timestamp parser intentionally treats them as unknown, and
        # very large UTC offsets at year boundaries can otherwise overflow.
        signals["posted_at"] = bounded_dates.get("posted_at")
    if "updated_at" in attributes:
        signals["updated_at"] = bounded_dates.get("updated_at")
    if job_id in (unavailable_route_jobs or set()):
        signals["application_route_state"] = "UNAVAILABLE"
    salary_status = _salary_status(match.get("components"))
    if salary_status is not None:
        signals["salary_status"] = salary_status
    work_arrangement_status = _fit_factor_status(match.get("components"), "work_arrangement")
    if work_arrangement_status is not None:
        signals["work_arrangement_status"] = work_arrangement_status
    company_id = job.get("company_id")
    explicit_company_status = (company_preferences or {}).get(company_id)
    if explicit_company_status in {"BLACKLISTED", "PREFERRED", "NEUTRAL"}:
        signals["company_preference"] = {
            "BLACKLISTED": "DISFAVORED",
            "PREFERRED": "PREFERRED",
            "NEUTRAL": "NEUTRAL",
        }[explicit_company_status]
    else:
        company_feedback = [
            item for item in (applied_preferences or [])
            if item.get("dimension") == "company"
            and item.get("company_id") == company_id
            and item.get("category") in {"GOOD_MATCH", "BAD_COMPANY"}
        ]
        if company_feedback:
            latest_company_feedback = max(
                company_feedback,
                key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")),
            )
            signals["company_preference"] = (
                "PREFERRED" if latest_company_feedback["category"] == "GOOD_MATCH" else "DISFAVORED"
            )
    level = attributes.get("experience_level")
    seniority_feedback = [
        item for item in (applied_preferences or [])
        if item.get("dimension") == "seniority"
    ]
    if isinstance(level, str) and level in EXPLICIT_EXPERIENCE_LEVELS and seniority_feedback:
        latest_seniority_feedback = max(
            seniority_feedback,
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")),
        )
        if (latest_seniority_feedback.get("category") == "TOO_SENIOR"
                and latest_seniority_feedback.get("seniority_level") == level):
            signals["seniority_status"] = "TOO_SENIOR"
            signals["seniority_level"] = level
    if "application_complexity" in attributes:
        signals["application_complexity"] = attributes["application_complexity"]
    if "expires_at" in attributes:
        signals["expires_at"] = attributes["expires_at"]

    if posting_times:
        signals["source_freshness_at"] = _latest_source_freshness(posting_times)

    # Classify only structured, entity-bound evidence already stored with the job.
    # Job prose, domains, source names, and ATS identities are never interpreted.
    if "recruiter_classification_evidence" in attributes:
        classification = classify_recruiter(
            attributes["recruiter_classification_evidence"],
            expected_job_id=job_id,
            expected_company_id=job.get("company_id"),
        )
        signals["direct_employer_availability"] = classification["classification"]
    return signals


def rank_jobs_by_application_priority(store, profile_id: str, jobs: list[dict[str, Any]], *,
                                       now: datetime | None = None) -> list[dict[str, Any]]:
    """Return a bounded search result ordered by explainable advisory priority.

    This adds display-only priority values to the supplied result rows. It never
    changes persisted match scores, saved-search filters, or application state.
    """
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise ValueError("APPLICATION_PRIORITY_PROFILE_REQUIRED")
    if not isinstance(jobs, list) or any(not isinstance(row, dict) for row in jobs):
        raise ValueError("APPLICATION_PRIORITY_JOBS_INVALID")
    applied = list_feedback_preferences(store, profile_id)["items"]
    from services.matching.company_preferences import list_company_preferences
    company_preferences = {
        item["company_id"]: item["status"]
        for item in list_company_preferences(store, profile_id)
    }
    job_ids = [row.get("id") for row in jobs]
    if any(not isinstance(job_id, str) or not job_id for job_id in job_ids):
        raise ValueError("APPLICATION_PRIORITY_JOBS_INVALID")
    posting_times: dict[str, list[Any]] = {job_id: [] for job_id in job_ids}
    if job_ids:
        with store.engine.connect() as connection:
            observed = connection.execute(select(
                m.postings.c.job_id, m.postings.c.fetched_at,
            ).where(m.postings.c.job_id.in_(job_ids)).order_by(
                m.postings.c.job_id, m.postings.c.fetched_at.desc(), m.postings.c.id,
            )).all()
        for job_id, fetched_at in observed:
            posting_times[job_id].append(fetched_at)

    from services.discovery.application_priority import explain_application_priority

    observed_now = now or datetime.now(timezone.utc)
    unavailable_route_jobs = _qualified_unavailable_application_routes(store, jobs)
    for row in jobs:
        attributes = row.get("attributes")
        attributes = attributes if isinstance(attributes, Mapping) else {}
        posting_dates = _bounded_posting_dates(attributes)
        row["posting_dates"] = posting_dates
        lifecycle = attributes.get("lifecycle")
        lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
        lifecycle_status = str(attributes.get("status", "UNKNOWN")).upper()
        lifecycle_authority = lifecycle.get("authority")
        recognized_authority = (
            lifecycle_authority
            if isinstance(lifecycle_authority, str)
            and lifecycle_authority in {"DIRECT_EMPLOYER", "VERIFIED_ATS", "VERIFIED_EMPLOYER"}
            else None
        )
        authoritative = (lifecycle_status in {"ACTIVE", "POSSIBLY_ACTIVE", "REMOVED", "EXPIRED", "FILLED", "CLOSED"}
                         and recognized_authority is not None)
        row["application_priority_lifecycle_evidence"] = (
            f"Authoritative {lifecycle_status} lifecycle status ({recognized_authority})"
            if authoritative else "Lifecycle status UNKNOWN for ordering: authoritative structured evidence unavailable."
        )
        row["application_priority_closed"] = authoritative and lifecycle_status in {"REMOVED", "EXPIRED", "FILLED", "CLOSED"}
        match = {"score": row.get("match_score"), "components": row.get("match_components")}
        result = explain_application_priority(
            _signals(row, match, posting_times[row["id"]], row["id"], applied,
                     company_preferences, posting_dates, unavailable_route_jobs),
            now=observed_now,
            applied_preferences=applied,
        )
        score = result["priority_score"]
        row["application_priority_score"] = score
        row["application_priority_band"] = result["priority_band"]

    def order(row):
        score = row["application_priority_score"]
        match_score = row.get("match_score")
        return (
            row["application_priority_closed"],
            score is None,
            -(score if score is not None else 0.0),
            match_score is None,
            -(match_score if isinstance(match_score, (int, float)) else 0.0),
            str(row.get("title") or "").casefold(),
            row["id"],
        )

    return sorted(jobs, key=order)


def _number(value: Any, *, nullable=False) -> bool:
    if nullable and value is None:
        return True
    return type(value) in (int, float) and isfinite(value) and 0 <= value <= 100


def _normalize_result(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("priority result must be an object")
    score = value.get("priority_score")
    band = value.get("priority_band")
    coverage = value.get("coverage_percent")
    factors = value.get("factors")
    unknowns = value.get("unknowns")
    if (not _number(score, nullable=True)
            or band not in _PRIORITY_BANDS
            or not _number(coverage)
            or not isinstance(factors, list) or len(factors) > 32
            or not isinstance(unknowns, list) or len(unknowns) > 32):
        raise ValueError("priority result summary is invalid")

    normalized_factors = []
    seen = set()
    for factor in factors:
        if (not isinstance(factor, Mapping) or set(factor) != _FACTOR_FIELDS
                or not isinstance(factor.get("key"), str) or not factor["key"].strip()
                or len(factor["key"]) > 100 or factor["key"] in seen
                or not isinstance(factor.get("label"), str) or not factor["label"].strip()
                or len(factor["label"]) > 200
                or factor.get("status") not in {"KNOWN", "UNKNOWN"}
                or not isinstance(factor.get("explanation"), str)
                or not factor["explanation"].strip() or len(factor["explanation"]) > 2000
                or not isinstance(factor.get("source"), str)
                or not factor["source"].strip() or len(factor["source"]) > 200):
            raise ValueError("priority factor is invalid")
        row_score, contribution = factor["score"], factor["contribution"]
        if factor["status"] == "UNKNOWN":
            if row_score is not None or contribution is not None:
                raise ValueError("unknown factor cannot claim a score or contribution")
        elif not _number(row_score) or not _number(contribution):
            raise ValueError("known factor needs a finite score and contribution")
        normalized_factors.append({key: factor[key] for key in _FACTOR_FIELDS})
        seen.add(factor["key"])

    expected_unknowns = [row["key"] for row in normalized_factors if row["status"] == "UNKNOWN"]
    if unknowns != expected_unknowns:
        raise ValueError("priority unknown list does not match its factors")
    if value.get("advisory") is not True or value.get("affects_match_score") is not False:
        raise ValueError("priority result must remain advisory and score-independent")
    if (score is None) != (band == "UNKNOWN"):
        raise ValueError("priority score and band disagree")
    return {
        "priority_score": float(score) if score is not None else None,
        "priority_band": band,
        "coverage_percent": coverage,
        "factors": normalized_factors,
        "unknowns": list(unknowns),
        "advisory": True,
        "affects_match_score": False,
    }


def create_application_priority_router(
        store, *, now_provider: Callable[[], datetime] | None = None,
        explainer: Callable[..., Mapping[str, Any]] | None = None) -> APIRouter:
    """Expose deterministic priority context without writes or eligibility actions."""
    router = APIRouter()
    run_explainer = explainer
    if run_explainer is None:
        from services.discovery.application_priority import explain_application_priority

        run_explainer = explain_application_priority
    clock = now_provider or (lambda: datetime.now(timezone.utc))

    @router.get("/profiles/{profile_id}/jobs/{job_id}/application-priority")
    def application_priority(profile_id: str, job_id: str):
        profile = _profile(store, profile_id)
        job, match, posting_times = _load_job_match(
            store, profile_id, profile["version"], job_id,
        )
        match_score = match.get("score")
        if not _number(match_score):
            from apps.api.matching_explanations import _has_confirmed_zero_denominator_coverage

            if not _has_confirmed_zero_denominator_coverage(match, job, profile):
                _error(409, "APPLICATION_PRIORITY_STALE_CONTEXT")
        try:
            reviewed = list_feedback_preferences(store, profile_id)["items"]
            from services.matching.company_preferences import list_company_preferences
            company_preferences = {
                item["company_id"]: item["status"]
                for item in list_company_preferences(store, profile_id)
            }
            attributes = job.get("attributes")
            if not isinstance(attributes, Mapping):
                attributes = {}
            posting_dates = _bounded_posting_dates(attributes)
            unavailable_route_jobs = _qualified_unavailable_application_routes(store, [job])
            signals = _signals(job, match, posting_times, job_id, reviewed,
                               company_preferences, posting_dates, unavailable_route_jobs)
            priority = _normalize_result(run_explainer(
                signals, now=clock(), applied_preferences=reviewed,
            ))
        except (TypeError, ValueError):
            _error(502, "APPLICATION_PRIORITY_RESULT_INVALID")
        return {
            "profile_id": profile_id,
            "job_id": job_id,
            "match_score": float(match_score) if _number(match_score) else None,
            "posting_dates": posting_dates,
            **priority,
        }

    return router
