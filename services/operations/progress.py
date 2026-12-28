"""Validated durable progress updates and a content-minimizing operation read model."""
import hashlib
import json
import math
import re

from sqlalchemy import select, text, update

from packages.persistence import models as m
from packages.persistence.store import now
from packages.domain.operation_errors import (
    OPERATION_ERROR_CATEGORIES, operation_error_category, validate_operation_error_category,
)


_STEP_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_RECOVERY_KEYS = {"action", "reason_code", "next_step", "retry_after_seconds", "retryable", "error_category"}
_RECOVERY_ACTIONS = {"RETRY", "RESUME", "RECONCILE", "MANUAL_REVIEW", "NONE"}
_PUBLIC_RECOVERY_REASONS = frozenset({
    "OPERATION_TIMEOUT", "QUEUE_TIMEOUT", "NETWORK_ERROR", "HTTP_STATUS_ERROR",
    "DNS_TIMEOUT", "DNS_BUSY", "DNS_FAILED", "FETCH_DEADLINE", "TRANSPORT_TRANSIENT",
    "SOURCE_RATE_LIMITED", "SOURCE_TIMEOUT", "SOURCE_NETWORK_ERROR", "SOURCE_TIME_LIMIT",
    "SOURCE_SERVER_ERROR", "AI_PROVIDER_NOT_SENT_RETRYABLE",
})
_PUBLIC_OPERATION_PARAM_KEYS = frozenset({
    "active_intent_key", "admission_digest", "admitted_at", "ai_evaluation_run_id",
    "aggregator_bootstrap_pending_sha256", "aggregator_bootstrap_version",
    "application_channel_fanout", "application_channel_route_ids",
    "application_id", "base_revision_id", "base_version",
    "browser_admission_binding",
    "campaign_configuration_version", "campaign_id", "campaign_snapshot",
    "collection_contract", "context", "cover_letter_length",
    "cover_letter_story_ids", "cover_letter_story_job_fingerprint",
    "cover_letter_style", "comparator_version", "db_scope_digest",
    "dispatch_priority",
    "discovery_request_id", "discovery_request_revision",
    "document_language", "execution_mode", "expected_job_fingerprint",
    "expected_profile_version", "expected_role_lens_version", "extractor_version",
    "fetch_mode", "fingerprint", "include_resume_contact", "input_fingerprint",
    "job_id", "manual", "max_pages", "method", "monitoring_revision",
    "monitoring_source_id", "native_posting_id", "parent_attempt_count", "parent_max_pages",
    "parent_operation_id", "preparation_priority", "profile_id", "profile_ids",
    "profile_version", "provider", "queued_at", "request_id", "rescore_only",
    "resume_id", "resume_sha256", "resume_story_ids",
    "resume_story_job_fingerprint", "retry_of", "role_lens_id", "route_id",
    "route_mode", "run_contract_version", "scheduled_for", "scheduler",
    "search_profile_id", "snapshot_digest", "source_id", "source_language", "submit",
    "target_profile_version", "target_sha256", "target_version",
    "tailor_fact_ids", "tailor_resume", "tailored_document_id", "tenant",
    "trigger_job_id", "trigger_reason", "upload_id", "upload_sha256",
})
_DROP = object()
_PUBLIC_CAMPAIGN_SNAPSHOT_KEYS = frozenset({
    "id", "name", "criteria", "source_ids", "updated_at",
})
_PUBLIC_CAMPAIGN_CRITERIA_KEYS = frozenset({
    "include_titles", "exclude_titles", "required_keywords", "optional_keywords",
    "excluded_keywords", "exact_phrases", "technology_aliases", "required_skills",
    "optional_skills", "excluded_skills", "company_include", "company_exclude",
    "remote", "work_arrangements", "countries", "states", "cities", "remote_regions",
    "remote_residence_state", "employment_types", "experience_levels", "salary_min",
    "salary_max", "salary_period", "salary_known_only", "salary_unknown_allowed",
    "date_window", "date_start", "date_end", "clearance_levels",
    "exclude_clearance_required", "excluded_work_authorization_flags",
    "excluded_conditions", "max_travel_percent", "radius_miles", "radius_latitude",
    "radius_longitude", "job_filters", "scheduler", "campaign_configuration",
})
_PUBLIC_CAMPAIGN_CONFIGURATION_KEYS = frozenset({
    "schema_version", "configuration_version", "document_policy",
    "automation_policy", "limits",
})
_PUBLIC_DOCUMENT_POLICY_KEYS = frozenset({"mode", "require_user_review"})
_PUBLIC_AUTOMATION_POLICY_KEYS = frozenset({
    "allow_scheduled_discovery", "require_user_review", "external_submission_enabled",
})
_PUBLIC_CAMPAIGN_LIMIT_KEYS = frozenset({"hourly", "daily", "company"})
_PUBLIC_SCHEDULER_KEYS = frozenset({"enabled", "interval_seconds", "window"})
_PUBLIC_SCHEDULER_WINDOW_KEYS = frozenset({"time_zone", "start_local", "end_local"})
_PUBLIC_JOB_FILTER_KEYS = frozenset({
    "q", "remote_type", "provider", "sort", "title", "company", "location",
    "salary_min", "salary_max", "salary_period", "salary_policy", "min_match_score",
    "experience_level", "posted_within_days", "employment_type", "skill",
    "education_requirement", "clearance_level", "ats_provider", "job_source_id",
    "application_link_status", "application_pipeline_status", "application_capability",
    "include_dismissed", "include_blacklisted", "arrangement_basis",
})
_PUBLIC_CONTAINMENT_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PUBLIC_PREPARATION_PRIORITY_KEYS = frozenset({
    "policy", "tier", "queue_priority", "match_score", "freshness_band",
    "enqueued_at", "timestamp_source", "timestamp_kind", "timestamp_state",
})
_PUBLIC_COLLECTION_CONTRACT_KEYS = frozenset({
    "expected_count", "tail_key", "expected_tail", "required_item_fields",
})
_PUBLIC_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_ERROR_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
_TERMINAL_STATES = {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED", "DISCARDED"}
_TRANSITIONS = {
    "QUEUED": {"QUEUED", "RUNNING", "CANCELLED", "BLOCKED"},
    "RUNNING": {"RUNNING", *_TERMINAL_STATES},
}


def _validate_code(value, label, *, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _ERROR_CODE.fullmatch(value):
        raise ValueError(f"{label}_INVALID")
    return value


def _sanitize_recovery_metadata(value):
    if not isinstance(value, dict) or set(value) - _RECOVERY_KEYS or len(value) > len(_RECOVERY_KEYS):
        raise ValueError("RECOVERY_METADATA_INVALID")
    cleaned = {}
    if "error_category" in value:
        cleaned["error_category"] = validate_operation_error_category(value["error_category"])
    if "action" in value:
        action = value["action"]
        if not isinstance(action, str) or action not in _RECOVERY_ACTIONS:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["action"] = action
    for key in ("reason_code", "next_step"):
        if key in value:
            cleaned[key] = _validate_code(value[key], "RECOVERY_METADATA")
    if "retry_after_seconds" in value:
        delay = value["retry_after_seconds"]
        if type(delay) is not int or not 0 <= delay <= 86400:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["retry_after_seconds"] = delay
    if "retryable" in value:
        if type(value["retryable"]) is not bool:
            raise ValueError("RECOVERY_METADATA_INVALID")
        cleaned["retryable"] = value["retryable"]
    return cleaned


def _recovery_summary(value):
    metadata = value if isinstance(value, dict) else {}
    action = metadata.get("action")
    reason = metadata.get("reason_code")
    if action and reason:
        return f"{action}: {reason}"
    return action or reason or ""


def _public_scalar(value):
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return _DROP


def _public_containment_param(key, value):
    """Project only the safe scalar containment identities with strict types."""
    if key == "discovery_request_id":
        if type(value) is str and _PUBLIC_CONTAINMENT_REQUEST_ID.fullmatch(value):
            return value
        return _DROP
    if key == "discovery_request_revision":
        if type(value) is int and 1 <= value <= 1_000_000:
            return value
        return _DROP
    if key == "native_posting_id":
        if type(value) is int and 1 <= value <= (1 << 63) - 1:
            return value
        return _DROP
    return _public_criteria_value(value)


def _public_params_digest(value):
    """Match the canonical digest used by internal containment bindings."""
    try:
        return hashlib.sha256(json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def _public_criteria_value(value):
    if isinstance(value, list):
        cleaned = []
        for item in value:
            scalar = _public_scalar(item)
            if scalar is not _DROP:
                cleaned.append(scalar)
        return cleaned
    return _public_scalar(value)


def _public_mapping(value, keys):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in keys:
            continue
        item = _public_criteria_value(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_campaign_configuration(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_CAMPAIGN_CONFIGURATION_KEYS:
            continue
        if key == "document_policy":
            item = _public_mapping(raw, _PUBLIC_DOCUMENT_POLICY_KEYS)
        elif key == "automation_policy":
            item = _public_mapping(raw, _PUBLIC_AUTOMATION_POLICY_KEYS)
        elif key == "limits":
            item = _public_mapping(raw, _PUBLIC_CAMPAIGN_LIMIT_KEYS)
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_scheduler(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_SCHEDULER_KEYS:
            continue
        if key == "window":
            item = _public_mapping(raw, _PUBLIC_SCHEDULER_WINDOW_KEYS)
        else:
            item = _public_scalar(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_technology_aliases(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for canonical, aliases in value.items():
        if type(canonical) is not str or not isinstance(aliases, list):
            continue
        cleaned[canonical] = [
            item for item in aliases if type(item) is str
        ]
    return cleaned


def _public_campaign_criteria(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_CAMPAIGN_CRITERIA_KEYS:
            continue
        if key == "campaign_configuration":
            item = _public_campaign_configuration(raw)
        elif key == "scheduler":
            item = _public_scheduler(raw)
        elif key == "job_filters":
            item = _public_mapping(raw, _PUBLIC_JOB_FILTER_KEYS)
        elif key == "technology_aliases":
            item = _public_technology_aliases(raw)
        else:
            item = _public_criteria_value(raw)
        if item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_campaign_snapshot(value):
    if not isinstance(value, dict):
        return _DROP
    cleaned = {}
    for key, raw in value.items():
        if key not in _PUBLIC_CAMPAIGN_SNAPSHOT_KEYS:
            continue
        if key == "criteria":
            item = _public_campaign_criteria(raw)
        elif key == "source_ids":
            item = ([identifier for identifier in raw if type(identifier) is str]
                    if isinstance(raw, list) else None)
        elif type(raw) is str:
            item = raw
        else:
            item = None
        if item is not None and item is not _DROP:
            cleaned[key] = item
    return cleaned


def _public_preparation_priority(value):
    from services.matching.preparation_priority import POLICY, public_priority_scalar

    cleaned = _public_mapping(value, _PUBLIC_PREPARATION_PRIORITY_KEYS)
    if cleaned is _DROP:
        return _DROP
    tier = cleaned.get("tier")
    if "tier" in cleaned and (type(tier) is not int or not 0 <= tier <= 5):
        del cleaned["tier"]
    for key in ("queue_priority", "enqueued_at"):
        if key in cleaned:
            item = public_priority_scalar(key, cleaned[key])
            if item is None:
                del cleaned[key]
            else:
                cleaned[key] = item
    enums = {
        "policy": {POLICY},
        "freshness_band": {"FRESH", "RECENT", "AGING", "STALE", "UNKNOWN"},
        "timestamp_source": {"attributes.reported_posted_at",
                             "attributes.reported_posted_at_raw", "job.posted_at",
                             "attributes.first_seen_at", "job.created_at", "UNKNOWN"},
        "timestamp_kind": {"POSTED", "FIRST_SEEN", "CREATED", "UNKNOWN"},
        "timestamp_state": {"KNOWN", "INVALID", "FUTURE", "UNKNOWN"},
    }
    for key, allowed in enums.items():
        if key in cleaned and (type(cleaned[key]) is not str or cleaned[key] not in allowed):
            del cleaned[key]
    if "match_score" in cleaned:
        score = cleaned["match_score"]
        if score is not None and (type(score) not in (int, float) or not 0 <= score <= 100):
            del cleaned["match_score"]
    return cleaned


def _public_collection_contract(value):
    if not isinstance(value, dict):
        return _DROP
    # Tail values and field names are caller supplied and can contain PII.
    # Only the bounded count has a safe, independently verifiable type.
    count = value.get("expected_count")
    if type(count) is int and 0 <= count <= 100_000:
        return {"expected_count": count}
    return {}


def _public_browser_admission_binding(value):
    if not isinstance(value, dict):
        return _DROP
    version = value.get("version")
    digest = value.get("digest")
    db_digest = value.get("db_scope_digest")
    if (type(version) is not int
            or type(digest) is not str or _PUBLIC_HEX64.fullmatch(digest) is None
            or type(db_digest) is not str or _PUBLIC_HEX64.fullmatch(db_digest) is None):
        return _DROP
    return {"version": version, "digest": digest, "db_scope_digest": db_digest}


def _public_recovery_metadata(value):
    """Project only validated recovery metadata fields; drop private or invalid values."""
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    action = value.get("action")
    if type(action) is str and action in _RECOVERY_ACTIONS:
        cleaned["action"] = action
    reason = value.get("reason_code")
    if type(reason) is str and (reason in _PUBLIC_RECOVERY_REASONS
                               or reason in OPERATION_ERROR_CATEGORIES
                               or re.fullmatch(r"SOURCE_HTTP_5[0-9]{2}", reason)):
        cleaned["reason_code"] = reason
    category = value.get("error_category")
    if type(category) is str and category in OPERATION_ERROR_CATEGORIES:
        cleaned["error_category"] = category
    delay = value.get("retry_after_seconds")
    if type(delay) is int and 0 <= delay <= 86400:
        cleaned["retry_after_seconds"] = delay
    retryable = value.get("retryable")
    if type(retryable) is bool:
        cleaned["retryable"] = retryable
    return cleaned


def operation_public_record(row):
    """Preserve the legacy record shape using only verified safe fields."""
    result = dict(row)
    params = result.get("params")
    public_params = {}
    if isinstance(params, dict):
        for key, value in params.items():
            if key not in _PUBLIC_OPERATION_PARAM_KEYS:
                continue
            if key == "campaign_snapshot":
                item = _public_campaign_snapshot(value)
            elif key == "preparation_priority":
                item = _public_preparation_priority(value)
            elif key == "collection_contract":
                item = _public_collection_contract(value)
            elif key == "browser_admission_binding":
                item = _public_browser_admission_binding(value)
            else:
                item = _public_containment_param(key, value)
            if item is not _DROP:
                public_params[key] = item
    result["params"] = public_params
    # Hash only the emitted allowlisted projection; raw parameter integrity
    # bindings remain internal and are never exposed on ordinary readbacks.
    result["public_params_sha256"] = (
        _public_params_digest(public_params) if isinstance(params, dict) else None)
    metadata = _public_recovery_metadata(result.get("recovery_metadata"))
    result["recovery_metadata"] = metadata
    error = result.get("error")
    if error is not None and not (type(error) is str and _PUBLIC_ERROR_TOKEN.fullmatch(error)):
        result["error"] = None
    current_step = result.get("current_step")
    if current_step is not None and (
        type(current_step) is not str or not _STEP_CODE.fullmatch(current_step)
    ):
        result["current_step"] = None
    category = metadata.get("error_category")
    result["error_category"] = (category if type(category) is str and category in OPERATION_ERROR_CATEGORIES
                                else operation_error_category(result.get("error")))
    if result.get("state") in {"COMPLETED", "CANCELLED"}:
        result["error_category"] = None
    return result


def _read_model(row, *, job_id=None):
    from services.matching.preparation_priority import public_priority
    priority = public_priority(row, now() if row["state"] == "QUEUED" else row["started_at"] or now())
    metadata = _sanitize_recovery_metadata(operation_public_record(row)["recovery_metadata"] or {})
    current_step = row["current_step"]
    if current_step is not None and (
        not isinstance(current_step, str) or not _STEP_CODE.fullmatch(current_step)
    ):
        current_step = None
    result = {
        "operation_id": row["id"],
        "operation_type": row["kind"],
        "entity_id": row["entity_id"],
        "state": row["state"],
        "current_step": current_step,
        "progress": row["progress"],
        "started_at": row["started_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "next_attempt_at": row["next_attempt_at"],
        "retry_count": row["retry_count"],
        "recovery_summary": _recovery_summary(metadata),
        "error_category": operation_public_record(row)["error_category"],
        **({"preparation_priority": priority} if priority is not None else {}),
    }
    if (row.get("kind") == "PREPARE" and isinstance(job_id, str)
            and 0 < len(job_id) <= 128 and job_id.isprintable()):
        result["job_id"] = job_id
    return result


def operation_progress_read_model(row, *, job_id=None):
    """Project a persisted operation row to safe progress fields."""
    return _read_model(row, job_id=job_id)


def get_operation_progress(store, operation_id):
    """Read one operation's safe status fields without params, errors, or metadata."""
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    with store.engine.connect() as connection:
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one_or_none()
    if row is None:
        raise ValueError("OPERATION_NOT_FOUND")
    return operation_progress_read_model(row)


def operation_progress_read_model(row, *, job_id=None):
    """Project a persisted operation row to safe progress fields."""
    return _read_model(row, job_id=job_id)


def record_operation_progress(store, operation_id, *, current_step, progress, state=None,
                              error=None, retry_count=None, recovery_metadata=None):
    """Persist monotonic progress and validated lifecycle metadata atomically."""
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    if current_step is not None and (not isinstance(current_step, str)
                                     or not _STEP_CODE.fullmatch(current_step)):
        raise ValueError("CURRENT_STEP_INVALID")
    if type(progress) is not int or not 0 <= progress <= 100:
        raise ValueError("PROGRESS_INVALID")
    if state is not None and (
        not isinstance(state, str) or state not in _TERMINAL_STATES | {"QUEUED", "RUNNING"}
    ):
        raise ValueError("OPERATION_STATE_INVALID")
    if error is not None:
        _validate_code(error, "OPERATION_ERROR")
    if retry_count is not None and (type(retry_count) is not int or retry_count < 0):
        raise ValueError("RETRY_COUNT_INVALID")
    clean_metadata = None if recovery_metadata is None else _sanitize_recovery_metadata(recovery_metadata)

    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
        if row is None:
            raise ValueError("OPERATION_NOT_FOUND")
        row = dict(row)
        if row["state"] in _TERMINAL_STATES:
            raise ValueError("OPERATION_TERMINAL")
        next_state = row["state"] if state is None else state
        if row["kind"] == "MANUAL_AUTH" and next_state in _TERMINAL_STATES:
            raise ValueError("MANUAL_AUTH_REQUIRES_OWNER_RELEASE")
        if next_state not in _TRANSITIONS.get(row["state"], set()):
            raise ValueError("OPERATION_TRANSITION_INVALID")
        if progress < row["progress"]:
            raise ValueError("PROGRESS_REGRESSION")
        next_retry_count = row["retry_count"] if retry_count is None else retry_count
        if next_retry_count < row["retry_count"]:
            raise ValueError("RETRY_COUNT_REGRESSION")
        if next_state == "COMPLETED" and progress != 100:
            raise ValueError("COMPLETED_PROGRESS_INVALID")

        next_step = row["current_step"] if current_step is None else current_step
        values = {
            "current_step": next_step,
            "progress": progress,
            "state": next_state,
            "updated_at": timestamp,
            "retry_count": next_retry_count,
        }
        if error is not None:
            values["error"] = error
        elif next_state == "COMPLETED":
            values["error"] = None
        if clean_metadata is not None:
            metadata = dict(clean_metadata)
            existing = row["recovery_metadata"]
            if isinstance(existing, dict) and "manual_auth_owner" in existing:
                metadata["manual_auth_owner"] = existing["manual_auth_owner"]
            values["recovery_metadata"] = metadata
        if next_state == "RUNNING" and row["started_at"] is None:
            values["started_at"] = timestamp
        if next_state in _TERMINAL_STATES:
            values["completed_at"] = timestamp
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.state == row["state"],
        ).values(**values))
        updated = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        store._audit(connection, operation_id, "OPERATION_PROGRESS_UPDATED", {
            "state": next_state,
            "current_step": next_step,
            "progress": progress,
            "retry_count": next_retry_count,
            # Older persisted metadata has not passed this update's validation.
            "recovery_summary": _recovery_summary(_public_recovery_metadata(clean_metadata)),
        })
    return _read_model(updated)


def record_running_operation_progress(store, operation_id, *, attempt_count, current_step, progress):
    """Persist a worker step only while its exact running lease still owns the row.

    Unlike the compatibility helper above, this worker boundary cannot change
    lifecycle state or lease. The attempt, cancellation, state, lease deadline,
    and monotonic progress are all part of the conditional write itself.
    """
    if not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128:
        raise ValueError("OPERATION_ID_INVALID")
    if type(attempt_count) is not int or attempt_count < 1:
        raise ValueError("ATTEMPT_COUNT_INVALID")
    if current_step is not None and (not isinstance(current_step, str)
                                     or not _STEP_CODE.fullmatch(current_step)):
        raise ValueError("CURRENT_STEP_INVALID")
    if type(progress) is not int or not 0 <= progress <= 100:
        raise ValueError("PROGRESS_INVALID")

    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name == "postgresql":
            connection.execute(text(
                "SELECT set_config('lock_timeout', "
                "CAST(LEAST(NULLIF(setting, '0')::integer, :budget) AS text), true) "
                "FROM pg_settings WHERE name = 'lock_timeout'"
            ), {"budget": 100})
        locked_row = connection.execute(select(m.operations.c.id).where(
            m.operations.c.id == operation_id).with_for_update()).scalar_one_or_none()
        if locked_row is None:
            return False
        # Sample only after any database serialization or row-lock wait, so a
        # lease that expired while this transaction waited cannot authorize a
        # progress write.
        timestamp = now()
        changed = connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.attempt_count == attempt_count,
            m.operations.c.state == "RUNNING",
            m.operations.c.cancel_requested.is_(False),
            m.operations.c.lease_expires_at.is_not(None),
            m.operations.c.lease_expires_at > timestamp,
            m.operations.c.progress <= progress,
        ).values(current_step=current_step, progress=progress, updated_at=timestamp))
        if changed.rowcount != 1:
            return False
        updated = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        store._audit(connection, operation_id, "OPERATION_PROGRESS_UPDATED", {
            "state": "RUNNING",
            "current_step": current_step,
            "progress": progress,
            "retry_count": updated["retry_count"],
        })
    return True


__all__ = ["get_operation_progress", "operation_progress_read_model", "record_operation_progress",
           "record_running_operation_progress"]
