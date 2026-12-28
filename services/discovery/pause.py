"""MJ-REQ-153 pause gates for DISCOVER operations, shared by claim, worker and scheduler."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import now
from services.automation.global_switches import discovery_profile_enabled


class DiscoveryPaused(Exception):
    """A DISCOVER operation reached a durable pause boundary."""

    def __init__(self, code="SAVED_SEARCH_PAUSED"):
        super().__init__(code)
        self.code = code


COMPANY_PAUSED_CODE = "COMPANY_PAUSED"
COMPANY_AUTOMATION_PAUSE_ACTION = "COMPANY_AUTOMATION_PAUSE_STATE"
DISCOVERY_PAUSE_CODES = frozenset({
    "AUTOMATION_DISCOVERY_DISABLED", "SOURCE_PAUSED", "SAVED_SEARCH_PAUSED",
    COMPANY_PAUSED_CODE,
})


def _latest_company_pause_row(connection, company_id):
    return connection.execute(
        select(m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp)
        .where(
            m.audit.c.action == COMPANY_AUTOMATION_PAUSE_ACTION,
            m.audit.c.entity_id == company_id,
        )
        .order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
        .limit(1)
    ).mappings().one_or_none()


def company_pause_state(connection, company_id):
    """Return durable company-wide pause state without mutating source/application state."""
    if not isinstance(company_id, str) or not company_id:
        return {
            "company_id": company_id,
            "paused": False,
            "revision": 0,
            "reason": None,
            "updated_at": None,
        }
    row = _latest_company_pause_row(connection, company_id)
    if row is None:
        return {
            "company_id": company_id,
            "paused": False,
            "revision": 0,
            "reason": None,
            "updated_at": None,
        }
    payload = row["payload"]
    if not isinstance(payload, dict) or type(payload.get("paused")) is not bool:
        # Fail closed if a persisted pause receipt exists but is malformed.
        return {
            "company_id": company_id,
            "paused": True,
            "revision": 0,
            "reason": "COMPANY_PAUSE_STATE_INVALID",
            "updated_at": row["timestamp"],
        }
    revision = payload.get("revision")
    reason = payload.get("reason")
    return {
        "company_id": company_id,
        "paused": payload["paused"],
        "revision": revision if type(revision) is int and revision >= 0 else 0,
        "reason": reason if isinstance(reason, str) else None,
        "updated_at": payload.get("updated_at") if isinstance(payload.get("updated_at"), str) else row["timestamp"],
    }


def is_company_paused(connection, company_id):
    """True when company-wide automation pause is active (fail-closed on malformed row)."""
    if not isinstance(company_id, str) or not company_id:
        return False
    return bool(company_pause_state(connection, company_id)["paused"])


def paused_company_ids(connection, company_ids):
    """Return the subset of company_ids whose latest durable pause state is paused."""
    cleaned = sorted({cid for cid in company_ids if isinstance(cid, str) and cid})
    if not cleaned:
        return set()
    rows = connection.execute(
        select(m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp, m.audit.c.id)
        .where(
            m.audit.c.action == COMPANY_AUTOMATION_PAUSE_ACTION,
            m.audit.c.entity_id.in_(cleaned),
        )
        .order_by(m.audit.c.entity_id.asc(), m.audit.c.timestamp.desc(), m.audit.c.id.desc())
    ).mappings()
    paused = set()
    seen = set()
    for row in rows:
        cid = row["entity_id"]
        if cid in seen:
            continue
        seen.add(cid)
        payload = row["payload"]
        if not isinstance(payload, dict) or type(payload.get("paused")) is not bool:
            paused.add(cid)
        elif payload["paused"]:
            paused.add(cid)
    return paused


def application_company_pause_reason(connection, application_id):
    """Return COMPANY_PAUSED while the application's owning company is paused."""
    if not isinstance(application_id, str) or not application_id:
        return None
    company_id = connection.execute(
        select(m.jobs.c.company_id)
        .join(m.applications, m.applications.c.job_id == m.jobs.c.id)
        .where(m.applications.c.id == application_id)
    ).scalar_one_or_none()
    if isinstance(company_id, str) and company_id and is_company_paused(connection, company_id):
        return COMPANY_PAUSED_CODE
    return None


