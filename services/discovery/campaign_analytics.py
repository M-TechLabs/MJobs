"""Read-only observational campaign summaries and deterministic funnel lineage.

Campaign attribution uses only explicit, durable lineage records:

* Discovery runs are ``SEARCH_RUN_*`` audit events carrying a validated
  ``campaign_id`` plus the historical ``campaign_snapshot``.
* Qualified matches are immutable selected-search match captures bound to the
  campaign's saving-search id and scored at or above the product's strong
  match boundary (75).
* Applications are bound to a campaign only by a ``DOCUMENTS_PREPARED``
  receipt whose ``preparation_config`` carries that campaign id. The newest
  explicit campaign link wins; stale malformed older receipts are ignored,
  while conflicting newest links, a malformed newest link, or missing links
  are unattributed.
* Responses, interviews and outcomes are explicit user-reported application
  pipeline statuses (including reviewed email-status records) or observed
  resume-outcome events on an attributed application.
* Historical target labels are read only from the durable
  ``application_context.target`` recorded in each audit event at write time.
  Observed resume-outcome rows carry no event-time target, and records without
  a valid stored target remain explicitly ``UNKNOWN`` and excluded from
  local-only counts; the mutable application row is never used to relabel
  history.

Source lineage is resolved only when every posting-candidate observation for
a job resolves to the same unique configured source (or, when no candidate
observations exist, the job records one source id). Ambiguous, unresolved or
missing lineage is reported as ``UNKNOWN`` or in the unattributed
(``campaign_id: null``) group, never inferred from event timing.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import re

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.resume_outcomes import (
    bindings as resume_outcome_bindings,
    events as resume_outcome_events,
)
from packages.persistence.store import identity


_SEARCH_ACTIONS = (
    "SEARCH_RUN_COMPLETED", "SEARCH_RUN_FAILED", "SEARCH_RUN_CANCELLED",
)
_QUALIFIED_MATCH_MIN_SCORE = 75.0
_MAX_DRILLDOWN_RECORDS = 500
_QUERY_CHUNK = 500
_CONFIGURATION_VERSION = re.compile(r"^sha256:[0-9a-f]{64}$")
_INTERVIEW_STATUSES = {"INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW"}
_OUTCOME_STATUSES = {"OFFER", "REJECTED", "WITHDRAWN"}
_USER_ATTRIBUTIONS = {
    "USER_REPORTED", "EXTERNAL_USER_REPORTED", "USER_REPORTED_EMAIL",
}
_STATUS_STAGES = {
    "RECRUITER_CONTACT": "response",
    "INTERVIEW": "interview",
    "TECHNICAL_INTERVIEW": "interview",
    "FINAL_INTERVIEW": "interview",
    "OFFER": "offer",
    "REJECTED": "rejection",
    "WITHDRAWN": "withdrawal",
}
_OUTCOME_STAGES = {
    "RESPONSE": "response",
    "SCREEN": "response",
    "INTERVIEW": "interview",
    "OFFER": "offer",
    "REJECTED": "rejection",
    "WITHDRAWN": "withdrawal",
}
_UNKNOWN_TARGET = "UNKNOWN"
_DURABLE_TARGETS = {"MOCK", "REAL", "EXTERNAL_REPORTED"}
_TARGET_CONTEXT_ACTIONS = (
    "APPLICATION_SUBMITTED", "APPLICATION_QUEUED", "QUEUED", "STARTED",
    "FAILED", "CONFIRMED", "APPLICATION_PIPELINE_STATUS", "APPLICATION_NOTE",
    "EXTERNAL_APPLICATION_REPORTED", "APPLICATION_ANSWERS_EXPORTED",
    "APPLICATION_CONFIRMATION_CHECKED_V1",
    "RESUME_OUTCOME_BINDING_CORRECTED", "RESUME_OUTCOME_BINDING_RETRACTED",
    "RESUME_OUTCOME_EVENT_CORRECTED", "RESUME_OUTCOME_EVENT_RETRACTED",
    "DOCUMENTS_PREPARED",
)
_LIMITATIONS = [
    "These observational summaries do not establish causal effectiveness.",
    "Qualified matches, applications, responses, interviews, and outcomes are "
    "counted only when durable campaign lineage explicitly connects them; "
    "records without deterministic lineage appear in the unattributed group "
    "rather than being guessed.",
    "Duplicate match captures and duplicate application events are deduplicated "
    "per campaign, job, or application; counts are observed lower bounds when "
    "outcomes are missing or run counts are absent.",
    "Mock-target applications are local-only synthetic records included in the "
    "totals and labelled separately; they are not real employer outcomes.",
]


def _parse_utc(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _canonical(value):
    parsed = _parse_utc(value)
    return parsed.isoformat(timespec="microseconds") if parsed is not None else None


def _bound_datetime(value):
    if value is None:
        return None
    parsed = _parse_utc(value)
    if parsed is None:
        raise ValueError("CAMPAIGN_ANALYTICS_WINDOW_INVALID")
    return parsed


def _bound(value):
    parsed = _bound_datetime(value)
    return parsed.isoformat(timespec="microseconds") if parsed is not None else None


def _valid_id(value):
    return (
        isinstance(value, str) and 1 <= len(value) <= 128
        and value == value.strip()
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _in_window(moment, start, end):
    if moment is None:
        return False
    return (start is None or moment >= start) and (end is None or moment <= end)


def _configuration_version(snapshot):
    criteria = snapshot.get("criteria") if snapshot else None
    config = criteria.get("campaign_configuration") if isinstance(criteria, dict) else None
    value = config.get("configuration_version") if isinstance(config, dict) else None
    return value if isinstance(value, str) and _CONFIGURATION_VERSION.fullmatch(value) else None


def _history_rows(connection, profile_id):
    rows = connection.execute(
        select(m.audit.c.timestamp, m.audit.c.payload).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action.in_(_SEARCH_ACTIONS),
        ).order_by(m.audit.c.timestamp, m.audit.c.id)
    ).mappings().all()
    events = []
    for row in rows:
        run = row["payload"]
        if not isinstance(run, dict) or run.get("profile_id") != profile_id:
            continue
        campaign_id = run.get("campaign_id")
        snapshot = run.get("campaign_snapshot")
        if (not _valid_id(campaign_id)
                or not isinstance(snapshot, dict) or snapshot.get("id") != campaign_id):
            campaign_id = None
            snapshot = None
        source = run.get("source")
        source = source if isinstance(source, str) and source.strip() else "UNKNOWN"
        source_label = None
        if snapshot is not None and isinstance(snapshot.get("source_ids"), list):
            # The worker stores provider:tenant in history. Only join that label
            # to a configured source when its identity is in the captured scope.
            provider, separator, tenant = source.partition(":")
            if separator and provider and tenant and source not in snapshot["source_ids"]:
                configured_id = identity(provider, tenant)
                if configured_id in snapshot["source_ids"]:
                    source_label = source
                    source = configured_id
        events.append({
            "timestamp": row["timestamp"],
            "moment": _parse_utc(row["timestamp"]),
            "run": run,
            "campaign_id": campaign_id,
            "snapshot": snapshot,
            "source": source,
            "source_label": source_label,
        })
    return events


def _job_source_resolution(connection, job_ids):
    """Resolve one observed configured source per job, or UNKNOWN when ambiguous."""
    ids = sorted({job_id for job_id in job_ids if isinstance(job_id, str) and job_id})
    if not ids:
        return {}
    lineage_sources = defaultdict(set)
    unresolved_observations = set()
    observed_jobs = set()
    for offset in range(0, len(ids), _QUERY_CHUNK):
        chunk = ids[offset:offset + _QUERY_CHUNK]
        rows = connection.execute(
            select(
                m.postings.c.job_id,
                m.posting_value_candidates.c.normalized,
                m.source_quality_observations.c.configured_source_id,
            ).select_from(
                m.postings.join(
                    m.posting_value_candidates,
                    m.posting_value_candidates.c.posting_id == m.postings.c.id,
                ).outerjoin(
                    m.source_quality_observations,
                    m.source_quality_observations.c.id
                    == m.posting_value_candidates.c.quality_observation_id,
                )
            ).where(m.postings.c.job_id.in_(chunk))
        ).mappings()
        for row in rows:
            source = row["configured_source_id"]
            if not _valid_id(source):
                normalized = row["normalized"]
                attributes = (normalized.get("attributes")
                              if isinstance(normalized, dict) else None)
                candidate = (attributes.get("source_id")
                             if isinstance(attributes, dict) else None)
                source = candidate if _valid_id(candidate) else None
            if source:
                lineage_sources[row["job_id"]].add(source)
            else:
                unresolved_observations.add(row["job_id"])
            observed_jobs.add(row["job_id"])
    job_rows = {}
    for offset in range(0, len(ids), _QUERY_CHUNK):
        chunk = ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(select(m.jobs.c.id, m.jobs.c.attributes).where(
                m.jobs.c.id.in_(chunk))).mappings():
            job_rows[row["id"]] = row["attributes"]
    resolved = {}
    for job_id in ids:
        if job_id in observed_jobs:
            sources = lineage_sources.get(job_id, set())
            if job_id in unresolved_observations or len(sources) != 1:
                resolved[job_id] = "UNKNOWN"
            else:
                resolved[job_id] = next(iter(sources))
        else:
            attributes = job_rows.get(job_id)
            candidate = attributes.get("source_id") if isinstance(attributes, dict) else None
            resolved[job_id] = candidate if _valid_id(candidate) else "UNKNOWN"
    return resolved


def _match_lineage(connection, profile_id, start, end):
    """Read immutable campaign match captures inside the window."""
    snapshots = connection.execute(
        select(
            m.selected_search_match_snapshots.c.id,
            m.selected_search_match_snapshots.c.search_profile_id,
            m.selected_search_match_snapshots.c.evaluated_at,
        ).where(m.selected_search_match_snapshots.c.profile_id == profile_id)
    ).mappings().all()
    in_window = []
    for snapshot in snapshots:
        moment = _parse_utc(snapshot["evaluated_at"])
        campaign_id = snapshot["search_profile_id"]
        if not _in_window(moment, start, end) or not _valid_id(campaign_id):
            continue
        in_window.append({
            "id": snapshot["id"], "campaign_id": campaign_id, "moment": moment,
        })
    batches = defaultdict(int)
    captured = defaultdict(dict)
    qualified = defaultdict(dict)
    by_snapshot = defaultdict(list)
    for snapshot in in_window:
        batches[snapshot["campaign_id"]] += 1
        by_snapshot[snapshot["campaign_id"]].append(snapshot)
    snapshot_ids = [snapshot["id"] for snapshot in in_window]
    results_by_snapshot = defaultdict(list)
    for offset in range(0, len(snapshot_ids), _QUERY_CHUNK):
        chunk = snapshot_ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(
            select(
                m.selected_search_match_results.c.snapshot_id,
                m.selected_search_match_results.c.job_id,
                m.selected_search_match_results.c.score,
            ).where(m.selected_search_match_results.c.snapshot_id.in_(chunk))
        ).mappings():
            results_by_snapshot[row["snapshot_id"]].append(row)
    job_ids = set()
    for snapshot in in_window:
        campaign_id = snapshot["campaign_id"]
        for row in results_by_snapshot.get(snapshot["id"], ()):
            job_id = row["job_id"]
            if not _valid_id(job_id):
                continue
            score = row["score"]
            if (isinstance(score, bool) or not isinstance(score, (int, float))
                    or not math.isfinite(score)):
                continue
            job_ids.add(job_id)
            key = (snapshot["moment"], snapshot["id"])
            prior = captured[campaign_id].get(job_id)
            if prior is None or key < prior["_key"]:
                captured[campaign_id][job_id] = {
                    "job_id": job_id,
                    "evaluated_at": snapshot["moment"].isoformat(timespec="microseconds"),
                    "score": float(score),
                    "_key": key,
                }
            if score >= _QUALIFIED_MATCH_MIN_SCORE:
                prior = qualified[campaign_id].get(job_id)
                if prior is None or key < prior["_key"]:
                    qualified[campaign_id][job_id] = {
                        "job_id": job_id,
                        "evaluated_at": snapshot["moment"].isoformat(timespec="microseconds"),
                        "score": float(score),
                        "_key": key,
                    }
    return {
        "batches": dict(batches),
        "captured": captured,
        "qualified": qualified,
    }


def _application_lineage(connection, profile_id, application_ids):
    """Resolve each application's explicit campaign receipt deterministically."""
    lineage = {}
    if not application_ids:
        return lineage
    receipts = defaultdict(list)
    for offset in range(0, len(application_ids), _QUERY_CHUNK):
        chunk = application_ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(
            select(
                m.audit.c.id,
                m.audit.c.entity_id,
                m.audit.c.payload,
                m.audit.c.timestamp,
            ).where(
                m.audit.c.entity_id.in_(chunk),
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )
        ).mappings():
            receipts[row["entity_id"]].append(row)
    for application_id in application_ids:
        candidates = []
        timestamp_invalid = False
        for row in receipts.get(application_id, ()):
            payload = row["payload"]
            if not isinstance(payload, dict):
                continue
            config = payload.get("preparation_config")
            if not isinstance(config, dict) or "campaign_id" not in config:
                continue
            raw_campaign = config.get("campaign_id")
            if raw_campaign is None:
                continue
            moment = _parse_utc(row["timestamp"])
            if moment is None:
                timestamp_invalid = True
                continue
            raw_document_version = payload.get("document_version")
            if ("document_version" not in payload
                    or type(raw_document_version) is not int
                    or raw_document_version < 0):
                document_version = 0
                version_invalid = True
            else:
                document_version = raw_document_version
                version_invalid = False
            version = config.get("campaign_configuration_version")
            version = (version if isinstance(version, str)
                       and _CONFIGURATION_VERSION.fullmatch(version) else None)
            candidates.append({
                "campaign_id": raw_campaign if _valid_id(raw_campaign) else None,
                "valid": _valid_id(raw_campaign),
                "version": version,
                "moment": moment,
                "document_version": document_version,
                "version_invalid": version_invalid,
                "timestamp": _canonical(row["timestamp"]),
                "row_id": row["id"],
            })
        if timestamp_invalid:
            lineage[application_id] = {
                "campaign_id": None, "status": "INVALID",
                "configuration_version": None,
            }
        elif not candidates:
            lineage[application_id] = {
                "campaign_id": None, "status": "MISSING",
                "configuration_version": None,
            }
        else:
            newest_moment = max(candidate["moment"] for candidate in candidates)
            at_newest_moment = [
                candidate for candidate in candidates
                if candidate["moment"] == newest_moment
            ]
            if any(candidate["version_invalid"] for candidate in at_newest_moment):
                lineage[application_id] = {
                    "campaign_id": None, "status": "INVALID",
                    "configuration_version": None,
                }
                continue
            newest_version = max(
                candidate["document_version"] for candidate in at_newest_moment
            )
            winning = [
                candidate for candidate in at_newest_moment
                if candidate["document_version"] == newest_version
            ]
            if any(not candidate["valid"] for candidate in winning):
                lineage[application_id] = {
                    "campaign_id": None, "status": "INVALID",
                    "configuration_version": None,
                }
                continue
            campaign_ids = {candidate["campaign_id"] for candidate in winning}
            if len(campaign_ids) != 1:
                lineage[application_id] = {
                    "campaign_id": None, "status": "AMBIGUOUS",
                    "configuration_version": None,
                }
            else:
                versions = {candidate["version"] for candidate in winning}
                lineage[application_id] = {
                    "campaign_id": next(iter(campaign_ids)),
                    "status": "ATTRIBUTED",
                    "configuration_version": (
                        next(iter(versions)) if len(versions) == 1 else None
                    ),
                }
    return lineage


