"""Persistent data-driven search profiles for one local MJobs workspace."""
from decimal import Decimal, InvalidOperation
import re

from sqlalchemy import select

from packages.domain.automation import SavedSearchRule
from packages.persistence import models as m
from packages.persistence.store import now, upsert
from services.discovery.search_semantics import (
    DATE_WINDOWS, EMPLOYMENT_TYPES, EXPERIENCE_LEVELS, SALARY_PERIODS, US_STATES, parse_timestamp,
)
from services.discovery.search_locale_admission import validate_search_locale_filters
from services.discovery.skill_taxonomy import normalize_skill_list
from services.discovery.requirement_parsers import CLEARANCE_LEVELS, WORK_AUTHORIZATION_FLAGS
from services.discovery.negative_filters import NEGATIVE_CONDITIONS
from services.discovery.campaign_configuration import (
    build_campaign_configuration, editable_campaign_settings,
    normalize_campaign_settings,
)
from services.discovery.skill_taxonomy import canonical_skill_id
from services.tracking.applications import PIPELINE_STATUSES


REMOTE_PREFERENCES = {"ANY", "REQUIRED", "EXCLUDED"}
WORK_ARRANGEMENTS = {"REMOTE", "HYBRID", "ONSITE"}
EDUCATION_REQUIREMENTS = {
    "BACHELORS_OR_EQUIVALENT_EXPERIENCE", "BACHELORS_PREFERRED", "BACHELORS_REQUIRED",
    "DEGREE_PREFERRED", "NONE_SPECIFIED",
}
JOB_FILTERS = {"remote_type": {"", "REMOTE", "HYBRID", "ONSITE", "UNKNOWN"},
               "provider": {"", "mock-ats", "greenhouse", "lever", "recruitee", "workable",
                            "smartrecruiters"},
               "ats_provider": {"", "mock-ats", "greenhouse", "lever", "recruitee", "workable",
                                "smartrecruiters"},
               "application_link_status": {"", "AVAILABLE", "UNAVAILABLE"},
               "application_pipeline_status": {"", *PIPELINE_STATUSES, "NOT_TRACKED"},
               "application_capability": {"", "FIXTURE_ONLY", "UNSUPPORTED", "REVIEW_REQUIRED", "UNKNOWN"},
               "sort": {"score", "newest", "company", "title", "salary_high", "salary_low",
                        "application_priority"}}
UTC_DATE_BOUND = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|\+00:00)$"
)


def parse_utc_date_bound(value):
    """Parse an explicit ISO-8601 UTC search bound, rejecting ambiguous local/offset time."""
    if not isinstance(value, str) or not UTC_DATE_BOUND.fullmatch(value):
        return None
    return parse_timestamp(value)


def _clean_search_scheduler(value):
    return SavedSearchRule.from_mapping(value).as_dict()


def _locale_filter_scope(criteria):
    """Semantic projection of locale filters, ignoring case and list order."""
    def normalized(key):
        raw = criteria.get(key) if isinstance(criteria, dict) else None
        return frozenset(value.casefold() for value in raw
                         if isinstance(value, str)) if isinstance(raw, list) else frozenset()
    return normalized("countries"), normalized("remote_regions")


def _locale_admission_required(existing, criteria, source_ids, enabled):
    """Creates validate; updates only when sources, locale, or enablement change."""
    if existing is None:
        return True
    if enabled and not existing["enabled"]:
        return True
    if ({value for value in existing["source_ids"] or [] if isinstance(value, str)}
            != {value for value in source_ids or [] if isinstance(value, str)}):
        return True
    previous = existing["criteria"] if isinstance(existing["criteria"], dict) else {}
    return _locale_filter_scope(previous) != _locale_filter_scope(criteria)


