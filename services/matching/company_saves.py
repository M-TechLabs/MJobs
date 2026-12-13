"""Profile-scoped durable saved-company state with an optional discovery trigger."""
from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select, text

from packages.persistence import models as m
from packages.persistence.store import identity, now


_ACTION = "COMPANY_SAVED_STATE"
_MAX_ID = 128


class CompanySaveConflict(ValueError):
    """The caller used a stale profile or reused a request ID with new data."""


def _required(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_ID:
        raise ValueError(f"{name} is required")
    return value.strip()


def _scope(connection, profile_id, company_id):
    if connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
        raise LookupError("Company save profile not found")
    if connection.execute(select(m.companies.c.id).where(
            m.companies.c.id == company_id)).scalar_one_or_none() is None:
        raise LookupError("Company save company not found")


def _events(connection, profile_id, company_id):
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
    ).where(
        m.audit.c.entity_id == profile_id,
        m.audit.c.action == _ACTION,
    ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
    matches = [dict(row) for row in rows
               if isinstance(row["payload"], Mapping)
               and row["payload"].get("company_id") == company_id]
    return matches


def _view(profile_id, company_id, event=None, *, replayed=None):
    payload = event["payload"] if event else {}
    discovery = payload.get("discovery") or {
        "request_id": None, "status": "NOT_QUEUED", "reason": None,
    }
    result = {
        "profile_id": profile_id,
        "company_id": company_id,
        "saved": payload.get("saved", False),
        "profile_version": payload.get("profile_version"),
        "job_id": payload.get("job_id"),
        "posting_id": payload.get("posting_id"),
        "candidate_id": payload.get("candidate_id"),
        "updated_at": event["timestamp"] if event else None,
        "discovery": discovery,
    }
    if replayed is not None:
        result["replayed"] = replayed
    return result


def get_company_save(store, profile_id, company_id):
    profile_id = _required(profile_id, "profile_id")
    company_id = _required(company_id, "company_id")
    with store.engine.connect() as connection:
        _scope(connection, profile_id, company_id)
        events = _events(connection, profile_id, company_id)
        return _view(profile_id, company_id, events[-1] if events else None)


def set_company_save(store, profile_id, company_id, *, profile_version, job_id,
                     posting_id, candidate_id, request_id, saved):
    profile_id = _required(profile_id, "profile_id")
    company_id = _required(company_id, "company_id")
    profile_version = _required(profile_version, "profile_version")
    job_id = _required(job_id, "job_id")
    posting_id = _required(posting_id, "posting_id")
    candidate_id = _required(candidate_id, "candidate_id")
    request_id = _required(request_id, "request_id")
    if type(saved) is not bool:
        raise ValueError("saved must be boolean")

    payload = {
        "company_id": company_id,
        "profile_version": profile_version,
        "job_id": job_id,
        "posting_id": posting_id,
        "candidate_id": candidate_id,
        "request_id": request_id,
        "saved": saved,
        "discovery": None,
    }
    event_id = identity("company-saved-state-v1", profile_id, request_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name == "postgresql":
            lock_id = int.from_bytes(bytes.fromhex(identity("company-save-request-v1",
                profile_id, request_id))[:8], "big", signed=True)
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
        _scope(connection, profile_id, company_id)
        replay = connection.execute(select(
            m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.id == event_id,
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == _ACTION,
        )).mappings().one_or_none()
        if replay is not None:
            stored = replay["payload"]
            if (not isinstance(stored, Mapping)
                    or any(stored.get(key) != value for key, value in payload.items()
                           if key != "discovery")):
                raise CompanySaveConflict("Company save request ID conflicts with prior payload")
            return _view(profile_id, company_id, dict(replay), replayed=True)

        profile = store.profile(profile_id, connection=connection)
        if profile["version"] != profile_version:
            raise CompanySaveConflict("Company save profile version is stale")
        job = connection.execute(select(m.jobs).where(
            m.jobs.c.id == job_id)).mappings().one_or_none()
        if job is None or job["company_id"] != company_id or job["attributes"].get("fictional"):
            raise ValueError("Company save job is not the selected canonical employer job")
        selected_candidate = (job["attributes"].get("source_resolution") or {}).get(
            "selected_candidate_id")
        if selected_candidate != candidate_id:
            raise ValueError("Company save candidate is no longer selected")
        posting = connection.execute(select(m.postings).where(
            m.postings.c.id == posting_id)).mappings().one_or_none()
        if posting is None or posting["job_id"] != job_id:
            raise ValueError("Company save posting does not belong to the canonical job")
        candidate = connection.execute(select(m.posting_value_candidates).where(
            m.posting_value_candidates.c.id == candidate_id)).mappings().one_or_none()
        if candidate is None or candidate["posting_id"] != posting_id:
            raise ValueError("Company save candidate does not belong to the selected posting")
        source_company = connection.execute(select(m.company_sources.c.company_id).where(
            m.company_sources.c.id == candidate["company_source_id"])).scalar_one_or_none()
        if source_company != company_id:
            raise ValueError("Company save candidate source belongs to another employer")

        events = _events(connection, profile_id, company_id)
        previous = events[-1]["payload"] if events else None
        transitioned_to_saved = saved and not (isinstance(previous, Mapping)
                                                 and previous.get("saved") is True)
        discovery = {"request_id": None, "status": "NOT_QUEUED", "reason": None}
        if transitioned_to_saved:
            from services.company_discovery.requests import record_discovery_request, _status
            request_id_for_discovery = record_discovery_request(
                connection, job_id, profile, expected_candidate_id=candidate_id,
                explicit_reason="USER_SAVED_COMPANY")
            if request_id_for_discovery is not None:
                request = connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id_for_discovery
                )).mappings().one_or_none()
                if request is not None and request["profile_id"] == profile_id:
                    status = _status(connection, request)
                    discovery = {"request_id": request_id_for_discovery, "status": status,
                                 "reason": "EMPLOYER_ORIGIN_UNVERIFIED"
                                     if request["state"] == "NEEDS_ORIGIN_REVIEW" else None}
                else:
                    discovery["reason"] = "POLICY_OR_SOURCE_NOT_ELIGIBLE"
            else:
                discovery["reason"] = "POLICY_OR_SOURCE_NOT_ELIGIBLE"
        elif saved and isinstance(previous, Mapping):
            discovery = previous.get("discovery") or discovery

        profile_query = select(m.profiles.c.version).where(m.profiles.c.id == profile_id)
        if connection.dialect.name == "postgresql":
            profile_query = profile_query.with_for_update(read=True, skip_locked=True)
        if connection.execute(profile_query).scalar_one_or_none() != profile_version:
            raise CompanySaveConflict("Company save profile version changed during request")

        payload["discovery"] = discovery
        timestamp = now()
        connection.execute(m.audit.insert().values(
            id=event_id, entity_id=profile_id, action=_ACTION,
            payload=payload, timestamp=timestamp))
        return _view(profile_id, company_id,
                     {"payload": payload, "timestamp": timestamp}, replayed=False)
