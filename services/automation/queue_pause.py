"""MJ-REQ-153 durable per-queue and per-company pause gates."""
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled, require_global_switch,
)
from services.discovery.pause import (
    COMPANY_PAUSED_CODE, is_company_paused, paused_company_ids,
)


class QueuePaused(Exception):
    """A queued operation reached a durable per-queue pause boundary."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


QUEUE_PAUSE_CODES = frozenset({
    "AUTOMATION_AI_PROCESSING_DISABLED",
    "AUTOMATION_APPLICATION_PREP_DISABLED",
    "AUTOMATION_DOCUMENT_GENERATION_DISABLED",
    COMPANY_PAUSED_CODE,
})

_QUEUE_SWITCHES = {
    "AI_EVALUATE_QUEUED": ("ai_processing_enabled",),
    "PREPARE": ("application_prep_enabled", "document_generation_enabled"),
}
QUEUE_PAUSE_KINDS = frozenset(_QUEUE_SWITCHES)
RESUME_COLLECTION_CHECKPOINT = "resume_collection_checkpoint"
RESUME_PREPARE_CHECKPOINT = "resume_prepare_checkpoint"
INTERNAL_RESUME_CHECKPOINTS = frozenset({
    RESUME_COLLECTION_CHECKPOINT, RESUME_PREPARE_CHECKPOINT,
})


def _profile_id(kind, entity_id, params):
    if isinstance(entity_id, str) and entity_id:
        return entity_id
    if isinstance(params, dict):
        profile_id = params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            return profile_id
    return None


def queue_pause_reason_for_profile(profile, kind):
    """Return the first disabled switch code for a queue kind, or None."""
    switches = _QUEUE_SWITCHES.get(kind)
    if switches is None or not isinstance(profile, dict):
        return None
    for switch_name in switches:
        try:
            require_global_switch(profile, switch_name)
        except GlobalAutomationSwitchDisabled as error:
            return error.code
    return None


def _operation_company_id(connection, params):
    if not isinstance(params, dict):
        return None
    company_id = params.get("company_id")
    if isinstance(company_id, str) and company_id:
        return company_id
    job_id = params.get("job_id")
    if isinstance(job_id, str) and job_id:
        resolved = connection.execute(
            select(m.jobs.c.company_id).where(m.jobs.c.id == job_id)
        ).scalar_one_or_none()
        if isinstance(resolved, str) and resolved:
            return resolved
    application_id = params.get("application_id")
    if isinstance(application_id, str) and application_id:
        resolved = connection.execute(
            select(m.jobs.c.company_id)
            .join(m.applications, m.applications.c.job_id == m.jobs.c.id)
            .where(m.applications.c.id == application_id)
        ).scalar_one_or_none()
        if isinstance(resolved, str) and resolved:
            return resolved
    return None


def _batch_operation_company_ids(connection, rows):
    job_ids = set()
    app_ids = set()
    for row in rows:
        params = row["params"] if isinstance(row["params"], dict) else {}
        if isinstance(params.get("company_id"), str) and params["company_id"]:
            continue
        if isinstance(params.get("job_id"), str) and params["job_id"]:
            job_ids.add(params["job_id"])
        elif isinstance(params.get("application_id"), str) and params["application_id"]:
            app_ids.add(params["application_id"])
    job_companies = {}
    if job_ids:
        for job_id, company_id in connection.execute(
            select(m.jobs.c.id, m.jobs.c.company_id).where(m.jobs.c.id.in_(sorted(job_ids)))
        ):
            job_companies[job_id] = company_id
    app_companies = {}
    if app_ids:
        for app_id, company_id in connection.execute(
            select(m.applications.c.id, m.jobs.c.company_id)
            .join(m.jobs, m.applications.c.job_id == m.jobs.c.id)
            .where(m.applications.c.id.in_(sorted(app_ids)))
        ):
            app_companies[app_id] = company_id
    resolved = []
    for row in rows:
        params = row["params"] if isinstance(row["params"], dict) else {}
        company_id = params.get("company_id")
        if isinstance(company_id, str) and company_id:
            resolved.append(company_id)
        elif isinstance(params.get("job_id"), str) and params["job_id"]:
            resolved.append(job_companies.get(params["job_id"]))
        elif isinstance(params.get("application_id"), str) and params["application_id"]:
            resolved.append(app_companies.get(params["application_id"]))
        else:
            resolved.append(None)
    return resolved


def queue_pause_reason(store, connection, kind, entity_id, params):
    """Resolve profile switch and company-wide pause state for a queued operation."""
    if kind not in _QUEUE_SWITCHES:
        return None
    profile_id = _profile_id(kind, entity_id, params)
    if profile_id is not None:
        try:
            profile = store.profile(profile_id, connection=connection)
        except NoResultFound:
            profile = None
        if profile is not None:
            reason = queue_pause_reason_for_profile(profile, kind)
            if reason is not None:
                return reason
    company_id = _operation_company_id(connection, params)
    if company_id is not None and is_company_paused(connection, company_id):
        return COMPANY_PAUSED_CODE
    return None


def _stored_profile_preferences(connection, profile_id):
    contact = connection.execute(select(m.profile_versions.c.contact).join(
        m.profiles, m.profiles.c.id == m.profile_versions.c.profile_id,
    ).where(
        m.profiles.c.id == profile_id,
        m.profile_versions.c.version == m.profiles.c.version,
    )).scalar_one_or_none()
    if not isinstance(contact, dict):
        return None
    preferences = contact.get("preferences")
    return preferences if isinstance(preferences, dict) else {}


def filter_paused_queue_rows(connection, rows):
    """Drop queued rows whose preparation/AI queue or company is currently paused."""
    if not rows:
        return rows
    eligible_rows = [row for row in rows if row["kind"] in _QUEUE_SWITCHES]
    company_ids_by_row = _batch_operation_company_ids(connection, eligible_rows) if eligible_rows else []
    paused_companies = paused_company_ids(connection, company_ids_by_row)
    eligible_idx = 0
    cache = {}
    result = []
    for row in rows:
        kind = row["kind"]
        if kind not in _QUEUE_SWITCHES:
            result.append(row)
            continue
        row_company_id = company_ids_by_row[eligible_idx]
        eligible_idx += 1
        if row_company_id is not None and row_company_id in paused_companies:
            continue
        profile_id = _profile_id(kind, row["entity_id"], row["params"])
        if profile_id is None:
            result.append(row)
            continue
        if profile_id not in cache:
            preferences = _stored_profile_preferences(connection, profile_id)
            cache[profile_id] = (
                {"preferences": preferences} if preferences is not None else None
            )
        profile = cache[profile_id]
        if (profile is not None
                and queue_pause_reason_for_profile(profile, kind) is not None):
            continue
        result.append(row)
    return result