def _clean_job_filters(value):
    if value is None:
        return None
    required = {"q", "remote_type", "provider", "sort"}
    optional = {"title", "company", "location", "salary_min", "salary_max", "salary_period", "salary_policy", "min_match_score",
                "experience_level", "posted_within_days", "employment_type", "skill", "education_requirement",
                "clearance_level", "ats_provider", "job_source_id", "application_link_status", "application_pipeline_status",
                "application_capability", "include_dismissed", "include_blacklisted", "arrangement_basis"}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
        raise ValueError("Saved Jobs filters must include q, remote_type, provider, and sort")
    query = value["q"]
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("Saved Jobs query must be text up to 200 characters")
    cleaned = {"q": query}
    if "arrangement_basis" in value:
        basis = value["arrangement_basis"]
        if basis not in ("STORED", "EVALUATED"):
            raise ValueError("Saved Jobs arrangement basis is invalid")
        cleaned["arrangement_basis"] = basis
    # These are Jobs viewing preferences, not discovery or application policy.
    # Preserve legacy readback shapes; an absent preference does not opt in.
    for key in ("include_dismissed", "include_blacklisted"):
        if key in value:
            if type(value[key]) is not bool:
                raise ValueError(f"Saved Jobs {key} must be boolean")
            cleaned[key] = value[key]
    for key in ("title", "company", "location"):
        item = value.get(key, "")
        if not isinstance(item, str) or len(item) > 200:
            raise ValueError(f"Saved Jobs {key} must be text up to 200 characters")
        cleaned[key] = item
    salary_values = {}
    for key in ("salary_min", "salary_max"):
        item = value.get(key, "")
        if not isinstance(item, str) or len(item) > 32:
            raise ValueError(f"Saved Jobs {key} must be a non-negative USD amount")
        item = item.strip()
        if item:
            try:
                amount = Decimal(item)
            except InvalidOperation:
                raise ValueError(f"Saved Jobs {key} must be a non-negative USD amount") from None
            if not amount.is_finite() or amount < 0 or amount > 100000000:
                raise ValueError(f"Saved Jobs {key} must be a non-negative USD amount")
            salary_values[key] = amount
        else:
            salary_values[key] = None
        cleaned[key] = item
    if salary_values["salary_min"] is not None and salary_values["salary_max"] is not None and salary_values["salary_min"] > salary_values["salary_max"]:
        raise ValueError("Saved Jobs minimum salary cannot exceed maximum salary")
    salary_period = value.get("salary_period", "YEAR")
    if not isinstance(salary_period, str) or salary_period not in {"HOUR", "YEAR"}:
        raise ValueError("Saved Jobs salary period must be HOUR or YEAR")
    salary_policy = value.get("salary_policy", "DEFAULT")
    if not isinstance(salary_policy, str) or salary_policy not in {"DEFAULT", "KNOWN_ONLY", "ALLOW_UNKNOWN"}:
        raise ValueError("Saved Jobs salary policy is invalid")
    # Legacy saved filters retain their exact readback shape; new controls opt in.
    if "salary_period" in value:
        cleaned["salary_period"] = salary_period
    if "salary_policy" in value:
        cleaned["salary_policy"] = salary_policy
    if "min_match_score" in value:
        item = value["min_match_score"]
        if not isinstance(item, str) or len(item) > 3:
            raise ValueError("Saved Jobs minimum match score must be a whole percent from 0 to 100")
        item = item.strip()
        if item and (not item.isascii() or not item.isdigit() or not 0 <= int(item) <= 100):
            raise ValueError("Saved Jobs minimum match score must be a whole percent from 0 to 100")
        cleaned["min_match_score"] = item
    experience_level = value.get("experience_level", "")
    if not isinstance(experience_level, str) or experience_level not in {"", *EXPERIENCE_LEVELS}:
        raise ValueError("Saved Jobs experience level is invalid")
    cleaned["experience_level"] = experience_level
    posted_within_days = value.get("posted_within_days", "")
    if not isinstance(posted_within_days, str) or posted_within_days not in {"", "1", "3", "7", "14", "30"}:
        raise ValueError("Saved Jobs posted-within window is invalid")
    cleaned["posted_within_days"] = posted_within_days
    employment_type = value.get("employment_type", "")
    if not isinstance(employment_type, str) or employment_type not in {"", *EMPLOYMENT_TYPES}:
        raise ValueError("Saved Jobs employment type is invalid")
    cleaned["employment_type"] = employment_type
    skill = value.get("skill", "")
    if not isinstance(skill, str) or len(skill) > 100:
        raise ValueError("Saved Jobs skill is invalid")
    canonical_skill = canonical_skill_id(skill) if skill else None
    if skill and canonical_skill is None:
        raise ValueError("Saved Jobs skill is not in the supported taxonomy")
    cleaned["skill"] = canonical_skill or ""
    education_requirement = value.get("education_requirement", "")
    if not isinstance(education_requirement, str) or len(education_requirement) > 64:
        raise ValueError("Saved Jobs education requirement is invalid")
    education_requirement = education_requirement.strip().upper()
    if education_requirement and education_requirement not in EDUCATION_REQUIREMENTS:
        raise ValueError("Saved Jobs education requirement is invalid")
    cleaned["education_requirement"] = education_requirement
    clearance_level = value.get("clearance_level", "")
    if not isinstance(clearance_level, str) or len(clearance_level) > 32:
        raise ValueError("Saved Jobs clearance requirement is invalid")
    clearance_level = clearance_level.strip().upper()
    if clearance_level and clearance_level not in CLEARANCE_LEVELS:
        raise ValueError("Saved Jobs clearance requirement is invalid")
    cleaned["clearance_level"] = clearance_level
    job_source_id = value.get("job_source_id", "")
    if not isinstance(job_source_id, str) or len(job_source_id) > 128:
        raise ValueError("Saved Jobs source is invalid")
    cleaned["job_source_id"] = job_source_id.strip()
    for key, allowed in JOB_FILTERS.items():
        if key in {"application_link_status", "application_pipeline_status", "application_capability"} and key not in value:
            continue
        item = value.get(key, "") if key in {
            "ats_provider", "application_link_status", "application_pipeline_status", "application_capability"
        } else value[key]
        if not isinstance(item, str) or item not in allowed:
            raise ValueError(f"Saved Jobs {key} is invalid")
        cleaned[key] = item
    return cleaned


