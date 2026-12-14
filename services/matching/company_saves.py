"""Profile-scoped durable saved-company state with an optional discovery trigger."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json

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


def _scope_id(value, name):
    """Validate a path identity without changing its significant whitespace."""
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_ID:
        raise ValueError(f"{name} is required")
    return value


def _scope(connection, profile_id, company_id):
    if connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
        raise LookupError("Company save profile not found")
    if connection.execute(select(m.companies.c.id).where(
            m.companies.c.id == company_id)).scalar_one_or_none() is None:
        raise LookupError("Company save company not found")


def _event_instant(event):
    try:
        instant = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise CompanySaveConflict("Company save history timestamp is invalid") from None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def _advisory_xact_lock(connection, namespace, *parts):
    lock_id = int.from_bytes(bytes.fromhex(identity(namespace, *parts))[:8], "big", signed=True)
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})


def _canonical_context(connection, company_id, job_id, posting_id, candidate_id):
    """Lock the exact current source/job/posting/candidate binding without waiting on busy rows."""
    initial_job = connection.execute(select(m.jobs).where(
        m.jobs.c.id == job_id)).mappings().one_or_none()
    if (initial_job is None or initial_job["company_id"] != company_id
            or initial_job["attributes"].get("fictional")
            or (initial_job["attributes"].get("source_resolution") or {}).get(
                "selected_candidate_id") != candidate_id):
        raise CompanySaveConflict("Company save canonical job selection is stale")
    initial_candidate = connection.execute(select(m.posting_value_candidates).where(
        m.posting_value_candidates.c.id == candidate_id)).mappings().one_or_none()
    if initial_candidate is None or initial_candidate["posting_id"] != posting_id:
        raise ValueError("Company save candidate does not belong to the selected posting")

    source_query = select(m.company_sources).where(
        m.company_sources.c.id == initial_candidate["company_source_id"])
    job_query = select(m.jobs).where(m.jobs.c.id == job_id)
    posting_query = select(m.postings).where(m.postings.c.id == posting_id)
    candidate_query = select(m.posting_value_candidates).where(
        m.posting_value_candidates.c.id == candidate_id)
    if connection.dialect.name == "postgresql":
        # Match ingestion's company -> source -> job -> posting/candidate order.
        # A busy row is not authority to write from an unlocked snapshot.
        source_query = source_query.with_for_update(read=True, skip_locked=True)
        job_query = job_query.with_for_update(skip_locked=True)
        posting_query = posting_query.with_for_update(read=True, skip_locked=True)
        candidate_query = candidate_query.with_for_update(read=True, skip_locked=True)
    source = connection.execute(source_query).mappings().one_or_none()
    if source is None or source["company_id"] != company_id:
        raise CompanySaveConflict("Company save source binding is busy or stale")
    job = connection.execute(job_query).mappings().one_or_none()
    if (job is None or job["company_id"] != company_id
            or job["attributes"].get("fictional")
            or (job["attributes"].get("source_resolution") or {}).get(
                "selected_candidate_id") != candidate_id):
        raise CompanySaveConflict("Company save canonical job selection changed")
    posting = connection.execute(posting_query).mappings().one_or_none()
    if posting is None or posting["job_id"] != job_id:
        raise CompanySaveConflict("Company save posting binding is busy or stale")
    candidate = connection.execute(candidate_query).mappings().one_or_none()
    if (candidate is None or candidate["posting_id"] != posting_id
            or candidate["company_source_id"] != source["id"]):
        raise CompanySaveConflict("Company save candidate binding is busy or stale")
    return job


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
    matches.sort(key=lambda event: (_event_instant(event), event["id"]))
    if matches:
        latest_instant = _event_instant(matches[-1])
        tied = [event for event in matches if _event_instant(event) == latest_instant]
        signatures = {json.dumps([event["payload"].get(key) for key in (
            "saved", "profile_version", "job_id", "posting_id", "candidate_id", "discovery")],
            sort_keys=True, separators=(",", ":")) for event in tied}
        if len(signatures) > 1:
            raise CompanySaveConflict("Company save history has an ambiguous timestamp tie")
    return matches


def _view(profile_id, company_id, event=None, *, replayed=None, discovery_override=None):
    payload = event["payload"] if event else {}
    discovery = (payload.get("discovery") if event is not None else
        {"request_id": None, "status": "NOT_QUEUED", "reason": None})
    if discovery_override is not None:
        discovery = discovery_override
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
    """Return current saved state and live discovery status, unlike replay receipts."""
    profile_id = _scope_id(profile_id, "profile_id")
    company_id = _scope_id(company_id, "company_id")
    with store.engine.connect() as connection:
        _scope(connection, profile_id, company_id)
        events = _events(connection, profile_id, company_id)
        event = events[-1] if events else None
        if event is None:
            return _view(profile_id, company_id)
        discovery = event["payload"].get("discovery")
        if isinstance(discovery, Mapping):
            request_id = discovery.get("request_id")
            if isinstance(request_id, str) and request_id:
                request = connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id,
                    m.company_discovery_requests.c.profile_id == profile_id,
                    m.company_discovery_requests.c.company_id == company_id,
                )).mappings().one_or_none()
                if request is None:
                    discovery = {"request_id": None, "status": "NOT_QUEUED",
                                 "reason": "DISCOVERY_REQUEST_UNAVAILABLE"}
                else:
                    from services.company_discovery.requests import _status
                    status = _status(connection, request)
                    discovery = {"request_id": request_id, "status": status,
                                 "reason": "EMPLOYER_ORIGIN_UNVERIFIED"
                                     if request["state"] == "NEEDS_ORIGIN_REVIEW" else None}
        return _view(profile_id, company_id, event, discovery_override=discovery)


def set_company_save(store, profile_id, company_id, *, profile_version, job_id,
                     posting_id, candidate_id, request_id, saved):
    """Write one transition; a replay returns its original receipt, not live GET state."""
    profile_id = _scope_id(profile_id, "profile_id")
    company_id = _scope_id(company_id, "company_id")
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
        if connection.dialect.name not in {"sqlite", "postgresql"}:
            raise ValueError("Unsupported company save persistence backend")
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name == "postgresql":
            # Fixed order: save scope, idempotency identity, company ingestion,
            # then canonical source/job/posting/candidate rows and discovery rows.
            _advisory_xact_lock(connection, "company-save-scope-v1", profile_id, company_id)
            _advisory_xact_lock(connection, "company-save-request-v1", profile_id, request_id)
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
        if connection.dialect.name == "postgresql":
            from services.dedupe.ingestion_identity import lock_company_ingestion
            lock_company_ingestion(connection, [company_id])
        _canonical_context(connection, company_id, job_id, posting_id, candidate_id)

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
        previous_timestamp = events[-1]["timestamp"] if events else None
        timestamp = now()
        if previous_timestamp is not None:
            prior = _event_instant(events[-1])
            current = _event_instant({"timestamp": timestamp})
            if current <= prior:
                timestamp = (prior + timedelta(microseconds=1)).isoformat()
        connection.execute(m.audit.insert().values(
            id=event_id, entity_id=profile_id, action=_ACTION,
            payload=payload, timestamp=timestamp))
        return _view(profile_id, company_id,
                     {"payload": payload, "timestamp": timestamp}, replayed=False)
