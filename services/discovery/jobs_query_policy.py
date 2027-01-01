"""Resolve the effective Jobs view before a caller applies its result limit."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from itertools import islice
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from packages.persistence import models as m
from services.discovery.search_profiles import (
    CLEARANCE_LEVELS, EDUCATION_REQUIREMENTS, _clean_job_filters, parse_utc_date_bound,
)
from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.company_preferences import list_company_preferences
from services.tracking.applications import PIPELINE_STATUSES
from services.tracking.jobs import list_job_tracking


class JobsMembershipQuery(BaseModel):
    """The Jobs request fields that affect membership, excluding scope and pagination."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    q: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=200)
    company: str = Field(default="", max_length=200)
    location: str = Field(default="", max_length=200)
    remote_type: str | None = Field(default=None, max_length=32)
    provider: Literal["mock-ats", "greenhouse", "lever", "recruitee", "workable",
                      "smartrecruiters"] | None = None
    ats_provider: Literal["mock-ats", "greenhouse", "lever", "recruitee", "workable",
                          "smartrecruiters"] | None = None
    salary_min: float | None = Field(default=None, ge=0, le=100000000)
    salary_max: float | None = Field(default=None, ge=0, le=100000000)
    salary_period: Literal["HOUR", "YEAR"] = "YEAR"
    salary_known_only: bool = False
    salary_unknown_allowed: bool | None = None
    min_match_score: int | None = Field(default=None, ge=0, le=100)
    experience_level: Literal["INTERNSHIP", "ENTRY", "JUNIOR", "ASSOCIATE", "MID", "SENIOR",
                              "LEAD", "MANAGER", "DIRECTOR", "EXECUTIVE", "UNKNOWN"] | None = None
    employment_type: Literal["FULL_TIME", "PART_TIME", "CONTRACT", "CONTRACT_TO_HIRE",
                             "TEMPORARY", "INTERNSHIP", "OTHER", "UNKNOWN"] | None = None
    skill: str | None = Field(default=None, max_length=100)
    education_requirement: str | None = Field(default=None, max_length=64)
    clearance_level: str | None = Field(default=None, max_length=32)
    job_source_id: str | None = Field(default=None, max_length=128)
    application_link_status: Literal["", "AVAILABLE", "UNAVAILABLE"] | None = None
    application_pipeline_status: str | None = Field(default=None, max_length=32)
    application_capability: Literal["", "FIXTURE_ONLY", "UNSUPPORTED", "REVIEW_REQUIRED", "UNKNOWN"] | None = None
    posted_within_days: int | None = Field(default=None, ge=1, le=30)
    date_window: Literal["ANY", "LAST_HOUR", "TODAY", "LAST_24_HOURS", "LAST_3_DAYS",
                         "LAST_7_DAYS", "LAST_30_DAYS", "CUSTOM"] | None = None
    date_start: str | None = Field(default=None, max_length=64)
    date_end: str | None = Field(default=None, max_length=64)
    override_saved_match_score: bool = False
    override_saved_job_filters: bool = False
    include_dismissed: bool | None = None
    include_blacklisted: bool | None = None


class JobsMembershipContext(BaseModel):
    """Apply temporary Jobs query preferences to the current, owned saved search."""

    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=2, le=2)
    profile_id: str = Field(min_length=1, max_length=128)
    search_profile_id: str = Field(min_length=1, max_length=128)
    query: JobsMembershipQuery

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: JobsMembershipQuery) -> JobsMembershipQuery:
        if any(item is None for item in value.model_dump(exclude_unset=True).values()):
            raise ValueError("Omit unused Jobs query fields")
        return value


