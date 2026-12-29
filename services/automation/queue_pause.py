"""MJ-REQ-153 durable per-queue and per-company pause gates."""
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled, require_global_switch,
)
from services.discovery.pause import (
    COMPANY_PAUSED_CODE, discovery_operation_company_ids, is_company_paused,
    paused_company_ids,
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
    "AUTOMATION_COMPANY_DISCOVERY_DISABLED",
    COMPANY_PAUSED_CODE,
})

_QUEUE_SWITCHES = {
    "DISCOVER": ("discovery_enabled",),
    "AI_EVALUATE_QUEUED": ("ai_processing_enabled",),
    "PREPARE": ("application_prep_enabled", "document_generation_enabled"),
    "RESUME_EXTRACT_QUEUED": ("document_generation_enabled",),
    "UPLOADED_RESUME_COMPARE_QUEUED": ("document_generation_enabled",),
    "COMPANY_SOURCE_REFRESH": ("company_discovery_enabled",),
    "COMPANY_DISCOVER": ("company_discovery_enabled",),
}
# Discovery shares the outbox filter but has its own source/search claim lifecycle.
QUEUE_PAUSE_KINDS = frozenset(_QUEUE_SWITCHES) - {"DISCOVER"}
RESUME_COLLECTION_CHECKPOINT = "resume_collection_checkpoint"
RESUME_PREPARE_CHECKPOINT = "resume_prepare_checkpoint"
INTERNAL_RESUME_CHECKPOINTS = frozenset({
    RESUME_COLLECTION_CHECKPOINT, RESUME_PREPARE_CHECKPOINT,
})


def _profile_ids(kind, entity_id, params):
    """Resolve profile bindings without mistaking resume/source IDs for profiles."""
    params = params if isinstance(params, dict) else {}
    profile_ids = set()
    if kind in {"AI_EVALUATE_QUEUED", "PREPARE"}:
        for profile_id in (params.get("profile_id"), entity_id):
            if isinstance(profile_id, str) and profile_id:
                profile_ids.add(profile_id)
    elif kind in {"RESUME_EXTRACT_QUEUED", "UPLOADED_RESUME_COMPARE_QUEUED"}:
        profile_id = params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            profile_ids.add(profile_id)
    elif kind in {"DISCOVER", "COMPANY_SOURCE_REFRESH", "COMPANY_DISCOVER"}:
        profile_id = entity_id if kind == "DISCOVER" else params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            profile_ids.add(profile_id)
        listed = params.get("profile_ids")
        if isinstance(listed, list):
            profile_ids.update(
                item for item in listed if isinstance(item, str) and item
            )
        if kind == "COMPANY_SOURCE_REFRESH":
            verification = params.get("verification")
            if isinstance(verification, dict):
                profile_id = verification.get("profile_id")
                if isinstance(profile_id, str) and profile_id:
                    profile_ids.add(profile_id)
    return sorted(profile_ids)


def typed_route_profile_is_stale(store, operation, *, connection=None):
    """Keep typed route revocation visible ahead of a switch pause refusal."""
    params = operation["params"] if isinstance(operation.get("params"), dict) else {}
    if operation.get("kind") != "COMPANY_DISCOVER" or not any(
            key in params for key in ("verified_route_intent_id",
                                      "verified_route_intent_fingerprint")):
        return False
    profile_id = params.get("profile_id")
    profile_version = params.get("profile_version")
    if not isinstance(profile_id, str) or not profile_id or type(profile_version) is not int:
        return True
    if connection is not None:
        current_version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id,
        )).scalar_one_or_none()
        return current_version != profile_version
    try:
        profile = store.profile(profile_id)
    except NoResultFound:
        return True
    return profile.get("version") != profile_version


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


def _ai_batch_job_ids(candidate_states, snapshot):
    job_ids = set()
    if isinstance(candidate_states, dict):
        job_ids.update(jid for jid in candidate_states if isinstance(jid, str) and jid)
    if isinstance(snapshot, dict):
        raw_ids = snapshot.get("job_ids")
        if isinstance(raw_ids, list):
            job_ids.update(jid for jid in raw_ids if isinstance(jid, str) and jid)
        for key in ("candidates", "jobs"):
            items = snapshot.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        for id_key in ("job_id", "id"):
                            val = item.get(id_key)
                            if isinstance(val, str) and val:
                                job_ids.add(val)
    return job_ids


def _ai_batch_company_ids(connection, operation_id):
    if not isinstance(operation_id, str) or not operation_id:
        return set()
    batch = connection.execute(
        select(
            m.ai_evaluation_batches.c.candidate_states,
            m.ai_evaluation_batches.c.snapshot,
        ).where(m.ai_evaluation_batches.c.id == operation_id)
    ).mappings().one_or_none()
    if batch is None:
        return set()
    job_ids = _ai_batch_job_ids(batch["candidate_states"], batch["snapshot"])
    if not job_ids:
        return set()
    return {
        cid for cid in connection.execute(
            select(m.jobs.c.company_id).where(m.jobs.c.id.in_(sorted(job_ids)))
        ).scalars()
        if isinstance(cid, str) and cid
    }