def _clean_strings(values, *, limit=100, length=200):
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError("Search profile list is invalid or too large")
    cleaned = []
    seen = set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > length:
            raise ValueError("Search profile list contains an invalid value")
        item = value.strip()
        folded = item.casefold()
        if folded not in seen:
            cleaned.append(item)
            seen.add(folded)
    return cleaned


def _clean_aliases(value):
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 100:
        raise ValueError("Technology aliases must be an object with at most 100 entries")
    result = {}
    for canonical, aliases in value.items():
        if not isinstance(canonical, str) or not canonical.strip() or len(canonical.strip()) > 100:
            raise ValueError("Technology alias canonical name is invalid")
        result[canonical.strip()] = _clean_strings(aliases, limit=30, length=100)
    return result


def _bounded_float(value, low, high, label):
    if value is None:
        return None
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{label} is invalid")
    return float(value)


def save_search_profile(store, data):
    for key in ("id", "profile_id", "name"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError("Search profile identity, owner, and name are required")
    if len(data["id"]) > 128 or len(data["profile_id"]) > 128 or len(data["name"].strip()) > 200:
        raise ValueError("Search profile identity or name is too long")
    if type(data.get("enabled", True)) is not bool:
        raise ValueError("Search profile enabled must be boolean")
    job_filters = _clean_job_filters(data.get("job_filters"))

    remote = data.get("remote", "ANY")
    if remote not in REMOTE_PREFERENCES:
        raise ValueError("Search profile remote preference is invalid")
    employment = _clean_strings(data.get("employment_types", []), limit=20, length=32)
    if any(value not in EMPLOYMENT_TYPES for value in employment):
        raise ValueError("Search profile employment type is invalid")
    arrangements = _clean_strings(data.get("work_arrangements", []), limit=3, length=16)
    if any(value not in WORK_ARRANGEMENTS for value in arrangements):
        raise ValueError("Search profile work arrangement is invalid")
    experience = _clean_strings(data.get("experience_levels", []), limit=20, length=32)
    if any(value not in EXPERIENCE_LEVELS for value in experience):
        raise ValueError("Search profile experience level is invalid")
    salary_period = data.get("salary_period")
    if salary_period is not None and salary_period not in SALARY_PERIODS - {"UNKNOWN"}:
        raise ValueError("Search profile salary period is invalid")
    salary_min = _bounded_float(data.get("salary_min"), 0, 100000000, "Minimum salary")
    salary_max = _bounded_float(data.get("salary_max"), 0, 100000000, "Maximum salary")
    if salary_min is not None and salary_max is not None and salary_min > salary_max:
        raise ValueError("Minimum salary cannot exceed maximum salary")
    if (salary_min is not None or salary_max is not None) and salary_period is None:
        raise ValueError("Salary filtering requires HOUR or YEAR period")
    if type(data.get("salary_known_only", False)) is not bool or type(data.get("salary_unknown_allowed", True)) is not bool:
        raise ValueError("Salary known/unknown policy must be boolean")
    date_window = data.get("date_window", "ANY")
    if date_window not in DATE_WINDOWS:
        raise ValueError("Search profile date window is invalid")
    date_start, date_end = data.get("date_start"), data.get("date_end")
    clearance_levels = _clean_strings(data.get("clearance_levels", []), limit=10, length=32)
    if any(value not in CLEARANCE_LEVELS for value in clearance_levels):
        raise ValueError("Search profile clearance level is invalid")
    if type(data.get("exclude_clearance_required", False)) is not bool:
        raise ValueError("Clearance exclusion policy must be boolean")
    excluded_auth = _clean_strings(data.get("excluded_work_authorization_flags", []), limit=20, length=64)
    if any(value not in WORK_AUTHORIZATION_FLAGS for value in excluded_auth):
        raise ValueError("Search profile work authorization flag is invalid")
    excluded_conditions = _clean_strings(data.get("excluded_conditions", []), limit=20, length=64)
    if any(value not in NEGATIVE_CONDITIONS for value in excluded_conditions):
        raise ValueError("Search profile negative condition is invalid")
    max_travel_percent = _bounded_float(data.get("max_travel_percent"), 0, 100, "Maximum travel percent")
    if date_window == "CUSTOM":
        start, end = parse_utc_date_bound(date_start), parse_utc_date_bound(date_end)
        if start is None or end is None or start > end:
            raise ValueError("Custom date filtering requires an ordered ISO start/end")
        date_start, date_end = start.isoformat(), end.isoformat()
    elif date_start is not None or date_end is not None:
        raise ValueError("Custom date bounds require date_window=CUSTOM")

    new_criteria = {
        "include_titles": _clean_strings(data.get("include_titles", [])),
        "exclude_titles": _clean_strings(data.get("exclude_titles", [])),
        "required_keywords": _clean_strings(data.get("required_keywords", [])),
        "optional_keywords": _clean_strings(data.get("optional_keywords", [])),
        "excluded_keywords": _clean_strings(data.get("excluded_keywords", [])),
        "exact_phrases": _clean_strings(data.get("exact_phrases", [])),
        "technology_aliases": _clean_aliases(data.get("technology_aliases", {})),
        "required_skills": normalize_skill_list(data.get("required_skills", [])),
        "optional_skills": normalize_skill_list(data.get("optional_skills", [])),
        "excluded_skills": normalize_skill_list(data.get("excluded_skills", [])),
        "company_include": _clean_strings(data.get("company_include", [])),
        "company_exclude": _clean_strings(data.get("company_exclude", [])),
        "remote": remote,
        "work_arrangements": arrangements,
        "countries": _clean_strings(data.get("countries", []), limit=50, length=100),
        "states": _clean_strings(data.get("states", []), limit=100, length=100),
        "cities": _clean_strings(data.get("cities", []), limit=100, length=200),
        "remote_regions": _clean_strings(data.get("remote_regions", []), limit=100, length=100),
        "employment_types": employment,
        "experience_levels": experience,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_period": salary_period,
        "salary_known_only": data.get("salary_known_only", False),
        "salary_unknown_allowed": data.get("salary_unknown_allowed", True),
        "date_window": date_window,
        "date_start": date_start,
        "date_end": date_end,
        "clearance_levels": clearance_levels,
        "exclude_clearance_required": data.get("exclude_clearance_required", False),
        "excluded_work_authorization_flags": excluded_auth,
        "excluded_conditions": excluded_conditions,
        "max_travel_percent": max_travel_percent,
        "radius_miles": _bounded_float(data.get("radius_miles"), 1, 10000, "Search radius"),
        "radius_latitude": _bounded_float(data.get("radius_latitude"), -90, 90, "Search latitude"),
        "radius_longitude": _bounded_float(data.get("radius_longitude"), -180, 180, "Search longitude"),
    }
    if job_filters is not None:
        new_criteria["job_filters"] = job_filters
    if "remote_residence_state" in data:
        state = data["remote_residence_state"]
        if state is not None and (not isinstance(state, str) or state.upper() not in US_STATES):
            raise ValueError("Remote residence must be a U.S. state postal code")
        new_criteria["remote_residence_state"] = state.upper() if state is not None else None
    radius_values = (new_criteria["radius_miles"], new_criteria["radius_latitude"], new_criteria["radius_longitude"])
    if any(value is not None for value in radius_values) and any(value is None for value in radius_values):
        raise ValueError("Radius filtering requires miles, latitude, and longitude together")

    source_ids = (
        _clean_strings(data["source_ids"], limit=100, length=128)
        if "source_ids" in data else None
    )
    enabled = data.get("enabled")
    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == data["profile_id"]).with_for_update()).one()
        deleted = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == data["id"],
            m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED").limit(1)).first()
        if deleted:
            raise ValueError("Deleted search profile IDs cannot be reused")
        if source_ids:
            existing_sources = set(connection.execute(
                select(m.job_sources.c.id).where(m.job_sources.c.id.in_(source_ids))).scalars())
            if existing_sources != set(source_ids):
                raise ValueError("Search profile references an unknown source")
        existing = connection.execute(select(m.search_profiles).where(
            m.search_profiles.c.id == data["id"])).mappings().one_or_none()
        if existing and existing["profile_id"] != data["profile_id"]:
            raise ValueError("Search profile belongs to a different career profile")
        previous_scheduler = existing["criteria"].get("scheduler") if existing else None
        scheduler = (
            _clean_search_scheduler(data["scheduler"])
            if "scheduler" in data else (
                _clean_search_scheduler(previous_scheduler) if previous_scheduler is not None else None
            )
        )
        if existing:
            # Partial updates preserve criteria not included in the request.
            criteria = dict(existing["criteria"])
            previous_campaign_configuration = criteria.get("campaign_configuration")
            if previous_campaign_configuration is not None:
                if (isinstance(previous_campaign_configuration, dict)
                        and "configuration_version" in previous_campaign_configuration):
                    previous_campaign_configuration = editable_campaign_settings(
                        previous_campaign_configuration,
                        criteria=criteria,
                        source_ids=existing["source_ids"],
                    )
                criteria["campaign_configuration"] = normalize_campaign_settings(
                    previous_campaign_configuration,
                )
            previous_filters = criteria.get("job_filters") or {}
            for key in new_criteria:
                if key in data:
                    criteria[key] = new_criteria[key]
            if "job_filters" in data:
                if job_filters is None:
                    criteria.pop("job_filters", None)
                else:
                    if "arrangement_basis" in previous_filters and "arrangement_basis" not in job_filters:
                        job_filters["arrangement_basis"] = previous_filters["arrangement_basis"]
                    criteria["job_filters"] = job_filters
        else:
            criteria = new_criteria
        if "campaign_configuration" in data:
            # This stays inside the existing JSON criteria column.  Omitted
            # campaign fields retain the previous configuration on partial
            # search edits; explicit null resets to the restrictive defaults.
            criteria["campaign_configuration"] = normalize_campaign_settings(
                data["campaign_configuration"],
            )
        if scheduler is not None:
            criteria["scheduler"] = scheduler
        if enabled is None:
            enabled = existing["enabled"] if existing else True
        # Partial updates must validate the state that will actually be saved,
        # including filters and enablement inherited from the locked profile.
        if criteria.get("job_filters") is not None and enabled:
            raise ValueError("Saved Jobs filters must be disabled for provider scheduling")
        if source_ids is None:
            source_ids = existing["source_ids"] if existing else []
        if "campaign_configuration" in criteria:
            criteria["campaign_configuration"] = build_campaign_configuration(
                criteria, source_ids,
            )
        if source_ids and _locale_admission_required(
                existing, criteria, source_ids, enabled):
            selected_sources = [
                dict(row) for row in connection.execute(
                    select(m.job_sources.c.id, m.job_sources.c.provider).where(
                        m.job_sources.c.id.in_(source_ids))).mappings()
            ]
            validate_search_locale_filters(criteria, selected_sources)
        created_at = existing["created_at"] if existing else timestamp
        changed = existing is not None and any((
            existing["profile_id"] != data["profile_id"],
            existing["name"] != data["name"].strip(),
            existing["enabled"] != enabled,
            existing["criteria"] != criteria,
            existing["source_ids"] != source_ids,
        ))
        upsert(connection, m.search_profiles, {
            "id": data["id"],
            "profile_id": data["profile_id"],
            "name": data["name"].strip(),
            "enabled": enabled,
            "criteria": criteria,
            "source_ids": source_ids,
            "created_at": created_at,
            "updated_at": timestamp,
        }, replace=True)
        store._audit(connection, data["id"], "SEARCH_PROFILE_SAVED", {
            "profile_id": data["profile_id"],
            "enabled": enabled,
            "source_count": len(source_ids),
        })
        if changed:
            for profile_id in sorted({existing["profile_id"], data["profile_id"]}):
                store._audit(connection, profile_id, "SETTING_CHANGED", {})
    return data["id"]