def resolve_jobs_membership(store, profile_id, criteria, query: JobsMembershipQuery, *, connection=None, at=None):
    """Normalize a typed Jobs query and apply the shared saved-view policy."""
    overrides = query.model_dump(exclude_unset=True)
    date_overrides = {key: overrides.pop(key) for key in
                      ("date_window", "date_start", "date_end", "posted_within_days") if key in overrides}
    days = query.posted_within_days
    explicit_window = any(key in date_overrides for key in ("date_window", "date_start", "date_end"))
    if days is not None and days not in {1, 3, 7, 14, 30}:
        raise ValueError("Posted-within window must be 1, 3, 7, 14, or 30 days")
    if explicit_window and days is not None:
        raise ValueError("Canonical date windows cannot be combined with posted_within_days")
    if query.date_window == "CUSTOM":
        start, end = parse_utc_date_bound(query.date_start), parse_utc_date_bound(query.date_end)
        if start is None or end is None or start > end:
            raise ValueError("Custom date filtering requires ordered ISO-8601 UTC bounds")
    elif query.date_start is not None or query.date_end is not None:
        raise ValueError("Custom date bounds require date_window=CUSTOM")
    if "skill" in overrides:
        skill = overrides.pop("skill")
        skill_id = canonical_skill_id(skill) if skill else None
        if skill and skill_id is None:
            raise ValueError("Skill is not in the supported taxonomy")
        overrides["skill_id"] = skill_id
    for field, allowed, description in (
        ("education_requirement", EDUCATION_REQUIREMENTS, "Education requirement"),
        ("clearance_level", CLEARANCE_LEVELS, "Clearance requirement"),
    ):
        if field in overrides:
            value = overrides[field].strip().upper()
            if value not in allowed:
                raise ValueError(f"{description} is not supported")
            overrides[field] = value
    if "job_source_id" in overrides:
        overrides["job_source_id"] = overrides["job_source_id"].strip() or None
    if (query.application_pipeline_status is not None
            and query.application_pipeline_status not in {"", *PIPELINE_STATUSES, "NOT_TRACKED"}):
        raise ValueError("Application pipeline status is not supported")

    replace_saved_facets = overrides.pop("override_saved_job_filters", False)
    override_saved_score = overrides.pop("override_saved_match_score", False)
    options, _ = resolve_jobs_query(
        store, profile_id, criteria, overrides=overrides, date_overrides=date_overrides,
        replace_saved_facets=replace_saved_facets, override_saved_score=override_saved_score,
        connection=connection, at=at,
    )
    if options["application_pipeline_status"] is not None and not profile_id:
        raise ValueError("Application pipeline filtering requires a career profile")
    minimum, maximum = options["salary_min"], options["salary_max"]
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("Minimum USD salary cannot exceed maximum for the selected pay period")
    if options["salary_known_only"] and options["salary_unknown_allowed"]:
        raise ValueError("Known-only salary and unknown-allowed salary are mutually exclusive")
    return options


def without_jobs_posting_window(options):
    """Remove only the date predicate for a bounded stale-view diagnostic."""
    if options["posted_after"] is None and options["posted_before"] is None:
        return None
    criteria = options["search_criteria"]
    if criteria is not None:
        criteria = {**criteria, "date_window": "ANY", "date_start": None, "date_end": None}
    return {**options, "posted_after": None, "posted_before": None, "search_criteria": criteria}


_TEXT_FILTERS = ("q", "title", "company", "location")
_OPTIONAL_FILTERS = (
    "remote_type", "provider", "experience_level", "employment_type", "education_requirement",
    "clearance_level", "job_source_id", "ats_provider", "application_link_status",
    "application_pipeline_status", "application_capability",
)
_WINDOWS = {
    "LAST_HOUR": timedelta(hours=1),
    "LAST_24_HOURS": timedelta(days=1),
    "LAST_3_DAYS": timedelta(days=3),
    "LAST_7_DAYS": timedelta(days=7),
    "LAST_30_DAYS": timedelta(days=30),
}


def _date_bounds(criteria, date_overrides, legacy_days, at):
    window = date_overrides.get("date_window", criteria.get("date_window", "ANY"))
    if date_overrides.get("posted_within_days") is not None:
        return at - timedelta(days=date_overrides["posted_within_days"]), at
    if window == "CUSTOM":
        source = date_overrides if date_overrides else criteria
        return parse_utc_date_bound(source.get("date_start")), parse_utc_date_bound(source.get("date_end"))
    if window == "TODAY":
        return at.replace(hour=0, minute=0, second=0, microsecond=0), at
    if window in _WINDOWS:
        return at - _WINDOWS[window], at
    if legacy_days and not date_overrides:
        return at - timedelta(days=int(legacy_days)), at
    return None, None