def _durable_target(payload, *, profile_id, application_id, entity_id):
    """Validate one event-time target recorded by the audit snapshot writer."""
    if not isinstance(payload, dict):
        return None
    context = payload.get("application_context")
    if (not isinstance(context, dict)
            or set(context) != {"profile_id", "application_id", "target"}
            or any(not isinstance(value, str) or not value or len(value) > 128
                   for value in context.values())
            or context["profile_id"] != profile_id
            or context["application_id"] != application_id
            or context["target"] not in _DURABLE_TARGETS):
        return None
    if entity_id not in {
            application_id,
            identity("application-tracking", profile_id, application_id),
    }:
        return None
    return context["target"]


def _application_targets(connection, profile_id, application_ids):
    """Resolve each application target from its newest durable event context."""
    if not application_ids:
        return {}
    entities = {}
    for application_id in application_ids:
        entities[application_id] = application_id
        entities[identity(
            "application-tracking", profile_id, application_id,
        )] = application_id
    entity_ids = list(entities)
    contexts = defaultdict(list)
    for offset in range(0, len(entity_ids), _QUERY_CHUNK):
        chunk = entity_ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(
            select(
                m.audit.c.id,
                m.audit.c.entity_id,
                m.audit.c.payload,
                m.audit.c.timestamp,
            ).where(
                m.audit.c.entity_id.in_(chunk),
                m.audit.c.action.in_(_TARGET_CONTEXT_ACTIONS),
            )
        ).mappings():
            application_id = entities[row["entity_id"]]
            moment = _parse_utc(row["timestamp"])
            if moment is None:
                continue
            target = _durable_target(
                row["payload"], profile_id=profile_id,
                application_id=application_id, entity_id=row["entity_id"],
            )
            if target is not None:
                contexts[application_id].append((moment, target))
    targets = {}
    for application_id in application_ids:
        candidates = contexts.get(application_id)
        if not candidates:
            targets[application_id] = _UNKNOWN_TARGET
            continue
        newest = max(moment for moment, _ in candidates)
        at_newest = {
            target for moment, target in candidates if moment == newest
        }
        targets[application_id] = (
            next(iter(at_newest)) if len(at_newest) == 1 else _UNKNOWN_TARGET
        )
    return targets