def _next_monotonic_timestamp(previous_timestamp):
    stamp = now()
    if not isinstance(previous_timestamp, str) or not previous_timestamp:
        return stamp
    try:
        current_dt = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
        prev_dt = datetime.fromisoformat(previous_timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return stamp
    if current_dt <= prev_dt:
        current_dt = prev_dt + timedelta(microseconds=1)
        return current_dt.isoformat()
    return stamp


def set_company_paused(store, company_id, paused, *, reason=None, expected_revision=None):
    """Persist a company-wide pause or resume event without losing source/queue/app state."""
    if not isinstance(company_id, str) or not company_id.strip() or len(company_id) > 128:
        raise ValueError("COMPANY_ID_INVALID")
    if type(paused) is not bool:
        raise ValueError("COMPANY_PAUSE_VALUE_INVALID")
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > 500:
            raise ValueError("COMPANY_PAUSE_REASON_INVALID")
        reason = reason.strip() or None
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise ValueError("COMPANY_PAUSE_REVISION_INVALID")
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        company = connection.execute(
            select(m.companies.c.id).where(m.companies.c.id == company_id).with_for_update()
        ).scalar_one_or_none()
        if company is None:
            raise ValueError("COMPANY_NOT_FOUND")
        current = company_pause_state(connection, company_id)
        if expected_revision is not None and current["revision"] != expected_revision:
            raise ValueError("COMPANY_PAUSE_REVISION_CONFLICT")
        stamp = _next_monotonic_timestamp(current["updated_at"])
        revision = current["revision"] + 1
        payload = {
            "company_id": company_id,
            "paused": paused,
            "previous_paused": current["paused"],
            "revision": revision,
            "reason": reason,
            "updated_at": stamp,
        }
        connection.execute(
            m.audit.insert().values(
                id=uuid4().hex,
                entity_id=company_id,
                action=COMPANY_AUTOMATION_PAUSE_ACTION,
                payload=payload,
                timestamp=stamp,
            )
        )
        return dict(payload)


def pause_company(store, company_id, *, reason=None, expected_revision=None):
    """Pause all company sources and queued company-scoped automation actions."""
    return set_company_paused(
        store, company_id, True, reason=reason, expected_revision=expected_revision,
    )


def resume_company(store, company_id, *, reason=None, expected_revision=None):
    """Resume company-wide automation without discarding preserved source/queue/app state."""
    return set_company_paused(
        store, company_id, False, reason=reason, expected_revision=expected_revision,
    )


def _discover_company_ids(connection, params):
    company_ids = set()
    direct = params.get("company_id")
    if isinstance(direct, str) and direct:
        company_ids.add(direct)
    source_id = params.get("source_id")
    if isinstance(source_id, str) and source_id:
        for cid in connection.execute(
            select(m.company_sources.c.company_id).where(
                m.company_sources.c.collector_source_id == source_id,
            )
        ).scalars():
            if isinstance(cid, str) and cid:
                company_ids.add(cid)
    return company_ids


def saved_search_pause_reason(connection, params):
    """Return SAVED_SEARCH_PAUSED while a queued DISCOVER names a disabled saved search."""
    if not isinstance(params, dict):
        return None
    search_profile_id = params.get("search_profile_id")
    if not isinstance(search_profile_id, str) or not search_profile_id:
        return None
    search_enabled = connection.execute(select(m.search_profiles.c.enabled).where(
        m.search_profiles.c.id == search_profile_id)).scalar_one_or_none()
    if search_enabled is not None and not search_enabled:
        return "SAVED_SEARCH_PAUSED"
    return None


def _company_discover_company_ids(connection, entity_id, params):
    company_ids = set()
    if isinstance(params, dict):
        direct = params.get("company_id")
        if isinstance(direct, str) and direct:
            company_ids.add(direct)
        resolution = params.get("resolution")
        if isinstance(resolution, dict):
            resolved_cid = resolution.get("company_id")
            if isinstance(resolved_cid, str) and resolved_cid:
                company_ids.add(resolved_cid)
        for source_key in ("fixture_source_id", "monitoring_source_id"):
            source_id = params.get(source_key)
            if isinstance(source_id, str) and source_id:
                cid = connection.execute(
                    select(m.company_sources.c.company_id).where(
                        m.company_sources.c.id == source_id,
                    )
                ).scalar_one_or_none()
                if isinstance(cid, str) and cid:
                    company_ids.add(cid)
    if isinstance(entity_id, str) and entity_id:
        source_cid = connection.execute(
            select(m.company_sources.c.company_id).where(
                m.company_sources.c.id == entity_id,
            )
        ).scalar_one_or_none()
        if isinstance(source_cid, str) and source_cid:
            company_ids.add(source_cid)
        else:
            company_ids.add(entity_id)
    return company_ids


def discovery_operation_company_ids(connection, kind, entity_id, params):
    """Resolve the company scope of a discovery operation for pause dispatch gates."""
    params = params if isinstance(params, dict) else {}
    if kind == "DISCOVER":
        return _discover_company_ids(connection, params)
    if kind == "COMPANY_DISCOVER":
        return _company_discover_company_ids(connection, entity_id, params)
    if kind == "COMPANY_SOURCE_REFRESH":
        source_id = (
            params.get("source_id")
            if isinstance(params.get("source_id"), str) and params.get("source_id")
            else entity_id
        )
        if isinstance(source_id, str) and source_id:
            company_id = connection.execute(
                select(m.company_sources.c.company_id).where(
                    m.company_sources.c.id == source_id,
                )
            ).scalar_one_or_none()
            if isinstance(company_id, str) and company_id:
                return {company_id}
    return set()


def discovery_switch_pause_reason(store, connection, entity_id, params):
    """Return the profile Discovery switch code for a DISCOVER binding, or None."""
    params = params if isinstance(params, dict) else {}
    profile_ids = {entity_id}
    listed = params.get("profile_ids")
    if isinstance(listed, list):
        profile_ids.update(pid for pid in listed if isinstance(pid, str) and pid)
    for profile_id in sorted(pid for pid in profile_ids if isinstance(pid, str) and pid):
        try:
            profile = store.profile(profile_id, connection=connection)
        except NoResultFound:
            # Unknown profiles keep the existing worker validation outcome.
            continue
        if not discovery_profile_enabled(profile):
            return "AUTOMATION_DISCOVERY_DISABLED"
    return None


def _company_discover_paused_source(connection, params):
    """Return SOURCE_PAUSED when a source bound to company discovery is paused."""
    params = params if isinstance(params, dict) else {}
    source_ids = set()
    for key in ("monitoring_source_id", "fixture_source_id", "company_source_id"):
        source_id = params.get(key)
        if isinstance(source_id, str) and source_id:
            source_ids.add(source_id)
    request_id = params.get("discovery_request_id")
    if isinstance(request_id, str) and request_id:
        request = connection.execute(select(
            m.company_discovery_requests.c.company_id,
            m.company_discovery_requests.c.company_source_id,
            m.company_discovery_requests.c.domain_evidence,
        ).where(
            m.company_discovery_requests.c.id == request_id,
        )).mappings().one_or_none()
        if request is not None:
            company_id = request["company_id"]
            company_source_id = request["company_source_id"]
            if isinstance(company_source_id, str) and company_source_id:
                source_ids.add(company_source_id)
            evidence = request["domain_evidence"]
            if isinstance(evidence, list):
                for item in evidence:
                    if not isinstance(item, dict):
                        continue
                    receipt = item.get("receipt")
                    native = receipt.get("native") if isinstance(receipt, dict) else None
                    if not isinstance(native, dict):
                        continue
                    provider = native.get("provider")
                    tenant = native.get("tenant")
                    if not (isinstance(company_id, str) and company_id
                            and isinstance(provider, str) and provider
                            and isinstance(tenant, str) and tenant):
                        continue
                    source_ids.update(
                        source_id for source_id in connection.execute(
                            select(m.company_sources.c.id).where(
                                m.company_sources.c.company_id == company_id,
                                m.company_sources.c.provider == provider,
                                m.company_sources.c.tenant == tenant,
                            )
                        ).scalars()
                        if isinstance(source_id, str) and source_id
                    )
    if not source_ids:
        return None
    rows = connection.execute(select(
        m.company_sources.c.enabled,
        m.company_sources.c.collector_source_id,
    ).where(
        m.company_sources.c.id.in_(sorted(source_ids)),
    )).mappings().all()
    for row in rows:
        if not row["enabled"]:
            return "SOURCE_PAUSED"
        collector_id = row["collector_source_id"]
        if isinstance(collector_id, str) and collector_id:
            collector_enabled = connection.execute(select(
                m.job_sources.c.enabled,
            ).where(
                m.job_sources.c.id == collector_id,
            )).scalar_one_or_none()
            if collector_enabled is False:
                return "SOURCE_PAUSED"
    return None


def discovery_pause_reason(store, connection, kind, entity_id, params):
    """Return a pause code while a DISCOVER/COMPANY_DISCOVER/COMPANY_SOURCE_REFRESH operation's profile, source, company or search is paused."""
    if kind == "COMPANY_SOURCE_REFRESH":
        params = params if isinstance(params, dict) else {}
        source_id = (
            params.get("source_id")
            if isinstance(params.get("source_id"), str) and params.get("source_id")
            else entity_id
        )
        if isinstance(source_id, str) and source_id:
            company_id = connection.execute(
                select(m.company_sources.c.company_id).where(
                    m.company_sources.c.id == source_id,
                )
            ).scalar_one_or_none()
            if isinstance(company_id, str) and company_id and is_company_paused(connection, company_id):
                return COMPANY_PAUSED_CODE
        return None
    if kind == "COMPANY_DISCOVER":
        params = params if isinstance(params, dict) else {}
        company_ids = _company_discover_company_ids(connection, entity_id, params)
        if company_ids and paused_company_ids(connection, company_ids):
            return COMPANY_PAUSED_CODE
        if _company_discover_paused_source(connection, params) is not None:
            return "SOURCE_PAUSED"
        return None
    if kind != "DISCOVER":
        return None
    params = params if isinstance(params, dict) else {}
    switch_pause = discovery_switch_pause_reason(store, connection, entity_id, params)
    if switch_pause is not None:
        return switch_pause
    # A disabled saved search is not a deferral: the run keeps its existing BLOCKED/FAILED contract.
    source_id = params.get("source_id")
    if isinstance(source_id, str) and source_id:
        source_enabled = connection.execute(select(m.job_sources.c.enabled).where(
            m.job_sources.c.id == source_id)).scalar_one_or_none()
        if source_enabled is not None and not source_enabled:
            return "SOURCE_PAUSED"
    company_ids = _discover_company_ids(connection, params)
    if company_ids and paused_company_ids(connection, company_ids):
        return COMPANY_PAUSED_CODE
    search_pause = saved_search_pause_reason(connection, params)
    if search_pause is not None:
        return search_pause
    return None


def paused_queued_discovery(store, connection, row):
    """True for a queued DISCOVER row whose pause gate is currently closed."""
    return (row.get("state") == "QUEUED"
            and discovery_pause_reason(store, connection, row.get("kind"),
                                       row.get("entity_id"), row.get("params")) is not None)