def list_search_profiles(store, profile_id=None):
    with store.engine.connect() as connection:
        statement = select(m.search_profiles)
        if profile_id:
            statement = statement.where(m.search_profiles.c.profile_id == profile_id)
        return [dict(row) for row in connection.execute(
            statement.order_by(m.search_profiles.c.name, m.search_profiles.c.id)).mappings()]


def get_search_profile(store, search_profile_id):
    with store.engine.connect() as connection:
        return dict(connection.execute(select(m.search_profiles).where(
            m.search_profiles.c.id == search_profile_id)).mappings().one())


def _resume_search_profile_deletion(store, search_profile_id):
    """Retry any durable cancellation request left incomplete by a process restart."""
    from workers.operations import request_cancel

    with store.engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(select(m.operations).where(
            m.operations.c.kind == "DISCOVER",
            m.operations.c.state.in_(("QUEUED", "RUNNING")))).mappings()
                if isinstance(row["params"], dict)
                and row["params"].get("search_profile_id") == search_profile_id]
    for row in rows:
        if not row["cancel_requested"]:
            request_cancel(store, row["id"])
    with store.engine.begin() as connection:
        active = [row for row in connection.execute(select(m.operations.c.params).where(
            m.operations.c.kind == "DISCOVER",
            m.operations.c.state.in_(("QUEUED", "RUNNING")))).mappings()
                  if isinstance(row["params"], dict)
                  and row["params"].get("search_profile_id") == search_profile_id]
        if not active:
            completed = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == search_profile_id,
                m.audit.c.action == "SEARCH_PROFILE_DELETION_COMPLETED").limit(1)).first()
            if not completed:
                store._audit(connection, search_profile_id, "SEARCH_PROFILE_DELETION_COMPLETED", {})
    return not active


