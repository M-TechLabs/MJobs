"""Profile-scoped, durable company preference decisions."""
from __future__ import annotations

import logging
from collections.abc import Mapping

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from packages.persistence import models as m
from packages.persistence.store import identity, now

_LOGGER = logging.getLogger(__name__)
COMPANY_PREFERENCE_STATUSES = frozenset({"BLACKLISTED", "PREFERRED", "NEUTRAL"})
_ACTION = "COMPANY_PREFERENCE"
_REPRESENTATIVE_JOB_PAGE_SIZE = 64


class CompanyPreferenceConflict(ValueError):
    """A request ID was reused with another company preference payload."""


def _required(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _append_once(connection, values: dict) -> bool:
    dialect = connection.dialect.name
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        raise ValueError("Unsupported persistence backend")
    # INSERT rowcount can be unavailable (-1) with psycopg.
    # A returned identity distinguishes creation from a conflict.
    created = connection.execute(
        statement.returning(m.audit.c.id)).scalar_one_or_none()
    return created is not None


def _profile_company(connection, profile_id: str, company_id: str) -> None:
    if connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
        raise LookupError("Company preference profile not found")
    if connection.execute(select(m.companies.c.id).where(
            m.companies.c.id == company_id)).scalar_one_or_none() is None:
        raise LookupError("Company preference company not found")


def _discovery_readback(connection, payload):
    discovery = payload.get('discovery')
    if not isinstance(discovery, Mapping):
        return None
    request_id = discovery.get('request_id')
    if request_id:
        request = connection.execute(select(m.company_discovery_requests).where(
            m.company_discovery_requests.c.id == request_id)).mappings().one_or_none()
        if request is not None:
            from services.company_discovery.requests import _status
            return {'request_id': request_id, 'status': _status(connection, request),
                    'reason': 'EMPLOYER_ORIGIN_UNVERIFIED' if request['state'] == 'NEEDS_ORIGIN_REVIEW' else None}
    return dict(discovery)


def _representative_discovery_job(connection, company_id: str, profile: dict):
    """Select one deterministic source-backed job for a company preference.

    Highest current-profile match score wins with job id as the stable
    tie-break; unmatched or stale-profile source-backed jobs remain eligible
    as NULL-score fallbacks after matched jobs. Fictional fixtures are never
    selected. A selected candidate must belong to this job's posting and to a
    source owned by this company. Ordered rows are scanned in bounded pages
    with one ownership lookup per page, without a pre-eligibility row cap.
    """
    ordered_jobs = (
        select(m.jobs.c.id, m.jobs.c.attributes, m.matches.c.score)
        .select_from(m.jobs.outerjoin(m.matches, and_(
            m.matches.c.job_id == m.jobs.c.id,
            m.matches.c.profile_id == profile["id"],
            m.matches.c.profile_version == profile["version"],
        )))
        .where(m.jobs.c.company_id == company_id)
        .order_by(
            m.matches.c.score.is_(None),
            m.matches.c.score.desc(),
            m.jobs.c.id,
        )
    )
    offset = 0
    while True:
        rows = connection.execute(
            ordered_jobs.limit(_REPRESENTATIVE_JOB_PAGE_SIZE).offset(offset)
        ).mappings().all()
        if not rows:
            return None
        selected_by_job = {}
        for row in rows:
            attributes = row["attributes"] if isinstance(row["attributes"], dict) else {}
            if attributes.get("fictional"):
                continue
            resolution = attributes.get("source_resolution")
            if not isinstance(resolution, Mapping):
                continue
            selected = resolution.get("selected_candidate_id")
            if isinstance(selected, str) and selected:
                selected_by_job[row["id"]] = selected
        if selected_by_job:
            eligible = {
                row["id"]: row["job_id"]
                for row in connection.execute(
                    select(m.posting_value_candidates.c.id, m.postings.c.job_id)
                    .select_from(
                        m.posting_value_candidates
                        .join(
                            m.company_sources,
                            m.company_sources.c.id == m.posting_value_candidates.c.company_source_id,
                        )
                        .join(
                            m.postings,
                            m.postings.c.id == m.posting_value_candidates.c.posting_id,
                        )
                    )
                    .where(
                        m.company_sources.c.company_id == company_id,
                        m.posting_value_candidates.c.id.in_(
                            sorted(set(selected_by_job.values()))
                        ),
                    )
                ).mappings()
            }
            for row in rows:
                selected = selected_by_job.get(row["id"])
                if selected is not None and eligible.get(selected) == row["id"]:
                    return row["id"]
        if len(rows) < _REPRESENTATIVE_JOB_PAGE_SIZE:
            return None
        offset += len(rows)


def _latest_by_company(rows, connection=None) -> dict[str, dict]:
    latest: dict[str, tuple[tuple[str, str], dict]] = {}
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, Mapping):
            continue
        company_id = payload.get("company_id")
        status = payload.get("status")
        request_id = payload.get("request_id")
        if (not isinstance(company_id, str) or not company_id
                or status not in COMPANY_PREFERENCE_STATUSES
                or not isinstance(request_id, str) or not request_id):
            continue
        value = {
            "profile_id": row["entity_id"],
            "company_id": company_id,
            "status": status,
            "updated_at": row["timestamp"],
        }
        if connection is not None:
            discovery = _discovery_readback(connection, payload)
            if discovery is not None:
                value['discovery'] = discovery
        order = (str(row["timestamp"] or ""), str(row["id"]))
        previous = latest.get(company_id)
        if previous is None or order > previous[0]:
            latest[company_id] = (order, value)
    return {company_id: value for company_id, (_, value) in latest.items()}