def resolve_jobs_query(store, profile_id: str | None, criteria: dict | None, *, overrides=None, date_overrides=None,
                       replace_saved_facets=False, override_saved_score=False, advisory=False,
                       connection=None, at=None):
    """Return Store options and the effective saved score floor for one owned view."""
    if criteria is not None and not isinstance(criteria, dict):
        raise ValueError("Saved search criteria must be an object")
    at = at if at is not None else datetime.now(timezone.utc)
    overrides = overrides or {}
    date_overrides = date_overrides or {}
    saved = _clean_job_filters((criteria or {}).get("job_filters"))
    basis = (saved.get("arrangement_basis", "STORED") if saved is not None
             else "EVALUATED" if criteria is not None else "STORED")
    filters = {} if replace_saved_facets else (saved or {})
    options = {key: filters.get(key, "") for key in _TEXT_FILTERS}
    options.update({key: filters.get(key) or None for key in _OPTIONAL_FILTERS})
    for key in ("salary_min", "salary_max"):
        options[key] = float(filters[key]) if filters.get(key) else None
    options["salary_period"] = filters.get("salary_period", "YEAR")
    if ("salary_period" in overrides
            and overrides["salary_period"] != options["salary_period"]):
        for key in ("salary_min", "salary_max"):
            if key not in overrides:
                options[key] = None
    salary_policy = filters.get("salary_policy", "DEFAULT")
    explicit_salary_policy = "salary_known_only" in overrides or "salary_unknown_allowed" in overrides
    options["salary_known_only"] = not explicit_salary_policy and salary_policy == "KNOWN_ONLY"
    options["salary_unknown_allowed"] = True if not explicit_salary_policy and salary_policy == "ALLOW_UNKNOWN" else None
    options["skill_id"] = filters.get("skill") or None
    options.update(overrides)
    for key in _OPTIONAL_FILTERS:
        options[key] = options[key] or None
    if options["job_source_id"]:
        with store.engine.connect() if connection is None else nullcontext(connection) as source_connection:
            source = source_connection.scalar(select(m.job_sources.c.id).where(
                m.job_sources.c.id == options["job_source_id"],
            ))
        if source is None:
            raise ValueError("Job source is not configured")
    saved_minimum = filters.get("min_match_score")
    minimum = options.pop("min_match_score", None)
    if saved_minimum and not override_saved_score:
        minimum = max(minimum or 0, int(saved_minimum))
    if not advisory:
        options["min_match_score"] = minimum

    saved_visibility = saved or {}
    include_dismissed = options.pop("include_dismissed", saved_visibility.get("include_dismissed", False))
    include_blacklisted = options.pop("include_blacklisted", saved_visibility.get("include_blacklisted", False))
    if advisory:
        include_dismissed = include_blacklisted = False
    # The existing visibility readers only need engine.connect(). On an owned
    # snapshot, borrow that read connection without returning it to the pool.
    visibility_store = store if connection is None else SimpleNamespace(
        engine=SimpleNamespace(connect=lambda: nullcontext(connection)),
    )
    if profile_id and not include_blacklisted:
        preferences = list_company_preferences(visibility_store, profile_id)
        options["exclude_company_ids"] = [row["company_id"] for row in preferences
                                          if row["status"] == "BLACKLISTED"]
    if profile_id and not include_dismissed:
        def visible(rows):
            while batch := list(islice(rows, 100)):
                ids = [row["id"] for row in batch]
                tracking = list_job_tracking(visibility_store, profile_id, ids)
                for row in batch:
                    row["tracking"] = tracking[row["id"]]
                    if row["tracking"]["disposition"] not in ("HIDDEN", "NOT_INTERESTED"):
                        yield row
        options["row_filter"] = visible

    posted_after, posted_before = _date_bounds(criteria or {}, date_overrides, filters.get("posted_within_days"), at)
    semantic = criteria
    if semantic is not None and date_overrides:
        semantic = {**semantic, "date_window": "ANY", "date_start": None, "date_end": None}
    options.update(search_criteria=semantic, arrangement_basis=basis, search_at=at,
                   posted_after=posted_after, posted_before=posted_before,
                   exclude_closed=criteria is not None)
    return options, minimum