def resume_pending_search_profile_deletions(store):
    """Resume tombstoned saved-search cancellation during scheduler startup/ticks."""
    with store.engine.connect() as connection:
        requests = set(connection.execute(select(m.audit.c.entity_id).where(
            m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED")).scalars())
        completed = set(connection.execute(select(m.audit.c.entity_id).where(
            m.audit.c.action == "SEARCH_PROFILE_DELETION_COMPLETED")).scalars())
    return {search_id: _resume_search_profile_deletion(store, search_id)
            for search_id in sorted(requests - completed)}


def delete_search_profile(store, search_profile_id, profile_id):
    """Tombstone an owned saved search, then request cancellation of its DISCOVER work."""
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Saved-search edits and scheduler admission share this parent-row fence.
        owner = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        if owner is None:
            return {"deleted": False, "cancellation_pending": False}
        search = connection.execute(select(m.search_profiles).where(
            m.search_profiles.c.id == search_profile_id).with_for_update()).mappings().one_or_none()
        if search is None:
            request = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == search_profile_id,
                m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED").order_by(
                    m.audit.c.timestamp, m.audit.c.id).limit(1)).scalar_one_or_none()
            if not isinstance(request, dict) or request.get("profile_id") != profile_id:
                return {"deleted": False, "cancellation_pending": False}
        elif search["profile_id"] != profile_id:
            return {"deleted": False, "cancellation_pending": False}
        else:
            requested = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == search_profile_id,
                m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED").limit(1)).first()
            if not requested:
                store._audit(connection, search_profile_id, "SEARCH_PROFILE_DELETION_REQUESTED",
                             {"profile_id": profile_id})
            connection.execute(m.search_profiles.delete().where(
                m.search_profiles.c.id == search_profile_id))

    pending = not _resume_search_profile_deletion(store, search_profile_id)
    return {"deleted": True, "cancellation_pending": pending}


class FixtureSearchUnavailable(ValueError):
    def __init__(self, code, message, status_code=409):
        self.code = code
        self.status_code = status_code
        super().__init__(message)


def get_fixture_search_profile(store, search_profile_id, profile_id):
    """Resolve one executable snapshot for the source-less fixture collector."""
    from sqlalchemy.exc import NoResultFound
    try:
        search = get_search_profile(store, search_profile_id)
    except NoResultFound:
        raise FixtureSearchUnavailable("FIXTURE_SEARCH_NOT_FOUND", "Search profile not found", 404) from None
    if search["profile_id"] != profile_id:
        raise FixtureSearchUnavailable("FIXTURE_SEARCH_NOT_FOUND", "Search profile not found", 404)
    if not search["enabled"]:
        raise FixtureSearchUnavailable("FIXTURE_SEARCH_DISABLED", "Select an enabled saved search for fixture discovery")
    if search["source_ids"]:
        raise FixtureSearchUnavailable("FIXTURE_SEARCH_SOURCE_SCOPE", "Fixture discovery requires a saved search without an explicit source selection")
    return search