def _application_events(connection, profile_id, apps_by_id, start, end):
    """Load explicit user-reported pipeline and resume-outcome stage events."""
    raw_events = []
    if not apps_by_id:
        return raw_events
    entities = {
        identity("application-tracking", profile_id, application_id): application_id
        for application_id in apps_by_id
    }
    entity_ids = list(entities)
    for offset in range(0, len(entity_ids), _QUERY_CHUNK):
        chunk = entity_ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(
            select(
                m.audit.c.id,
                m.audit.c.entity_id,
                m.audit.c.payload,
                m.audit.c.timestamp,
            ).where(
                m.audit.c.entity_id.in_(chunk),
                m.audit.c.action == "APPLICATION_PIPELINE_STATUS",
            )
        ).mappings():
            payload = row["payload"]
            if not isinstance(payload, dict):
                continue
            status = payload.get("status")
            attribution = payload.get("attribution")
            stage = _STATUS_STAGES.get(status)
            if stage is None or attribution not in _USER_ATTRIBUTIONS:
                continue
            moment = _parse_utc(row["timestamp"])
            if not _in_window(moment, start, end):
                continue
            application_id = entities[row["entity_id"]]
            durable_target = _durable_target(
                payload, profile_id=profile_id,
                application_id=application_id, entity_id=row["entity_id"],
            )
            raw_events.append({
                "application_id": application_id,
                "record_kind": "PIPELINE_STATUS",
                "kind": status,
                "stage": stage,
                "moment": moment,
                "occurred_at": moment.isoformat(timespec="microseconds"),
                "attribution": attribution,
                "target": durable_target or _UNKNOWN_TARGET,
                "raw_id": row["id"],
            })
    bindings = connection.execute(
        select(resume_outcome_bindings.c.id, resume_outcome_bindings.c.application_id).where(
            resume_outcome_bindings.c.profile_id == profile_id,
            resume_outcome_bindings.c.retracted_at.is_(None),
        )
    ).mappings().all()
    binding_to_application = {
        row["id"]: row["application_id"] for row in bindings
        if row["application_id"] in apps_by_id
    }
    binding_ids = list(binding_to_application)
    for offset in range(0, len(binding_ids), _QUERY_CHUNK):
        chunk = binding_ids[offset:offset + _QUERY_CHUNK]
        for row in connection.execute(
            select(
                resume_outcome_events.c.id,
                resume_outcome_events.c.binding_id,
                resume_outcome_events.c.kind,
                resume_outcome_events.c.observed_at,
            ).where(resume_outcome_events.c.binding_id.in_(chunk),
                    resume_outcome_events.c.retracted_at.is_(None))
        ).mappings():
            stage = _OUTCOME_STAGES.get(row["kind"])
            if stage is None:
                continue
            moment = _parse_utc(row["observed_at"])
            if not _in_window(moment, start, end):
                continue
            raw_events.append({
                "application_id": binding_to_application[row["binding_id"]],
                "record_kind": "OBSERVED_OUTCOME",
                "kind": row["kind"],
                "stage": stage,
                "moment": moment,
                "occurred_at": moment.isoformat(timespec="microseconds"),
                "attribution": "USER_REPORTED",
                # Resume-outcome rows have no durable event-time target field;
                # retain the observation without guessing from the current row.
                "target": _UNKNOWN_TARGET,
                "raw_id": row["id"],
            })
    return raw_events


