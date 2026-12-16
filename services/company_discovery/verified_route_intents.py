"""Review-gated discovery intents bound to a freshly verified ATS route pair."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select, update
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.company_discovery.domains import (
    VERIFIED_METHODS,
    is_shared_ats_domain,
    lock_domain_evidence,
    normalize_domain,
    resolve_persisted_company_domain,
)
from services.dedupe.routes import qualify_route_authority, route_authority
from workers.dispatch import enqueue_operation


_ROUTE_FIELDS = ("id", "job_id", "company_id", "provider", "tenant", "requisition", "url")
_ROUTE_INTENT_PREFIX = "verified-route-discovery-v1"


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _route_record(row):
    return {key: row[key] for key in _ROUTE_FIELDS}


def _route_snapshot(source, destination):
    return {"source": _route_record(source), "destination": _route_record(destination)}


def _intent_fingerprint(profile_id, profile_version, job_id, company_id,
                        provider, tenant, snapshot):
    return _digest({
        "schema": 1,
        "trigger": "NEW_ATS_TENANT",
        "profile_id": profile_id,
        "profile_version": profile_version,
        "job_id": job_id,
        "company_id": company_id,
        "provider": provider,
        "tenant": tenant,
        "route_snapshot": snapshot,
    })


def _mode(connection):
    row = connection.execute(select(m.workspace_identity.c.operation_mode).limit(1)).scalar_one_or_none()
    if row != "PERSONAL":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_MODE_UNSUPPORTED")


def _lock_query(query, connection, lock, *, exclusive=False):
    if lock and connection.dialect.name == "postgresql":
        return query.with_for_update() if exclusive else query.with_for_update(read=True)
    return query


def _load_bound_context(connection, store, *, profile_id, profile_version,
                        job_id, source_route_id, destination_route_id, lock=False):
    _mode(connection)
    profile_row = connection.execute(_lock_query(select(m.profiles).where(
        m.profiles.c.id == profile_id), connection, lock, exclusive=True)).mappings().one_or_none()
    if profile_row is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_NOT_FOUND")
    profile = store.profile(profile_id, connection=connection)
    if profile["version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    policy = ((profile.get("preferences") or {}).get("company_discovery") or {})

    job = connection.execute(_lock_query(select(m.jobs).where(
        m.jobs.c.id == job_id), connection, lock)).mappings().one_or_none()
    if job is None or (job["attributes"] or {}).get("fictional"):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_JOB_INVALID")
    match = connection.execute(_lock_query(select(
        m.matches.c.id, m.matches.c.score,
    ).where(
        m.matches.c.job_id == job_id,
        m.matches.c.profile_id == profile_id,
        m.matches.c.profile_version == profile_version,
    ).limit(1), connection, lock)).mappings().one_or_none()
    if match is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_MATCH_STALE")
    minimum_match = int(policy.get("minimum_match_for_discovery", 60))
    if match["score"] is None or float(match["score"]) < minimum_match:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_MATCH_BELOW_POLICY")

    source = connection.execute(_lock_query(select(m.routes).where(
        m.routes.c.id == source_route_id, m.routes.c.job_id == job_id),
        connection, lock)).mappings().one_or_none()
    destination = connection.execute(_lock_query(select(m.routes).where(
        m.routes.c.id == destination_route_id, m.routes.c.job_id == job_id),
        connection, lock)).mappings().one_or_none()
    if source is None or destination is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_MISSING")
    source = dict(source)
    destination = dict(destination)
    if (job["company_id"] != source["company_id"]
            or job["company_id"] != destination["company_id"]
            or route_authority(source) != "AGGREGATOR"):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_BINDING_CHANGED")

    tenant_query = select(m.company_ats_tenants).where(
        m.company_ats_tenants.c.company_id == job["company_id"],
        m.company_ats_tenants.c.provider == destination["provider"],
        m.company_ats_tenants.c.tenant_identifier == destination["tenant"],
    )
    tenants = connection.execute(_lock_query(tenant_query.order_by(
        m.company_ats_tenants.c.id), connection, lock)).mappings().all()
    if len(tenants) != 1:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
    if qualify_route_authority(connection, [destination])[0]["authority"] != "VERIFIED_ATS":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED")
    tenant = tenants[0]
    provider = str(destination["provider"] or "").casefold()
    tenant_id = str(destination["tenant"] or "").strip()
    if (not provider or not tenant_id
            or tenant["provider"] != provider
            or tenant["tenant_identifier"] != tenant_id):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
    return {
        "profile": profile,
        "policy_enabled": policy.get("company_discovery_enabled", True) is True,
        "job": dict(job),
        "source": source,
        "destination": destination,
        "provider": provider,
        "tenant": tenant_id,
        "company_id": job["company_id"],
    }


def _assert_snapshot(row, context):
    current = _route_snapshot(context["source"], context["destination"])
    fingerprint = _intent_fingerprint(
        row["profile_id"], row["profile_version"], row["job_id"], row["company_id"],
        row["provider"], row["tenant"], current,
    )
    if current != row["route_snapshot"] or fingerprint != row["fingerprint"]:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_SNAPSHOT_CHANGED")
    if (context["company_id"] != row["company_id"]
            or context["provider"] != row["provider"]
            or context["tenant"] != row["tenant"]):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_SNAPSHOT_CHANGED")


def _intent_payload(row, *, can_approve=False):
    return {
        "id": row["id"],
        "request_id": row["request_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "job_id": row["job_id"],
        "company_id": row["company_id"],
        "source_route_id": row["source_route_id"],
        "destination_route_id": row["destination_route_id"],
        "provider": row["provider"],
        "tenant": row["tenant"],
        "state": row["state"],
        "revision": row["revision"],
        "operation_id": row["operation_id"],
        "can_approve": bool(can_approve),
    }


def create_verified_route_discovery_intent(
    connection, store, *, profile_id, profile_version, job_id, source_route_id,
    destination_route_id, resolver_result, request_id=None,
):
    """Persist a pending route-pair receipt; never enqueue before user review."""
    if (not isinstance(request_id, str) or not request_id.strip()
            or len(request_id) > 128 or request_id != request_id.strip()):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_REQUEST_ID_INVALID")
    if (not isinstance(resolver_result, dict)
            or resolver_result.get("status") != "RESOLVED_ATS_ROUTE"):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_RESULT_INVALID")
    context = _load_bound_context(
        connection, store, profile_id=profile_id, profile_version=profile_version,
        job_id=job_id, source_route_id=source_route_id,
        destination_route_id=destination_route_id, lock=True,
    )
    if not context["policy_enabled"]:
        return {"status": "POLICY_DISABLED", "intent": None}
    if (resolver_result.get("provider") != context["provider"]
            or resolver_result.get("tenant") != context["tenant"]
            or resolver_result.get("candidate_url") != context["destination"]["url"]):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_RESULT_CHANGED")

    snapshot = _route_snapshot(context["source"], context["destination"])
    fingerprint = _intent_fingerprint(
        profile_id, profile_version, job_id, context["company_id"], context["provider"],
        context["tenant"], snapshot,
    )
    by_request = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.profile_id == profile_id,
        m.verified_route_discovery_intents.c.request_id == request_id,
    )).mappings().one_or_none()
    if by_request is not None:
        if by_request["fingerprint"] != fingerprint:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REQUEST_CONFLICT")
        return _intent_payload(by_request)
    by_pair = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.profile_id == profile_id,
        m.verified_route_discovery_intents.c.profile_version == profile_version,
        m.verified_route_discovery_intents.c.job_id == job_id,
        m.verified_route_discovery_intents.c.source_route_id == source_route_id,
        m.verified_route_discovery_intents.c.destination_route_id == destination_route_id,
    )).mappings().one_or_none()
    if by_pair is not None:
        if by_pair["request_id"] != request_id:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_PAIR_REQUEST_CONFLICT")
        _assert_snapshot(by_pair, context)
        return _intent_payload(by_pair)

    monitored = connection.execute(select(m.company_sources.c.id).where(
        m.company_sources.c.company_id == context["company_id"],
        m.company_sources.c.provider == context["provider"],
        m.company_sources.c.tenant == context["tenant"],
    ).limit(1)).scalar_one_or_none()
    if monitored is not None:
        return {"status": "ALREADY_MONITORED", "intent": None}

    intent_id = identity(_ROUTE_INTENT_PREFIX, profile_id, request_id)
    timestamp = now()
    values = {
        "id": intent_id,
        "request_id": request_id,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "job_id": job_id,
        "company_id": context["company_id"],
        "source_route_id": source_route_id,
        "destination_route_id": destination_route_id,
        "provider": context["provider"],
        "tenant": context["tenant"],
        "route_snapshot": snapshot,
        "fingerprint": fingerprint,
        "state": "NEEDS_ORIGIN_REVIEW",
        "revision": 1,
        "origin_snapshot": None,
        "operation_id": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    connection.execute(m.verified_route_discovery_intents.insert().values(**values))
    store._audit(connection, intent_id, "VERIFIED_ROUTE_DISCOVERY_INTENT_CREATED", {
        "intent_id": intent_id,
        "request_id": request_id,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "job_id": job_id,
        "company_id": context["company_id"],
        "fingerprint": fingerprint,
        "route_snapshot": snapshot,
    })
    return _intent_payload(values)


def _load_intent(connection, profile_id, request_id, *, lock):
    query = select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.profile_id == profile_id,
        m.verified_route_discovery_intents.c.request_id == request_id,
    )
    return connection.execute(_lock_query(
        query, connection, lock, exclusive=True,
    )).mappings().one_or_none()


def _context_for_row(connection, store, row, *, lock):
    context = _load_bound_context(
        connection, store, profile_id=row["profile_id"], profile_version=row["profile_version"],
        job_id=row["job_id"], source_route_id=row["source_route_id"],
        destination_route_id=row["destination_route_id"], lock=lock,
    )
    _assert_snapshot(row, context)
    return context


def _origin_snapshot(connection, company_id, *, lock):
    if lock:
        # This also serializes a not-yet-present domain owner with concurrent
        # verified-domain changes, following the protected domain contract.
        rows = connection.execute(select(m.company_domains.c.domain).where(
            m.company_domains.c.company_id == company_id,
            m.company_domains.c.verified.is_(True),
        ).order_by(m.company_domains.c.domain)).scalars().all()
        for domain in rows:
            lock_domain_evidence(connection, domain)
    resolved = resolve_persisted_company_domain(None, company_id, connection=connection)
    if (resolved.get("status") != "VERIFIED"
            or resolved.get("method") not in VERIFIED_METHODS
            or is_shared_ats_domain(resolved.get("domain"))):
        return None
    domain = normalize_domain(resolved.get("domain"))
    if not domain:
        return None
    return {
        "domain": domain,
        "method": resolved["method"],
        "evidence": list(resolved.get("evidence") or []),
        "confidence": float(resolved.get("confidence") or 0),
    }


def read_verified_route_discovery_intent(
    connection, store, *, profile_id, profile_version, request_id,
):
    row = _load_intent(connection, profile_id, request_id, lock=False)
    if row is None:
        return None
    if row["profile_version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    context = _context_for_row(connection, store, row, lock=False)
    origin = _origin_snapshot(connection, row["company_id"], lock=False)
    return _intent_payload(row, can_approve=(
        context["policy_enabled"] and row["state"] == "NEEDS_ORIGIN_REVIEW" and origin is not None
    ))


def read_verified_route_discovery_intents_for_source(
    connection, store, *, profile_id, profile_version, job_id, source_route_id,
):
    """Read saved intents for one current profile/job/source route scope."""
    _mode(connection)
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_NOT_FOUND") from None
    if profile["version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    source = connection.execute(select(m.routes).where(
        m.routes.c.id == source_route_id,
        m.routes.c.job_id == job_id,
    )).mappings().one_or_none()
    if source is None or route_authority(dict(source)) != "AGGREGATOR":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_BINDING_CHANGED")
    job = connection.execute(select(m.jobs.c.company_id).where(
        m.jobs.c.id == job_id,
    )).scalar_one_or_none()
    if job is None or job != source["company_id"]:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_JOB_INVALID")
    rows = connection.execute(select(m.verified_route_discovery_intents.c.request_id).where(
        m.verified_route_discovery_intents.c.profile_id == profile_id,
        m.verified_route_discovery_intents.c.profile_version == profile_version,
        m.verified_route_discovery_intents.c.job_id == job_id,
        m.verified_route_discovery_intents.c.source_route_id == source_route_id,
    ).order_by(m.verified_route_discovery_intents.c.created_at,
               m.verified_route_discovery_intents.c.id)).scalars().all()
    return [read_verified_route_discovery_intent(
        connection, store, profile_id=profile_id,
        profile_version=profile_version, request_id=request_id,
    ) for request_id in rows]


def validate_verified_route_save_scope(
    connection, store, *, profile_id, profile_version, job_id, source_route_id,
    lock=False,
):
    """Validate typed save identity, returning whether discovery is eligible."""
    profile_row = connection.execute(_lock_query(select(m.profiles).where(
        m.profiles.c.id == profile_id,
    ), connection, lock, exclusive=True)).mappings().one_or_none()
    if profile_row is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_NOT_FOUND")
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_NOT_FOUND") from None
    if profile["version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    company_id = connection.execute(_lock_query(select(m.jobs.c.company_id).where(
        m.jobs.c.id == job_id,
    ), connection, lock)).scalar_one_or_none()
    if company_id is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_JOB_INVALID")
    match = connection.execute(_lock_query(select(
        m.matches.c.id, m.matches.c.score,
    ).where(
        m.matches.c.job_id == job_id,
        m.matches.c.profile_id == profile_id,
        m.matches.c.profile_version == profile_version,
    ).limit(1), connection, lock)).mappings().one_or_none()
    if match is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_MATCH_STALE")
    source = connection.execute(_lock_query(select(m.routes).where(
        m.routes.c.id == source_route_id, m.routes.c.job_id == job_id,
    ), connection, lock, exclusive=True)).mappings().one_or_none()
    if (source is None or source["company_id"] != company_id
            or route_authority(dict(source)) != "AGGREGATOR"):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_BINDING_CHANGED")
    policy = ((profile.get("preferences") or {}).get("company_discovery") or {})
    operation_mode = connection.execute(select(
        m.workspace_identity.c.operation_mode,
    ).where(m.workspace_identity.c.id == "workspace")).scalar_one_or_none()
    return bool(
        operation_mode == "PERSONAL"
        and policy.get("company_discovery_enabled", True) is True
        and match["score"] is not None
        and float(match["score"]) >= int(policy.get("minimum_match_for_discovery", 60))
    )


def dismiss_verified_route_discovery_intent(
    connection, store, *, profile_id, profile_version, request_id, revision,
):
    if connection.dialect.name == "sqlite" and not connection.in_transaction():
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    row = _load_intent(connection, profile_id, request_id, lock=True)
    if row is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_INTENT_NOT_FOUND")
    context = _context_for_row(connection, store, row, lock=True)
    if row["profile_version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    if not context["policy_enabled"]:
        raise ValueError("COMPANY_DISCOVERY_DISABLED")
    if type(revision) is not int or row["revision"] != revision:
        if not (row["state"] == "DISMISSED"
                and type(revision) is int
                and revision == row["revision"] - 1):
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
    if row["state"] == "DISMISSED":
        return _intent_payload(row)
    if row["state"] != "NEEDS_ORIGIN_REVIEW":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_NOT_REVIEWABLE")
    timestamp = now()
    connection.execute(update(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.id == row["id"],
        m.verified_route_discovery_intents.c.revision == revision,
    ).values(state="DISMISSED", revision=revision + 1, updated_at=timestamp))
    store._audit(connection, row["id"], "VERIFIED_ROUTE_DISCOVERY_INTENT_DISMISSED", {
        "intent_id": row["id"], "fingerprint": row["fingerprint"],
        "profile_id": profile_id, "new_revision": revision + 1,
    })
    return _intent_payload(dict(row, state="DISMISSED", revision=revision + 1))


def _operation_params(connection, row, context, origin):
    company = connection.execute(select(m.companies).where(
        m.companies.c.id == row["company_id"])).mappings().one()
    return {
        "candidate": {
            "company_name": company["name"],
            "company_website": "https://" + origin["domain"],
            "application_url": row["route_snapshot"]["destination"]["url"],
            "ats_provider": row["provider"],
            "ats_tenant": row["tenant"],
        },
        "fetch_mode": "PUBLIC_HTTPS",
        "trigger_reason": "NEW_ATS_TENANT",
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "resolution": {
            "company_id": row["company_id"],
            "confidence": origin["confidence"],
            "evidence": [origin["method"], *origin["evidence"]],
        },
        "discovery_request_id": row["id"],
        "discovery_request_revision": row["revision"],
        "verified_route_intent_id": row["id"],
        "verified_route_intent_fingerprint": row["fingerprint"],
    }


def validate_typed_route_dispatch(connection, operation):
    """Reject stripped or malformed typed markers before worker client creation."""
    if not isinstance(operation, dict) or operation.get("kind") != "COMPANY_DISCOVER":
        return
    params = operation.get("params")
    params = params if isinstance(params, dict) else {}
    linked = connection.execute(select(
        m.verified_route_discovery_intents.c.id,
    ).where(
        m.verified_route_discovery_intents.c.operation_id == operation.get("id"),
    ).limit(2)).scalars().all()
    marked = any(key in params for key in (
        "verified_route_intent_id",
        "verified_route_intent_fingerprint",
        "discovery_request_revision",
    ))
    if not linked and not marked:
        return
    intent_id = params.get("verified_route_intent_id")
    if (len(linked) != 1 or not isinstance(intent_id, str) or not intent_id
            or linked[0] != intent_id
            or params.get("trigger_reason") != "NEW_ATS_TENANT"
            or params.get("discovery_request_id") != intent_id):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")


def approve_verified_route_discovery_intent(
    connection, store, *, profile_id, profile_version, request_id, revision,
):
    if connection.dialect.name == "sqlite" and not connection.in_transaction():
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    row = _load_intent(connection, profile_id, request_id, lock=True)
    if row is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_INTENT_NOT_FOUND")
    context = _context_for_row(connection, store, row, lock=True)
    if row["profile_version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    if not context["policy_enabled"]:
        raise ValueError("COMPANY_DISCOVERY_DISABLED")
    if row["state"] == "QUEUED":
        if type(revision) is not int or revision not in {row["revision"], row["revision"] - 1}:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
        return _intent_payload(row)
    if row["state"] == "COALESCED":
        if type(revision) is not int or revision not in {row["revision"], row["revision"] - 1}:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
        return _intent_payload(row)
    if type(revision) is not int or row["revision"] != revision:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
    if row["state"] != "NEEDS_ORIGIN_REVIEW":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_NOT_REVIEWABLE")

    origin = _origin_snapshot(connection, row["company_id"], lock=True)
    if origin is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN")
    origin_digest = _digest(origin)
    monitored_id = connection.execute(select(m.company_sources.c.id).where(
        m.company_sources.c.company_id == row["company_id"],
        m.company_sources.c.provider == row["provider"],
        m.company_sources.c.tenant == row["tenant"],
    ).limit(1)).scalar_one_or_none()
    timestamp = now()
    if monitored_id is not None:
        connection.execute(update(m.verified_route_discovery_intents).where(
            m.verified_route_discovery_intents.c.id == row["id"],
            m.verified_route_discovery_intents.c.revision == revision,
        ).values(state="COALESCED", revision=revision + 1,
                 origin_snapshot=origin, updated_at=timestamp))
        store._audit(connection, row["id"], "VERIFIED_ROUTE_DISCOVERY_INTENT_COALESCED", {
            "intent_id": row["id"], "fingerprint": row["fingerprint"],
            "provider": row["provider"], "tenant": row["tenant"],
            "origin_sha256": origin_digest, "new_revision": revision + 1,
        })
        return _intent_payload(dict(row, state="COALESCED", revision=revision + 1))

    new_revision = revision + 1
    next_row = dict(row, revision=new_revision)
    params = _operation_params(connection, next_row, context, origin)
    task_key = f"verified-route-intent:{row['id']}:{row['fingerprint']}"
    operation_id = enqueue_operation(
        store, "COMPANY_DISCOVER", row["company_id"], params,
        connection=connection, task_key=task_key,
    )
    connection.execute(update(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.id == row["id"],
        m.verified_route_discovery_intents.c.revision == revision,
    ).values(state="QUEUED", revision=new_revision, origin_snapshot=origin,
             operation_id=operation_id, updated_at=timestamp))
    store._audit(connection, row["id"], "VERIFIED_ROUTE_DISCOVERY_INTENT_APPROVED", {
        "intent_id": row["id"], "fingerprint": row["fingerprint"],
        "profile_id": row["profile_id"], "profile_version": row["profile_version"],
        "operation_id": operation_id, "operation_revision": new_revision,
        "origin_snapshot": origin, "origin_sha256": origin_digest,
    })
    return _intent_payload(dict(next_row, state="QUEUED", operation_id=operation_id))


def authorize_verified_route_discovery_intent(
    store, operation, connection, *, lock=False,
):
    """Revalidate typed route authority before public reads and enrollment."""
    params = operation.get("params") if isinstance(operation, dict) else None
    if not isinstance(params, dict):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    intent_id = params.get("verified_route_intent_id")
    if (not isinstance(intent_id, str) or not intent_id
            or params.get("discovery_request_id") != intent_id):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if operation.get("kind") != "COMPANY_DISCOVER":
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    row = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.id == intent_id
    )).mappings().one_or_none()
    if row is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if lock:
        if connection.dialect.name == "postgresql":
            connection.execute(select(m.verified_route_discovery_intents.c.id).where(
                m.verified_route_discovery_intents.c.id == intent_id
            ).with_for_update()).scalar_one_or_none()
    context = _context_for_row(connection, store, row, lock=lock)
    if not context["policy_enabled"] or row["state"] != "QUEUED":
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if (row["operation_id"] != operation.get("id")
            or row["profile_id"] != params.get("profile_id")
            or row["profile_version"] != params.get("profile_version")
            or row["company_id"] != operation.get("entity_id")
            or row["revision"] != params.get("discovery_request_revision")
            or row["fingerprint"] != params.get("verified_route_intent_fingerprint")):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    operation_row = connection.execute(select(m.operations).where(
        m.operations.c.id == row["operation_id"])).mappings().one_or_none()
    if (operation_row is None or operation_row["kind"] != "COMPANY_DISCOVER"
            or operation_row["entity_id"] != row["company_id"]
            or operation_row["state"] != "RUNNING"
            or operation_row["attempt_count"] < 1
            or operation_row["cancel_requested"]
            or not operation_row["lease_expires_at"]
            or operation_row["lease_expires_at"] <= now()
            or operation_row["params"] != params
            or operation.get("attempt_count") != operation_row["attempt_count"]):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")

    creation = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == row["id"],
        m.audit.c.action == "VERIFIED_ROUTE_DISCOVERY_INTENT_CREATED",
    )).scalars().all()
    if not any(payload.get("fingerprint") == row["fingerprint"]
               and payload.get("route_snapshot") == row["route_snapshot"]
               and payload.get("profile_id") == row["profile_id"]
               and payload.get("profile_version") == row["profile_version"]
               for payload in creation if isinstance(payload, dict)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")

    origin = _origin_snapshot(connection, row["company_id"], lock=lock)
    if origin is None or origin != row["origin_snapshot"]:
        raise ValueError("DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED")
    approval = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == row["id"],
        m.audit.c.action == "VERIFIED_ROUTE_DISCOVERY_INTENT_APPROVED",
    )).scalars().all()
    if not any(payload.get("fingerprint") == row["fingerprint"]
               and payload.get("operation_id") == row["operation_id"]
               and payload.get("operation_revision") == row["revision"]
               and payload.get("origin_snapshot") == origin
               and payload.get("origin_sha256") == _digest(origin)
               for payload in approval if isinstance(payload, dict)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")

    monitored_id = connection.execute(select(m.company_sources.c.id).where(
        m.company_sources.c.company_id == row["company_id"],
        m.company_sources.c.provider == row["provider"],
        m.company_sources.c.tenant == row["tenant"],
    ).limit(1)).scalar_one_or_none()
    if monitored_id is not None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    expected_params = _operation_params(connection, dict(row), context, origin)
    if expected_params != params:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    return {
        "authorization": "VERIFIED_ROUTE_TENANT",
        "company_id": row["company_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "origin": origin,
        "route_intent_id": row["id"],
        "operation_id": row["operation_id"],
        "revision": row["revision"],
    }