def _batch_operation_company_ids(connection, rows):
    job_ids = set()
    app_ids = set()
    ai_op_ids = set()
    discovery_companies = {}
    for index, row in enumerate(rows):
        if row["kind"] in {"DISCOVER", "COMPANY_SOURCE_REFRESH", "COMPANY_DISCOVER"}:
            params = row["params"] if isinstance(row["params"], dict) else {}
            discovery_companies[index] = discovery_operation_company_ids(
                connection, row["kind"], row["entity_id"], params,
            )
    for row in rows:
        params = row["params"] if isinstance(row["params"], dict) else {}
        if isinstance(params.get("company_id"), str) and params["company_id"]:
            continue
        if isinstance(params.get("job_id"), str) and params["job_id"]:
            job_ids.add(params["job_id"])
        elif isinstance(params.get("application_id"), str) and params["application_id"]:
            app_ids.add(params["application_id"])
        elif row["kind"] == "AI_EVALUATE_QUEUED":
            op_id = row.get("id") if hasattr(row, "get") else row["id"]
            if isinstance(op_id, str) and op_id:
                ai_op_ids.add(op_id)
    ai_op_jobs = {}
    if ai_op_ids:
        for batch in connection.execute(
            select(
                m.ai_evaluation_batches.c.id,
                m.ai_evaluation_batches.c.candidate_states,
                m.ai_evaluation_batches.c.snapshot,
            ).where(m.ai_evaluation_batches.c.id.in_(sorted(ai_op_ids)))
        ).mappings():
            b_jobs = _ai_batch_job_ids(batch["candidate_states"], batch["snapshot"])
            if b_jobs:
                ai_op_jobs[batch["id"]] = b_jobs
                job_ids.update(b_jobs)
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
    for index, row in enumerate(rows):
        params = row["params"] if isinstance(row["params"], dict) else {}
        company_id = params.get("company_id")
        if index in discovery_companies:
            resolved.append(discovery_companies[index])
        elif isinstance(company_id, str) and company_id:
            resolved.append({company_id})
        elif isinstance(params.get("job_id"), str) and params["job_id"]:
            cid = job_companies.get(params["job_id"])
            resolved.append({cid} if cid else set())
        elif isinstance(params.get("application_id"), str) and params["application_id"]:
            cid = app_companies.get(params["application_id"])
            resolved.append({cid} if cid else set())
        elif row["kind"] == "AI_EVALUATE_QUEUED":
            op_id = row.get("id") if hasattr(row, "get") else row["id"]
            b_jobs = ai_op_jobs.get(op_id, ())
            resolved.append({job_companies[jid] for jid in b_jobs if job_companies.get(jid)})
        else:
            resolved.append(set())
    return resolved


def queue_pause_reason(store, connection, kind, entity_id, params, *, operation_id=None):
    """Resolve profile switch and company-wide pause state for a queued operation."""
    if kind not in QUEUE_PAUSE_KINDS:
        return None
    for profile_id in _profile_ids(kind, entity_id, params):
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
    if kind == "AI_EVALUATE_QUEUED" and operation_id is not None:
        batch_companies = _ai_batch_company_ids(connection, operation_id)
        if batch_companies and paused_company_ids(connection, batch_companies):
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
    """Keep paused profile queues and companies out of dispatch."""
    if not rows:
        return rows
    eligible_rows = [row for row in rows if row["kind"] in _QUEUE_SWITCHES]
    company_sets_by_row = _batch_operation_company_ids(connection, eligible_rows) if eligible_rows else []
    all_company_ids = {cid for cset in company_sets_by_row for cid in cset}
    paused_companies = paused_company_ids(connection, all_company_ids)
    eligible_idx = 0
    cache = {}
    result = []
    for row in rows:
        kind = row["kind"]
        if kind not in _QUEUE_SWITCHES:
            result.append(row)
            continue
        row_company_ids = company_sets_by_row[eligible_idx]
        eligible_idx += 1
        if typed_route_profile_is_stale(None, row, connection=connection):
            result.append(row)
            continue
        if row_company_ids and (row_company_ids & paused_companies):
            continue
        profile_ids = _profile_ids(kind, row["entity_id"], row["params"])
        if not profile_ids:
            result.append(row)
            continue
        paused = False
        for profile_id in profile_ids:
            if profile_id not in cache:
                preferences = _stored_profile_preferences(connection, profile_id)
                cache[profile_id] = (
                    {"preferences": preferences} if preferences is not None else None
                )
            profile = cache[profile_id]
            if (profile is not None
                    and queue_pause_reason_for_profile(profile, kind) is not None):
                paused = True
                break
        if paused:
            continue
        result.append(row)
    return result
