"""Durable source scheduler; it enqueues work and performs no network I/O."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
import re
import time

from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound
from redis import Redis
from redis.exceptions import RedisError

from packages.domain.automation import SavedSearchRule
from packages.domain.operation_mode import operation_mode_from_env
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.automation.global_switches import discovery_profile_enabled
from services.discovery.pause import discovery_pause_reason, paused_queued_discovery
from services.discovery.campaign_configuration import (
    MAX_GLOBAL_LIMIT,
    effective_campaign_actions,
    effective_campaign_limits,
    validate_campaign_configuration,
)
from services.runtime_health import publish_scheduler_heartbeat
from workers.dispatch import enqueue_operation


ACTIVE_STATES = {"QUEUED", "RUNNING"}
RETENTION_INTERVAL_ENV = "MJOBS_TRANSIENT_RETENTION_INTERVAL_SECONDS"
DEFAULT_RETENTION_INTERVAL_SECONDS = 86400
MAX_SOURCE_POLICY_PROFILES = 1000
MAX_JOB_TASK_REMINDER_PROFILES = 500
MAX_SOURCE_POLICY_ACTIVE_OPERATIONS = 1000
MAX_SOURCE_POLICY_BOUND_COMPANY_ROWS = 1000
LIMIT_WINDOWS = {
    "hourly": timedelta(hours=1),
    "daily": timedelta(days=1),
}
_job_task_reminder_cursor = None
MAX_LIMIT_ADMISSIONS = 10000
DISCOVERY_LIMIT_ENV = {
    "hourly": "MJOBS_DISCOVERY_HOURLY_LIMIT",
    "daily": "MJOBS_DISCOVERY_DAILY_LIMIT",
}
_DECIMAL_LIMIT_PATTERN = re.compile(r"[0-9]{1,5}")


def _parse_timestamp(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _admission_stamp(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        return None, False
    try:
        stamp = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None, False
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None, False
    try:
        return stamp.astimezone(timezone.utc), True
    except OverflowError:
        return None, False


def _limit_usage(records, at, window):
    """Return inclusive rolling usage, or None for inconclusive evidence.

    The window is a timezone-independent duration (the previous hour/day),
    never an inferred calendar-day boundary. Malformed, naive, or future
    admission stamps fail closed instead of being silently discarded.
    """
    if not records:
        return 0
    if len(records) > MAX_LIMIT_ADMISSIONS:
        return None
    start = at - window
    used = 0
    for stamp, valid in records:
        if not valid or stamp is None:
            return None
        if stamp > at:
            return None
        if stamp >= start:
            used += 1
    return used


def _campaign_limit_failure(campaign_usage, profile_usage, at, search_id,
                            profile_id, campaign_limits, global_limits,
                            effective_limits):
    # Company caps are application-per-company submission limits (MJ-REQ-151);
    # no per-company discovery-run unit exists at scheduler admission.
    for name in ("hourly", "daily"):
        if effective_limits.get(name) is None:
            continue
        window = LIMIT_WINDOWS[name]
        campaign_limit = campaign_limits.get(name) if campaign_limits else None
        global_limit = global_limits.get(name)
        if campaign_limit is not None:
            used = _limit_usage(campaign_usage.get(search_id), at, window)
            if used is None:
                return "CAMPAIGN_LIMIT_HISTORY_INVALID"
            if used >= campaign_limit:
                return f"CAMPAIGN_{name.upper()}_LIMIT_REACHED"
        if global_limit is not None:
            used = _limit_usage(profile_usage.get(profile_id), at, window)
            if used is None:
                return "GLOBAL_LIMIT_HISTORY_INVALID"
            if used >= global_limit:
                return f"GLOBAL_{name.upper()}_LIMIT_REACHED"
    return None


def _limit_usage_records(receipts, at, campaign_ids):
    """Build bounded immutable campaign/profile admissions from durable receipts."""
    campaign_usage = {}
    profile_usage = {}
    window_start = at - LIMIT_WINDOWS["daily"]
    seen = set()
    for receipt in receipts:
        payload = receipt["payload"]
        campaign_id = receipt["entity_id"]
        profile_id = payload.get("profile_id") if isinstance(payload, dict) else None
        if not isinstance(campaign_id, str) or not isinstance(profile_id, str):
            continue
        if payload.get("campaign") is not True and campaign_id not in campaign_ids:
            # Plain saved-search admissions keep their prior cadence behavior
            # and are not part of campaign limit accounting.
            continue
        source_id = payload.get("source_id")
        raw_stamp = payload.get("scheduled_for")
        if (isinstance(campaign_id, str) and isinstance(source_id, str)
                and isinstance(raw_stamp, str)):
            key = (campaign_id, source_id, raw_stamp)
            if key in seen:
                continue
            seen.add(key)
        stamp, valid = _admission_stamp(raw_stamp)
        if valid and stamp <= at and stamp < window_start:
            continue
        for mapping, scope_id in ((campaign_usage, campaign_id),
                                  (profile_usage, profile_id)):
            bucket = mapping.setdefault(scope_id, [])
            if len(bucket) <= MAX_LIMIT_ADMISSIONS:
                bucket.append((stamp, valid))
    return campaign_usage, profile_usage


def _configured_discovery_global_limits(environ=None):
    """Parse opt-in discovery scheduler caps for campaign-configured searches.

    Unset or empty values leave that cap disabled (the prior scheduler
    behavior). Nonempty values must be decimal integers from 0 through 10000;
    zero denies all campaign admissions. Invalid configuration fails closed
    without echoing the supplied value.
    """
    environment = os.environ if environ is None else environ
    limits = {}
    configured = False
    for key, name in DISCOVERY_LIMIT_ENV.items():
        raw = environment.get(name)
        if raw is None or raw == "":
            limits[key] = None
            continue
        if (not isinstance(raw, str)
                or not _DECIMAL_LIMIT_PATTERN.fullmatch(raw)
                or int(raw) > MAX_GLOBAL_LIMIT):
            raise ValueError(f"{name}_INVALID")
        limits[key] = int(raw)
        configured = True
    return limits if configured else None


def _jitter(source_id, maximum):
    if maximum <= 0:
        return 0
    digest = hashlib.sha256(source_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % (maximum + 1)


def source_due_at(source):
    if not source["last_attempt"]:
        return datetime.min.replace(tzinfo=timezone.utc)
    due = _parse_timestamp(source["last_attempt"]) + timedelta(seconds=source["poll_interval"])
    backoff = _parse_timestamp(source["backoff_until"])
    if backoff and backoff > due:
        due = backoff
    return due + timedelta(seconds=_jitter(source["id"], source["jitter_seconds"]))


def _scheduler_criteria(search_profile):
    criteria = search_profile.get("criteria")
    scheduler = criteria.get("scheduler") if isinstance(criteria, dict) else None
    try:
        rule = SavedSearchRule.from_mapping(scheduler)
    except ValueError:
        # Admission, portable settings and execution share the same authority.
        # Legacy/malformed persisted JSON must not bypass the API validator.
        return None
    return rule if rule.enabled else None


def _has_saved_search_scheduler(search_profile):
    criteria = search_profile.get("criteria")
    return isinstance(criteria, dict) and "scheduler" in criteria


def _source_profile_ids(source, profiles):
    """Return profiles admitted to the ordinary source-policy collection lane."""
    eligible = [
        row for row in profiles
        if not row["source_ids"] or source["id"] in row["source_ids"]
    ]
    return sorted({row["profile_id"] for row in eligible
                   if not _has_saved_search_scheduler(row)})


def _bound_source_error(store, source):
    from services.company_discovery.ats_enrollment import bound_company_source
    from services.company_discovery.public_client import PublicFetchError
    from services.discovery.sources.errors import SourceError
    try:
        with store.engine.connect() as connection:
            bound_company_source(store, connection, source)
    except (SourceError, PublicFetchError) as failure:
        return str(failure)
    return None


def read_source_policy_schedule(store, source_rows, at=None):
    """Read ordinary global source-policy eligibility without scheduling work.

    ``source_rows`` must be the caller's complete configured-source collection;
    every supplied row is returned. Profile and active-operation reads are
    capped; overflow produces UNKNOWN_OTHER_SCHEDULE rather than an estimate.
    ``eligible_after`` is only a source-policy lower bound, never a dispatch or
    worker-start prediction.
    """
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Scheduler time must be timezone-aware")
    at = at.astimezone(timezone.utc)
    required_source_fields = {
        "id", "enabled", "poll_interval", "last_attempt", "backoff_until", "jitter_seconds",
    }
    sources = []
    for row in source_rows:
        try:
            source = dict(row)
        except (TypeError, ValueError):
            source = {}
        source["_projection_input_valid"] = required_source_fields.issubset(source)
        sources.append(source)
    source_ids = [source.get("id") for source in sources]
    source_ids_valid = all(type(source_id) is str and source_id for source_id in source_ids)
    if source_ids_valid:
        source_ids_valid = len(set(source_ids)) == len(source_ids)

    with store.engine.connect() as connection:
        profiles = [dict(row) for row in connection.execute(
            select(m.search_profiles.c.profile_id, m.search_profiles.c.source_ids,
                   m.search_profiles.c.criteria)
            .where(m.search_profiles.c.enabled.is_(True))
            .order_by(m.search_profiles.c.id)
            .limit(MAX_SOURCE_POLICY_PROFILES + 1)).mappings()]
        profiles_overflow = len(profiles) > MAX_SOURCE_POLICY_PROFILES
        profiles = profiles[:MAX_SOURCE_POLICY_PROFILES]
        # Mirror schedule_due_sources: an OFF Discovery profile admits no lane.
        discovery_on = {
            profile_id: _discovery_profile_on(store, connection, profile_id)
            for profile_id in {row["profile_id"] for row in profiles}
        }
        profiles = [row for row in profiles if discovery_on[row["profile_id"]]]

        active = []
        active_overflow = (not source_ids_valid
                           or len(source_ids) > MAX_SOURCE_POLICY_ACTIVE_OPERATIONS)
        if source_ids and source_ids_valid and not active_overflow:
            operation_source_id = m.operations.c.params["source_id"]
            active = list(connection.execute(
                select(
                    m.operations.c.kind,
                    m.operations.c.state,
                    m.operations.c.entity_id,
                    m.operations.c.params,
                    operation_source_id.label("source_id"),
                ).where(
                    m.operations.c.state.in_(ACTIVE_STATES),
                ).order_by(m.operations.c.kind, m.operations.c.state)
                .limit(MAX_SOURCE_POLICY_ACTIVE_OPERATIONS + 1)
            ).mappings())
            # Paused queued discovery does not hold its source's collection lane.
            active = [row for row in active
                      if not paused_queued_discovery(store, connection, row)]
        active_overflow = active_overflow or len(active) > MAX_SOURCE_POLICY_ACTIVE_OPERATIONS
        active = active[:MAX_SOURCE_POLICY_ACTIVE_OPERATIONS]

        bound_source_ids = set()
        bound_rows = []
        bound_overflow = (not source_ids_valid
                          or len(source_ids) > MAX_SOURCE_POLICY_BOUND_COMPANY_ROWS)
        if source_ids and source_ids_valid and not bound_overflow:
            bound_rows = list(connection.execute(
                select(m.company_sources.c.id, m.company_sources.c.collector_source_id)
                .where(
                    m.company_sources.c.collector_source_id.in_(source_ids),
                    m.company_sources.c.discovered_automatically.is_(True),
                    m.company_sources.c.career_url.is_not(None),
                    m.company_sources.c.career_url != "",
                ).order_by(m.company_sources.c.id)
                .limit(MAX_SOURCE_POLICY_BOUND_COMPANY_ROWS + 1)
            ).mappings())
        bound_overflow = bound_overflow or len(bound_rows) > MAX_SOURCE_POLICY_BOUND_COMPANY_ROWS
        if not bound_overflow:
            bound_source_ids = {
                row["collector_source_id"] for row in bound_rows
                if isinstance(row["collector_source_id"], str)
            }

    active_by_source = {}
    configured_source_ids = set(source_ids) if source_ids_valid else set()
    for operation in active:
        source_id = operation["source_id"]
        if isinstance(source_id, str) and source_id in configured_source_ids:
            active_by_source.setdefault(source_id, []).append(
                (operation["kind"], operation["state"]))

    valid_scopes = all(
        isinstance(row["source_ids"], list)
        and all(isinstance(source_id, str) and source_id
                for source_id in row["source_ids"])
        for row in profiles
    )
    projections = []
    with store.engine.connect() as connection:
        for source in sources:
            result = {
                "source_id": source.get("id"),
                "state": None,
                "eligible_after": None,
                "basis": None,
            }
            active_operations = active_by_source.get(source.get("id"), ())
            discover_states = [state for kind, state in active_operations if kind == "DISCOVER"]
            if (not source["_projection_input_valid"] or active_overflow or bound_overflow):
                result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
            elif source.get("id") in bound_source_ids:
                result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
            elif "RUNNING" in discover_states:
                result.update(state="ACTIVE_RUNNING", basis="ACTIVE_OPERATION")
            elif "QUEUED" in discover_states:
                result.update(state="ACTIVE_QUEUED", basis="ACTIVE_OPERATION")
            elif active_operations:
                result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
            elif type(source["enabled"]) is not bool:
                result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
            elif not source["enabled"]:
                result.update(state="PAUSED", basis="SOURCE_POLICY")
            elif profiles_overflow:
                result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
            else:
                matching_profiles = [
                    row for row in profiles
                    if isinstance(row["source_ids"], list)
                    and (not row["source_ids"] or source.get("id") in row["source_ids"])
                ]
                if (not valid_scopes
                        or any(not isinstance(row["criteria"], dict)
                               or _has_saved_search_scheduler(row)
                               for row in matching_profiles)):
                    result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
                elif not _source_profile_ids(source, profiles):
                    result.update(state="NO_ELIGIBLE_PROFILE", basis="SOURCE_POLICY")
                elif (type(source["poll_interval"]) is not int
                      or not 300 <= source["poll_interval"] <= 604800
                      or type(source["jitter_seconds"]) is not int
                      or not 0 <= source["jitter_seconds"] <= 300
                      or (source["last_attempt"] is not None
                          and type(source["last_attempt"]) is not str)
                      or (source["backoff_until"] is not None
                          and type(source["backoff_until"]) is not str)):
                    result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
                else:
                    try:
                        due_at = source_due_at(source)
                    except (OverflowError, TypeError, ValueError):
                        result.update(state="UNKNOWN_OTHER_SCHEDULE", basis=None)
                    else:
                        if due_at > at:
                            result.update(
                                state="ELIGIBLE_AFTER",
                                eligible_after=due_at.isoformat(),
                                basis="SOURCE_POLICY_LOWER_BOUND",
                            )
                        else:
                            result.update(
                                state="ELIGIBLE_NOW",
                                basis="SOURCE_POLICY_LOWER_BOUND",
                            )
            projections.append(result)

    return {"checked_at": at.isoformat(), "sources": projections}


def _discovery_profile_on(store, connection, profile_id):
    """Fail closed for missing profiles or OFF/unknown Discovery switch state.

    A stale profile keeps the legacy ordinary-collection path only while every
    persisted version snapshot shows the Discovery switch enabled.
    """
    if not isinstance(profile_id, str) or not profile_id:
        return False
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        if connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
            return False
        snapshots = connection.execute(select(m.profile_versions.c.contact).where(
            m.profile_versions.c.profile_id == profile_id)).scalars().all()
        if not snapshots:
            return False
        for contact in snapshots:
            if not isinstance(contact, dict):
                return False
            preferences = contact.get("preferences")
            if not isinstance(preferences, dict):
                return False
            try:
                if not discovery_profile_enabled({"preferences": preferences}):
                    return False
            except (TypeError, ValueError):
                return False
        return True
    return discovery_profile_enabled(profile)


def schedule_due_search_profiles(store, at=None, global_limits=None):
    """Enqueue due saved-search discovery, honoring cadence and optional local windows.

    Windows gate eligible ticks; they do not promise an exact once-per-day run.
    Campaign limits apply only to persisted campaign configurations. Any
    ``global_limits`` are an explicit caller contract; no application-submission
    environment setting is assumed or reused for discovery.
    """
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Scheduler time must be timezone-aware")
    at = at.astimezone(timezone.utc)
    try:
        normalized_global_limits = effective_campaign_limits({}, global_limits)
    except (TypeError, ValueError):
        raise ValueError("Scheduler global limits are invalid") from None

    # A deleted saved search is durably tombstoned before its operations are
    # cancelled. Retry cancellation receipts after scheduler process restarts.
    from services.discovery.search_profiles import resume_pending_search_profile_deletions
    resume_pending_search_profile_deletions(store)

    scheduled = []
    skipped = []
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Share the profile fence with settings replacement and ordinary saved
        # search edits. Newly created profiles wait until the next tick.
        profile_rows = connection.execute(select(
            m.profiles.c.id, m.profiles.c.version,
        ).order_by(m.profiles.c.id).with_for_update()).mappings().all()
        profile_versions_by_id = {row["id"]: row["version"] for row in profile_rows}
        profile_ids = list(profile_versions_by_id)
        # An OFF Discovery switch pauses scheduling without disabling saved searches.
        profile_ids = [pid for pid in profile_ids
                       if _discovery_profile_on(store, connection, pid)]
        profile_snapshots = {
            (row["profile_id"], row["version"]) for row in connection.execute(select(
                m.profile_versions.c.profile_id, m.profile_versions.c.version,
            ).where(m.profile_versions.c.profile_id.in_(profile_ids))).mappings()
        } if profile_ids else set()
        sources = [dict(row) for row in connection.execute(
            select(m.job_sources).where(m.job_sources.c.enabled.is_(True))).mappings()]
        source_by_id = {row["id"]: row for row in sources}
        profiles = [dict(row) for row in connection.execute(
            select(m.search_profiles).where(m.search_profiles.c.enabled.is_(True),
                                           m.search_profiles.c.profile_id.in_(profile_ids))).mappings()]
        receipts = [dict(row) for row in connection.execute(select(m.audit).where(
            m.audit.c.action == "SEARCH_PROFILE_SCHEDULE_ENQUEUED")).mappings()]
        # A paused queued discovery is not active work and must not block its source.
        active = [row for row in connection.execute(select(m.operations).where(
            m.operations.c.state.in_(ACTIVE_STATES))).mappings()
            if not paused_queued_discovery(store, connection, row)]
        campaign_ids = {
            row["id"] for row in profiles
            if isinstance(row.get("criteria"), dict)
            and "campaign_configuration" in row["criteria"]
        }
        campaign_usage, profile_usage = _limit_usage_records(
            receipts, at, campaign_ids,
        )

        last_enqueued = {}
        invalid_receipts = set()
        for receipt in receipts:
            payload = receipt["payload"]
            if not isinstance(payload, dict) or not isinstance(payload.get("source_id"), str):
                continue
            key = (receipt["entity_id"], payload["source_id"])
            stamp, valid = _admission_stamp(payload.get("scheduled_for"))
            if not valid:
                invalid_receipts.add(key)
            if valid and (key not in last_enqueued or stamp > last_enqueued[key]):
                last_enqueued[key] = stamp

        active_sources = {
            row["params"].get("source_id")
            for row in active
            if isinstance(row["params"], dict) and row["params"].get("source_id")
        }
        candidates = []
        for search_profile in profiles:
            rule = _scheduler_criteria(search_profile)
            # Missing, disabled, or malformed scheduler settings cannot create work.
            if rule is None:
                continue
            source_ids = search_profile["source_ids"] or list(source_by_id)
            for source_id in source_ids:
                source = source_by_id.get(source_id)
                if source is None:
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "SOURCE_DISABLED_OR_UNKNOWN"})
                    continue
                if reason := _bound_source_error(store, source):
                    skipped.append({'source_id': source_id, 'search_profile_id': search_profile['id'],
                                    'reason': reason})
                    continue
                if (search_profile["id"], source_id) in invalid_receipts:
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "SEARCH_PROFILE_SCHEDULE_INVALID"})
                    continue
                previous = last_enqueued.get((search_profile["id"], source_id))
                try:
                    due_at = (previous + timedelta(seconds=rule.interval_seconds)
                              if previous else datetime.min.replace(tzinfo=timezone.utc))
                except OverflowError:
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "SEARCH_PROFILE_SCHEDULE_INVALID"})
                    continue
                if due_at > at:
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "PROFILE_NOT_DUE", "due_at": due_at.isoformat()})
                    continue
                try:
                    source_minimum = source_due_at(source)
                except (OverflowError, TypeError, ValueError):
                    # Preserve invalid persisted evidence and isolate this source;
                    # never reset its cadence to manufacture a due admission.
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "SOURCE_SCHEDULE_INVALID"})
                    continue
                if source_minimum > at:
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "SOURCE_NOT_DUE", "due_at": source_minimum.isoformat()})
                    continue
                if rule.window is not None and not rule.window.includes(at):
                    skipped.append({"source_id": source_id,
                                    "search_profile_id": search_profile["id"],
                                    "reason": "OUTSIDE_SCHEDULE_WINDOW"})
                    continue
                if "campaign_configuration" in (search_profile.get("criteria") or {}):
                    criteria = search_profile.get("criteria")
                    configuration = criteria.get("campaign_configuration") if isinstance(criteria, dict) else None
                    try:
                        if not isinstance(criteria, dict):
                            raise ValueError("Campaign criteria are invalid")
                        effective_criteria = dict(criteria)
                        effective_criteria.pop("campaign_configuration", None)
                        validated_configuration = validate_campaign_configuration(
                            configuration, criteria=effective_criteria,
                            source_ids=search_profile.get("source_ids"),
                        )
                    except (TypeError, ValueError):
                        skipped.append({"source_id": source_id,
                                        "search_profile_id": search_profile["id"],
                                        "reason": "CAMPAIGN_CONFIGURATION_INVALID"})
                        continue
                    # The global saved-search scheduler admits DISCOVER only;
                    # the saved rule/window and source checks above remain gates.
                    actions = effective_campaign_actions(
                        configuration,
                        criteria=criteria,
                        source_ids=search_profile["source_ids"],
                        global_allowed_actions=("DISCOVER",),
                        scheduler_enabled=rule.enabled,
                    )
                    if "DISCOVER" not in actions:
                        skipped.append({"source_id": source_id,
                                        "search_profile_id": search_profile["id"],
                                        "reason": "CAMPAIGN_AUTOMATION_DISABLED"})
                        continue
                    profile_version = profile_versions_by_id.get(search_profile["profile_id"])
                    if (not isinstance(profile_version, str) or not profile_version
                            or (search_profile["profile_id"], profile_version)
                            not in profile_snapshots):
                        skipped.append({"source_id": source_id,
                                        "search_profile_id": search_profile["id"],
                                        "reason": "CAMPAIGN_PROFILE_SNAPSHOT_UNAVAILABLE"})
                        continue
                    campaign_limits = validated_configuration["limits"]
                else:
                    campaign_limits = None
                    profile_version = None
                effective_limits = (
                    effective_campaign_limits(campaign_limits, normalized_global_limits)
                    if campaign_limits is not None else None
                )
                candidates.append((due_at, search_profile["id"], source_id,
                                   search_profile, campaign_limits, effective_limits,
                                   profile_version))

        # Preserve source poll_interval as a lower bound and avoid overlapping
        # provider operations. Oldest overdue saved searches get the next slot.
        candidates.sort(key=lambda row: (row[0], row[1], row[2]))
        scheduled_sources = set(active_sources)
        for (_, search_id, source_id, search_profile, campaign_limits,
             effective_limits, profile_version) in candidates:
            if source_id in scheduled_sources:
                skipped.append({"source_id": source_id, "search_profile_id": search_id,
                                "reason": "ACTIVE_OPERATION"})
                continue
            profile_id = search_profile["profile_id"]
            if campaign_limits is not None:
                limit_failure = _campaign_limit_failure(
                    campaign_usage, profile_usage, at, search_id, profile_id,
                    campaign_limits, normalized_global_limits, effective_limits,
                )
                if limit_failure:
                    skipped.append({"source_id": source_id, "search_profile_id": search_id,
                                    "reason": limit_failure})
                    continue
            scheduled_for = at.isoformat()
            params = {
                "source_id": source_id,
                "profile_ids": [profile_id],
                "search_profile_id": search_id,
                "scheduled_for": scheduled_for,
                "scheduler": "saved-search-v1",
            }
            if "campaign_configuration" in (search_profile.get("criteria") or {}):
                params["campaign_snapshot"] = {
                    "id": search_profile["id"],
                    "name": search_profile["name"],
                    "criteria": search_profile["criteria"],
                    "source_ids": search_profile["source_ids"],
                    "updated_at": search_profile["updated_at"],
                }
                params["profile_version"] = profile_version
            operation_id = enqueue_operation(
                store, "DISCOVER", search_profile["profile_id"], params,
                connection=connection,
                task_key=(f"collect:{source_id}:saved-search:{search_id}:"
                          f"{scheduled_for}"),
            )
            receipt_payload = {
                "profile_id": search_profile["profile_id"],
                "source_id": source_id,
                "scheduled_for": scheduled_for,
            }
            if campaign_limits is not None:
                receipt_payload["campaign"] = True
            store._audit(connection, search_id, "SEARCH_PROFILE_SCHEDULE_ENQUEUED",
                         receipt_payload)
            scheduled.append({"source_id": source_id, "search_profile_id": search_id,
                              "operation_id": operation_id, "scheduled_for": scheduled_for})
            scheduled_sources.add(source_id)
            last_enqueued[(search_id, source_id)] = at
            if campaign_limits is not None:
                campaign_usage.setdefault(search_id, []).append((at, True))
                profile_usage.setdefault(profile_id, []).append((at, True))
    return {"scheduled": scheduled, "skipped": skipped, "checked_at": at.isoformat()}


def schedule_due_sources(store, at=None, global_limits=None):
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        raise ValueError("Scheduler time must be timezone-aware")
    with store.engine.connect() as connection:
        sources = [dict(row) for row in connection.execute(
            select(m.job_sources).where(m.job_sources.c.enabled.is_(True))).mappings()]
        profiles = [dict(row) for row in connection.execute(
            select(m.search_profiles).where(m.search_profiles.c.enabled.is_(True))).mappings()]
        # OFF Discovery profiles contribute no source-policy or saved-search work.
        discovery_on = {}
        for row in profiles:
            pid = row["profile_id"]
            if pid not in discovery_on:
                discovery_on[pid] = _discovery_profile_on(store, connection, pid)
        profiles = [row for row in profiles if discovery_on[row["profile_id"]]]
        active = [row for row in connection.execute(select(m.operations).where(
            m.operations.c.state.in_(ACTIVE_STATES))).mappings()
            if not paused_queued_discovery(store, connection, row)]
    active_sources = {
        row["params"].get("source_id")
        for row in active
        if isinstance(row["params"], dict) and row["params"].get("source_id")
    }
    scheduled = []
    skipped = []
    for source in sources:
        if reason := _bound_source_error(store, source):
            skipped.append({'source_id': source['id'], 'reason': reason})
            continue
        # Saved searches with their own cadence are scheduled independently below.
        profile_ids = _source_profile_ids(source, profiles)
        if not profile_ids:
            skipped.append({"source_id": source["id"], "reason": "NO_SEARCH_PROFILE"})
            continue
        if (not isinstance(profile_ids, list)
                or any(not isinstance(profile_id, str) or not profile_id for profile_id in profile_ids)
                or profile_ids != sorted(set(profile_ids))):
            skipped.append({"source_id": source["id"], "reason": "AMBIGUOUS_PRIMARY_PROFILE"})
            continue
        primary_profile_id = profile_ids[0]
        try:
            due_at = source_due_at(source)
        except (OverflowError, TypeError, ValueError):
            skipped.append({"source_id": source["id"], "reason": "SOURCE_SCHEDULE_INVALID"})
            continue
        if source["id"] in active_sources:
            skipped.append({"source_id": source["id"], "reason": "ACTIVE_OPERATION"})
            continue
        if due_at > at:
            skipped.append({"source_id": source["id"], "reason": "NOT_DUE", "due_at": due_at.isoformat()})
            continue
        schedule_key = "initial" if not source["last_attempt"] else due_at.isoformat()
        task_key = f"collect:{source['id']}:{schedule_key}"
        # Lock and enqueue from one transaction so a profile edit cannot land
        # between the revision read and the durable operation write. A profile
        # without its immutable current snapshot still follows the legacy
        # ordinary-collection path, which resolves the current profile in the
        # worker and carries no V2 request identity.
        with store.engine.begin() as connection:
            if (connection.dialect.name == "sqlite"
                    and not connection.connection.driver_connection.in_transaction):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            # A pause can land after lane selection without changing the profile
            # version. Recheck every participant under the settings write fence.
            locked = dict(connection.execute(select(m.profiles.c.id, m.profiles.c.version)
                          .where(m.profiles.c.id.in_(profile_ids))
                          .order_by(m.profiles.c.id).with_for_update()).all())
            profile_version = locked.get(primary_profile_id)
            if profile_version is None:
                skipped.append({"source_id": source["id"], "reason": "FOREIGN_PRIMARY_PROFILE"})
                continue
            if any(not _discovery_profile_on(store, connection, pid) for pid in profile_ids):
                skipped.append({"source_id": source["id"], "reason": "AUTOMATION_DISCOVERY_DISABLED"})
                continue
            snapshot_version = connection.execute(select(m.profile_versions.c.version).where(
                m.profile_versions.c.profile_id == primary_profile_id,
                m.profile_versions.c.version == profile_version,
            )).scalar_one_or_none()
            params = {
                "source_id": source["id"], "profile_ids": profile_ids,
                "scheduled_for": schedule_key, "scheduler": "source-policy-v1",
            }
            if snapshot_version == profile_version:
                request_id = identity("source-policy-parent-request-v1", source["id"], schedule_key,
                                      primary_profile_id, profile_version)
                params.update(profile_version=profile_version, request_id=request_id)
            operation_id = enqueue_operation(
                store, "DISCOVER", primary_profile_id, params,
                connection=connection, task_key=task_key,
            )
        scheduled.append({
            "source_id": source["id"], "operation_id": operation_id,
            "profile_ids": profile_ids, "scheduled_for": schedule_key,
        })
    saved_searches = schedule_due_search_profiles(store, at, global_limits=global_limits)
    from services.company_discovery.monitoring import schedule_company_sources
    from services.company_discovery.fixture_monitoring import schedule_fixture_sources
    return {"scheduled": scheduled, "skipped": skipped, "checked_at": at.isoformat(),
            "saved_searches": saved_searches,
            "company_sources": schedule_company_sources(store, at),
            "fixture_company_sources": schedule_fixture_sources(store, os.environ.get("MJOBS_MOCK_ORIGIN", ""), at)}


def schedule_due_job_task_reminders(store, at=None):
    """Persist due in-app task reminders for profiles with task history."""
    global _job_task_reminder_cursor
    from services.tracking.job_tasks import queue_due_job_task_reminders
    from services.notifications.configuration import load_config
    from apps.api.job_tasks import profile_job_authority

    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Scheduler time must be timezone-aware")
    at = at.astimezone(timezone.utc)
    with store.engine.connect() as connection:
        profile_column = m.audit.c.payload["profile_id"].as_string()
        query = select(profile_column).where(
            m.audit.c.action == "JOB_TASK_CREATED",
            profile_column.is_not(None),
        ).distinct()
        if _job_task_reminder_cursor is not None:
            query = query.where(profile_column > _job_task_reminder_cursor)
        profile_ids = list(connection.execute(
            query.order_by(profile_column).limit(MAX_JOB_TASK_REMINDER_PROFILES)
        ).scalars())
    # Advance in bounded batches; wrap after the final page so profiles beyond
    # the cap are still visited on later scheduler ticks without a schema change.
    _job_task_reminder_cursor = (
        profile_ids[-1] if len(profile_ids) == MAX_JOB_TASK_REMINDER_PROFILES else None
    )
    policy = load_config().quiet_hours
    profiles = []
    failed_profiles = 0
    for profile_id in profile_ids:
        if not isinstance(profile_id, str) or not profile_id:
            continue
        try:
            with store.engine.begin() as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                if profile_job_authority(connection, profile_id, None) is not True:
                    continue
                unreadable = set()
                pending = queue_due_job_task_reminders(
                    store, profile_id, at=at, quiet_hours=policy,
                    connection=connection, authorize=profile_job_authority,
                    unreadable=unreadable)
            if unreadable:
                logging.warning("JOB_TASK_REMINDER_JOB_UNAVAILABLE")
            profiles.append({"profile_id": profile_id, "pending": pending,
                             "unavailable_jobs": sorted(unreadable, key=str)})
        except Exception:
            # A stale task/job or one damaged profile must not block other profiles.
            failed_profiles += 1
            logging.warning("JOB_TASK_REMINDER_PROFILE_FAILED")
    return {"checked_at": at.isoformat(), "profiles": profiles,
            "failed_profiles": failed_profiles}


def run_transient_retention_if_configured(environ=None, *, runner=None, store=None):
    """Run only the operator-configured managed-root retention policy.

    The policy parser and worker keep preview mode as the default. File removal
    requires the explicit ``prune_enabled`` and ``dry_run`` configuration gates.
    """
    import logging
    from workers.transient_retention import CONFIG_ENV, run_with_config

    environment = os.environ if environ is None else environ
    raw_config = environment.get(CONFIG_ENV)
    if not isinstance(raw_config, str) or not raw_config.strip():
        return None
    execute = run_with_config if runner is None else runner
    try:
        summary = execute(raw_config, **({"store": store} if store is not None else {}))
    except Exception as error:
        logging.warning("Transient retention tick failed: %s", type(error).__name__)
        return None
    if isinstance(summary, dict):
        logging.info("Transient retention status=%s dry_run=%s removed_count=%s removed_bytes=%s error_codes=%s",
                     summary.get("status"), summary.get("dry_run"),
                     summary.get("removed_count"), summary.get("removed_bytes"),
                     summary.get("errors", []))
    return summary


def scheduler_tick(store, redis_connection, at=None, interval_seconds=30,
                   global_limits=None):
    """Run one complete scheduler pass and refresh health only on success."""
    if global_limits is None:
        global_limits = _configured_discovery_global_limits()
    if global_limits is None:
        result = schedule_due_sources(store, at)
    else:
        result = schedule_due_sources(store, at, global_limits=global_limits)
    try:
        result["job_task_reminders"] = schedule_due_job_task_reminders(store, at)
    except Exception:
        # Reminder collection is a separate local feature stage; preserve the
        # discovery tick's heartbeat even when reminder storage/config is absent.
        logging.warning("JOB_TASK_REMINDER_TICK_FAILED")
        result["job_task_reminders"] = {"status": "unavailable", "profiles": []}
    publish_scheduler_heartbeat(redis_connection, at=at,
                                interval_seconds=interval_seconds)
    return result


def run_forever():
    mode = operation_mode_from_env()
    interval = int(os.environ.get("MJOBS_SCHEDULER_TICK_SECONDS", "30"))
    if not 5 <= interval <= 300:
        raise ValueError("MJOBS_SCHEDULER_TICK_SECONDS must be 5 through 300")
    retention_interval = int(os.environ.get(RETENTION_INTERVAL_ENV,
                                            str(DEFAULT_RETENTION_INTERVAL_SECONDS)))
    if not 300 <= retention_interval <= 2592000:
        raise ValueError(f"{RETENTION_INTERVAL_ENV} must be 300 through 2592000")
    global_limits = _configured_discovery_global_limits()
    store = Store(os.environ["MJOBS_DATABASE_URL"])
    redis = None
    next_retention_at = 0.0
    try:
        store.bind_workspace_mode(mode)
        redis = Redis.from_url(os.environ["MJOBS_REDIS_URL"],
                               socket_connect_timeout=2, socket_timeout=2)
        while True:
            try:
                if global_limits is None:
                    scheduler_tick(store, redis, interval_seconds=interval)
                else:
                    scheduler_tick(store, redis, interval_seconds=interval,
                                   global_limits=global_limits)
            except Exception:
                # Dependency errors can contain secrets in messages or tracebacks.
                logging.error("SCHEDULER_TICK_FAILED: retrying without losing durable state")
            current = time.monotonic()
            if current >= next_retention_at:
                run_transient_retention_if_configured(store=store)
                next_retention_at = current + retention_interval
            time.sleep(interval)
    finally:
        try:
            if redis is not None:
                redis.close()
        except RedisError:
            # A disconnected cleanup must not replace the scheduler's outcome.
            logging.warning("Scheduler Redis connection cleanup failed")
        finally:
            store.engine.dispose()


if __name__ == "__main__":
    run_forever()