def _public_event(event, configuration_version):
    return {
        "event_id": event["raw_id"],
        "application_id": event["application_id"],
        "record_kind": event["record_kind"],
        "kind": event["kind"],
        "occurred_at": event["occurred_at"],
        "attribution": event["attribution"],
        "target": event["target"],
        "campaign_configuration_version": configuration_version,
    }


def _public_run(event):
    run = event["run"]
    return {
        **{field: run.get(field) for field in (
            "run_id", "finished_at", "status", "results", "new_jobs", "duplicates",
        )},
        "campaign_configuration_version": _configuration_version(event["snapshot"]),
    }


def _bounded(records):
    if len(records) <= _MAX_DRILLDOWN_RECORDS:
        return list(records), False
    return list(records[:_MAX_DRILLDOWN_RECORDS]), True


def campaign_analytics(store, profile_id, *, start_at=None, end_at=None):
    """Summarize discovery and explicitly lineaged funnel stages for one profile."""
    start = _bound_datetime(start_at)
    end = _bound_datetime(end_at)
    if start is not None and end is not None and start > end:
        raise ValueError("CAMPAIGN_ANALYTICS_WINDOW_INVALID")
    store.profile(profile_id)

    with store.engine.connect() as connection:
        history = _history_rows(connection, profile_id)
        application_rows = [dict(row) for row in connection.execute(
            select(
                m.applications.c.id,
                m.applications.c.job_id,
                m.applications.c.state,
                m.applications.c.created_at,
                m.applications.c.profile_version,
                m.applications.c.document_version,
            ).where(m.applications.c.profile_id == profile_id)
        ).mappings()]
        apps_by_id = {row["id"]: row for row in application_rows}
        for row in application_rows:
            row["created_moment"] = _parse_utc(row["created_at"])
            row["created_iso"] = _canonical(row["created_at"])
        application_ids = sorted(apps_by_id)
        lineage = _application_lineage(connection, profile_id, application_ids)
        application_targets = _application_targets(
            connection, profile_id, application_ids,
        )
        job_ids = {row["job_id"] for row in application_rows if _valid_id(row["job_id"])}
        match_lineage = _match_lineage(connection, profile_id, start, end)
        for campaign_results in (match_lineage["captured"], match_lineage["qualified"]):
            for results in campaign_results.values():
                job_ids.update(results)
        job_sources = _job_source_resolution(connection, job_ids)
        stage_events = _application_events(connection, profile_id, apps_by_id, start, end)
        current_campaign_names = {
            row["id"]: row["name"] for row in connection.execute(
                select(m.search_profiles.c.id, m.search_profiles.c.name).where(
                    m.search_profiles.c.profile_id == profile_id,
                )
            ).mappings()
        }

    # Historical configurations and the latest captured name are preserved from
    # every recorded run for the campaign, independent of the requested window.
    configurations = defaultdict(dict)
    group_configurations = defaultdict(dict)
    window_group_configurations = defaultdict(dict)
    version_configurations = defaultdict(dict)
    group_source_labels = {}
    campaign_names = {}
    all_time_names = {}
    group_names = {}
    window_group_names = {}
    for event in history:
        campaign_id = event["campaign_id"]
        snapshot = event["snapshot"]
        if campaign_id is None or snapshot is None:
            continue
        encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
        configurations[campaign_id][encoded] = snapshot
        group = (campaign_id, event["source"])
        group_configurations[group][encoded] = snapshot
        if version := _configuration_version(snapshot):
            version_configurations[(campaign_id, version)][encoded] = snapshot
        if event["source_label"]:
            group_source_labels[group] = event["source_label"]
        if _in_window(event["moment"], start, end):
            window_group_configurations[group][encoded] = snapshot
        if snapshot.get("name"):
            all_time_names[campaign_id] = snapshot.get("name")
            group_names[group] = snapshot.get("name")
            if _in_window(event["moment"], start, end):
                campaign_names[campaign_id] = snapshot.get("name")
                window_group_names[group] = snapshot.get("name")
    for campaign_id, name in all_time_names.items():
        campaign_names.setdefault(campaign_id, name)
    for campaign_id, name in current_campaign_names.items():
        campaign_names.setdefault(campaign_id, name)

    buckets = {}

    def bucket(campaign_id, source):
        key = (campaign_id, source)
        if key not in buckets:
            buckets[key] = {
                "runs": [],
                "matches": [],
                "match_results": 0,
                "applications": [],
                "responses": [],
                "interviews": [],
                "offers": [],
                "rejections": [],
                "withdrawals": [],
                "raw_events": 0,
                "application_versions": set(),
                "outcome_app_ids": set(),
                "window_app_ids": set(),
            }
        return buckets[key]

    for event in history:
        if not _in_window(event["moment"], start, end):
            continue
        bucket(event["campaign_id"], event["source"])["runs"].append(event)

    for campaign_id, results in match_lineage["captured"].items():
        for job_id, record in results.items():
            source = job_sources.get(job_id, "UNKNOWN")
            bucket(campaign_id, source)["match_results"] += 1
    for campaign_id, results in match_lineage["qualified"].items():
        for job_id, record in results.items():
            source = job_sources.get(job_id, "UNKNOWN")
            bucket(campaign_id, source)["matches"].append({
                "job_id": job_id,
                "evaluated_at": record["evaluated_at"],
                "score": record["score"],
            })
    campaign_batches = match_lineage["batches"]
    for campaign_id, count in campaign_batches.items():
        if count > 0 and not any(key[0] == campaign_id for key in buckets):
            bucket(campaign_id, "UNKNOWN")

    for row in application_rows:
        if not _in_window(row["created_moment"], start, end):
            continue
        campaign_id = lineage[row["id"]]["campaign_id"]
        job_id = row["job_id"]
        source = job_sources.get(job_id, "UNKNOWN") if _valid_id(job_id) else "UNKNOWN"
        entry = bucket(campaign_id, source)
        entry["applications"].append({
            "application_id": row["id"],
            "job_id": job_id,
            "created_at": row["created_iso"],
            "state": row["state"],
            "target": application_targets[row["id"]],
            "lineage_status": lineage[row["id"]]["status"],
            "campaign_configuration_version":
                lineage[row["id"]]["configuration_version"],
            "_sort": (row["created_moment"], row["id"]),
        })
        entry["window_app_ids"].add(row["id"])
        entry["application_versions"].add(lineage[row["id"]]["configuration_version"])

    deduplicated = defaultdict(dict)
    for event in stage_events:
        application_id = event["application_id"]
        application = apps_by_id.get(application_id)
        if application is None:
            continue
        campaign_id = lineage[application_id]["campaign_id"]
        job_id = application["job_id"]
        source = job_sources.get(job_id, "UNKNOWN") if _valid_id(job_id) else "UNKNOWN"
        entry = bucket(campaign_id, source)
        entry["raw_events"] += 1
        stage_key = (application_id, event["stage"])
        ordering = (event["moment"], event["raw_id"])
        previous = deduplicated[(campaign_id, source)].get(stage_key)
        if previous is None or ordering < previous[0]:
            deduplicated[(campaign_id, source)][stage_key] = (ordering, event)
        if event["stage"] in {"offer", "rejection", "withdrawal"}:
            entry["outcome_app_ids"].add(application_id)

    stage_fields = {
        "response": "responses",
        "interview": "interviews",
        "offer": "offers",
        "rejection": "rejections",
        "withdrawal": "withdrawals",
    }
    for key, entry in buckets.items():
        for (application_id, stage), (_, event) in deduplicated.get(key, {}).items():
            version = lineage[application_id]["configuration_version"]
            entry[stage_fields[stage]].append(_public_event(
                event, version,
            ))
            entry["application_versions"].add(version)

    reports = []
    for (campaign_id, source), entry in sorted(
            buckets.items(), key=lambda item: (item[0][0] or "", item[0][1])):
        events = entry["runs"]
        known_counts = [run["run"]["new_jobs"] for run in events
                        if type(run["run"].get("new_jobs")) is int
                        and run["run"]["new_jobs"] >= 0]
        by_day = defaultdict(list)
        for event in events:
            if event["moment"] is None:
                day = "UNKNOWN"
            else:
                day = event["moment"].date().isoformat()
            by_day[day].append(event["run"].get("new_jobs"))
        sample_size = len(events)
        known_new_jobs = sum(known_counts)
        time_series = []
        for day, counts in sorted(by_day.items()):
            known = [count for count in counts
                     if type(count) is int and count >= 0]
            time_series.append({
                "date": day,
                "search_runs": len(counts),
                "runs_with_new_job_counts": len(known),
                "known_new_jobs": sum(known),
                "discovered_jobs": sum(known) if len(known) == len(counts) else None,
            })
        batches = campaign_batches.get(campaign_id, 0) if campaign_id else 0
        qualified_known = campaign_id is not None and batches > 0
        group = (campaign_id, source)
        if window_group_configurations.get(group):
            report_configurations = window_group_configurations[group]
        elif group_configurations.get(group):
            report_configurations = group_configurations[group]
        else:
            report_configurations = configurations.get(campaign_id, {}) if campaign_id else {}
        report_configurations = dict(report_configurations)
        for version in sorted(entry["application_versions"] - {None}):
            report_configurations.update(version_configurations.get((campaign_id, version), {}))
        report_name = (
            window_group_names.get(group)
            or group_names.get(group)
            or (campaign_names.get(campaign_id) if campaign_id else None)
        )
        if report_name is None and campaign_id is not None:
            report_name = current_campaign_names.get(campaign_id)
        matches = sorted(entry["matches"],
                         key=lambda item: (item["evaluated_at"], item["job_id"]))
        applications = sorted(entry["applications"],
                              key=lambda item: item["_sort"])
        responses = sorted(entry["responses"],
                           key=lambda item: (item["occurred_at"], item["application_id"],
                                             item["record_kind"], item["kind"]))
        interviews = sorted(entry["interviews"],
                            key=lambda item: (item["occurred_at"], item["application_id"],
                                              item["record_kind"], item["kind"]))
        offers = sorted(entry["offers"],
                        key=lambda item: (item["occurred_at"], item["application_id"],
                                          item["record_kind"], item["kind"]))
        rejections = sorted(entry["rejections"],
                            key=lambda item: (item["occurred_at"], item["application_id"],
                                              item["record_kind"], item["kind"]))
        withdrawals = sorted(entry["withdrawals"],
                             key=lambda item: (item["occurred_at"], item["application_id"],
                                               item["record_kind"], item["kind"]))
        # Use the same deduplicated records as the funnel so daily totals
        # reconcile with drill-through, including days without discovery runs.
        daily = {row["date"]: row for row in time_series}
        for field, records, timestamp in (
            ("qualified_matches", matches, "evaluated_at"),
            ("applications", applications, "created_at"),
            ("responses", responses, "occurred_at"),
            ("interviews", interviews, "occurred_at"),
            ("offers", offers, "occurred_at"),
            ("rejections", rejections, "occurred_at"),
            ("withdrawals", withdrawals, "occurred_at"),
        ):
            for record in records:
                moment = _parse_utc(record[timestamp])
                day = moment.date().isoformat() if moment else "UNKNOWN"
                row = daily.setdefault(day, {
                    "date": day, "search_runs": 0,
                    "runs_with_new_job_counts": 0, "known_new_jobs": 0,
                    "discovered_jobs": None,
                })
                row[field] = row.get(field, 0) + 1
        fields = ("qualified_matches", "applications", "responses", "interviews",
                  "offers", "rejections", "withdrawals")
        for row in daily.values():
            for field in fields:
                row.setdefault(field, 0)
        time_series = [daily[day] for day in sorted(daily)]
        public_applications = [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in applications
        ]
        outcome_app_ids = {record["application_id"] for records in
                           (offers, rejections, withdrawals) for record in records}
        unknown_outcomes = [
            item for item in public_applications
            if item["application_id"] not in outcome_app_ids
        ]
        outcome_unknown = len(unknown_outcomes)
        local_only = {
            "applications": sum(
                1 for item in public_applications if item.get("target") == "MOCK"
            ),
            "responses": sum(
                1 for item in responses if item.get("target") == "MOCK"
            ),
            "interviews": sum(
                1 for item in interviews if item.get("target") == "MOCK"
            ),
            "outcomes": {
                "offers": sum(1 for item in offers if item.get("target") == "MOCK"),
                "rejections": sum(
                    1 for item in rejections if item.get("target") == "MOCK"
                ),
                "withdrawals": sum(
                    1 for item in withdrawals if item.get("target") == "MOCK"
                ),
                "unknown": sum(
                    1 for item in unknown_outcomes
                    if item.get("target") == "MOCK"
                ),
            },
        }
        drilldown_runs, truncated_runs = _bounded(events)
        drilldown_matches, truncated_matches = _bounded(matches)
        drilldown_applications, truncated_apps = _bounded(public_applications)
        drilldown_responses, truncated_responses = _bounded(responses)
        drilldown_interviews, truncated_interviews = _bounded(interviews)
        drilldown_offers, truncated_offers = _bounded(offers)
        drilldown_rejections, truncated_rejections = _bounded(rejections)
        drilldown_withdrawals, truncated_withdrawals = _bounded(withdrawals)
        drilldown_unknown_outcomes, truncated_unknown_outcomes = _bounded(
            unknown_outcomes,
        )
        has_funnel = bool(batches or applications or responses or interviews
                          or offers or rejections or withdrawals)
        if sample_size == 0 and not has_funnel:
            continue
        if campaign_id is None:
            coverage = "UNATTRIBUTED"
        elif has_funnel:
            coverage = "DISCOVERY_AND_FUNNEL"
        elif sample_size > 0:
            coverage = "DISCOVERY_ONLY"
        else:
            coverage = "UNATTRIBUTED"
        reports.append({
            "campaign_id": campaign_id,
            "campaign_name": report_name,
            "source": source,
            **({"source_label": group_source_labels[group]} if group in group_source_labels else {}),
            "sample_sizes": {
                "search_runs": sample_size,
                "runs_with_new_job_counts": len(known_counts),
                "runs_missing_new_job_counts": sample_size - len(known_counts),
                "match_batches": batches,
                "match_results": entry["match_results"],
                "applications": len(applications),
                "raw_application_events": entry["raw_events"],
                "deduplicated_application_events":
                    len(responses) + len(interviews) + len(offers)
                    + len(rejections) + len(withdrawals),
                "outcome_unknown": outcome_unknown,
            },
            "known_new_jobs": known_new_jobs,
            "discovered_jobs": (
                None if sample_size == 0
                else known_new_jobs if len(known_counts) == sample_size else None
            ),
            "qualified_matches": len(matches) if qualified_known else None,
            "applications": len(applications),
            "responses": len(responses),
            "interviews": len(interviews),
            "outcomes": {
                "offers": len(offers),
                "rejections": len(rejections),
                "withdrawals": len(withdrawals),
                "unknown": outcome_unknown,
            },
            "local_only": local_only,
            "configurations": sorted(
                report_configurations.values(),
                key=lambda item: (item.get("updated_at", ""), item.get("name", "")),
            ) if campaign_id else [],
            "time_series": time_series,
            "attribution_coverage": coverage,
            "drilldown": {
                "search_runs": [_public_run(event) for event in drilldown_runs],
                "search_runs_truncated": truncated_runs,
                "qualified_matches": drilldown_matches,
                "applications": drilldown_applications,
                "responses": drilldown_responses,
                "interviews": drilldown_interviews,
                "outcomes": {
                    "offers": drilldown_offers,
                    "rejections": drilldown_rejections,
                    "withdrawals": drilldown_withdrawals,
                    "unknown": drilldown_unknown_outcomes,
                },
                "truncated": any((
                    truncated_matches, truncated_apps, truncated_responses,
                    truncated_interviews, truncated_offers, truncated_rejections,
                    truncated_withdrawals, truncated_unknown_outcomes,
                )),
            },
        })

    return {
        "profile_id": profile_id,
        "window": {"start_at": _bound(start_at), "end_at": _bound(end_at)},
        "campaigns": reports,
        "limitations": list(_LIMITATIONS),
    }


__all__ = ["campaign_analytics"]