def get_company_preference(store, profile_id: str, company_id: str) -> dict:
    profile_id = _required(profile_id, "profile_id")
    company_id = _required(company_id, "company_id")
    with store.engine.connect() as connection:
        _profile_company(connection, profile_id, company_id)
        rows = connection.execute(select(
            m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == _ACTION,
        ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings().all()
        return _latest_by_company(rows, connection).get(company_id, {
            "profile_id": profile_id,
            "company_id": company_id,
            "status": "NEUTRAL",
            "updated_at": None,
        })


def list_company_preferences(store, profile_id: str) -> list[dict]:
    profile_id = _required(profile_id, "profile_id")
    with store.engine.connect() as connection:
        if connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
            raise LookupError("Company preference profile not found")
        rows = connection.execute(select(
            m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == _ACTION,
        ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings().all()
        values = _latest_by_company(rows)
        if not values:
            return []
        companies = connection.execute(select(
            m.companies.c.id, m.companies.c.name,
        ).where(m.companies.c.id.in_(values))).mappings().all()
    names = {row["id"]: row["name"] for row in companies}
    return [
        {**values[company_id], "company": names.get(company_id, "")}
        for company_id in sorted(values, key=lambda key: (names.get(key, "").casefold(), key))
    ]


def set_company_preference(store, profile_id: str, company_id: str,
                           status: str, request_id: str, job_id: str | None = None) -> dict:
    profile_id = _required(profile_id, "profile_id")
    company_id = _required(company_id, "company_id")
    request_id = _required(request_id, "request_id")
    if not isinstance(status, str) or status not in COMPANY_PREFERENCE_STATUSES:
        raise ValueError("Unsupported company preference status")

    event_id = identity("company-preference", 1, profile_id, request_id)
    payload = {
        "company_id": company_id,
        "status": status,
        "request_id": request_id,
    }
    if job_id is not None:
        payload['job_id'] = _required(job_id, 'job_id')
    with store.engine.begin() as connection:
        _profile_company(connection, profile_id, company_id)
        profile = store.profile(profile_id, connection=connection)
        inserted = _append_once(connection, {
            "id": event_id,
            "entity_id": profile_id,
            "action": _ACTION,
            "payload": payload,
            "timestamp": now(),
        })
        event = connection.execute(select(
            m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.id == event_id,
            m.audit.c.entity_id == profile_id,
            m.audit.c.action == _ACTION,
        )).mappings().one_or_none()
        if event is None or not isinstance(event["payload"], Mapping):
            raise CompanyPreferenceConflict("Company preference event could not be confirmed")
        stored = dict(event['payload'])
        if {key: value for key, value in stored.items() if key != 'discovery'} != payload:
            raise CompanyPreferenceConflict("Request ID was already used for another company preference")
        if inserted and job_id is not None:
            job_company = connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.id == job_id)).scalar_one_or_none()
            # Public captured jobs may legitimately be unscored. Explicit user
            # intent needs employer provenance, not automatic match eligibility.
            if job_company != company_id:
                raise ValueError('Company preference job context is invalid')
        if inserted and status == 'PREFERRED':
            from services.company_discovery.requests import (
                has_verified_company_source_binding, queue_source_less_discovery,
                record_discovery_request,
            )
            discovery_job_id = job_id
            if discovery_job_id is None:
                discovery_job_id = _representative_discovery_job(
                    connection, company_id, profile)
            discovery_id = None
            source_less = None
            if (discovery_job_id is None
                    or not has_verified_company_source_binding(connection, discovery_job_id)):
                source_less = queue_source_less_discovery(
                    connection, discovery_job_id, profile, 'USER_PREFERRED_COMPANY',
                    company_id=company_id, request_token=request_id)
            if source_less is None or source_less['status'] not in {'QUEUED', 'ALREADY_MONITORED'}:
                if discovery_job_id is not None:
                    discovery_id = record_discovery_request(
                        connection, discovery_job_id, profile,
                        explicit_reason='USER_PREFERRED_COMPANY')
            if source_less is not None and source_less['status'] in {'QUEUED', 'ALREADY_MONITORED'}:
                stored['discovery'] = {'request_id': None, **source_less}
            elif discovery_id is not None:
                stored['discovery'] = {'request_id': discovery_id, 'status': 'NOT_QUEUED',
                    'reason': None}
            elif source_less is not None:
                stored['discovery'] = {'request_id': None, **source_less}
            else:
                stored['discovery'] = {'request_id': None, 'status': 'NOT_QUEUED',
                    'reason': 'POLICY_OR_SOURCE_NOT_ELIGIBLE'}
            connection.execute(m.audit.update().where(m.audit.c.id == event_id).values(payload=stored))
        discovery = _discovery_readback(connection, stored)
    # Ranking is advisory: a committed preference must remain successful even
    # if the derived source-priority refresh is temporarily unavailable.
    try:
        from services.company_discovery.source_priority import (
            recompute_company_source_priorities,
        )
        recompute_company_source_priorities(store, profile_id, company_id)
    except (SQLAlchemyError, LookupError, ValueError, TypeError, KeyError, RuntimeError) as failure:
        _LOGGER.warning("Company source priority refresh after preference write failed (%s)",
                        type(failure).__name__)
    return {
        "profile_id": profile_id,
        "company_id": company_id,
        "status": status,
        "updated_at": event["timestamp"],
        "replayed": not inserted,
        **({'discovery': discovery} if discovery is not None else {}),
    }
