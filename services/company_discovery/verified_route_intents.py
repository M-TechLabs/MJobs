"""Review-gated discovery intents bound to a freshly verified ATS route pair."""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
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
_TYPED_REASON = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# Providers whose exact tenant URL form the redirect resolver can verify.
# Reviewed route-save intents persist uniform route/tenant provenance for all
# of them, while only providers with an explicitly bounded route-intent
# collector may enqueue collection after approval.
DISCOVERY_PROVIDERS = frozenset({
    "greenhouse", "lever", "ashby", "workable", "smartrecruiters", "jobvite", "workday",
    "recruitee",
})
COLLECTOR_PROVIDERS = frozenset({
    "greenhouse", "lever", "recruitee", "smartrecruiters", "workable",
})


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
                        job_id, source_route_id, destination_route_id, lock=False,
                        lock_tenant=True, profile_exclusive=True):
    _mode(connection)
    profile_row = connection.execute(_lock_query(select(m.profiles).where(
        m.profiles.c.id == profile_id), connection, lock,
        exclusive=profile_exclusive)).mappings().one_or_none()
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
    tenant_query = tenant_query.order_by(m.company_ats_tenants.c.id)
    if not lock_tenant:
        tenant_rows = connection.execute(tenant_query).mappings().all()
    else:
        tenant_rows = connection.execute(_lock_query(
            tenant_query, connection, lock,
        )).mappings().all()
    tenants = tenant_rows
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
    from services.dedupe.route_redirects import qualified_ats_tenant
    qualified_tenant = qualified_ats_tenant(str(destination["url"] or ""), [dict(tenant)])
    if (qualified_tenant is None
            or qualified_tenant.get("provider") != provider
            or qualified_tenant.get("tenant") != tenant_id):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED")
    collector_tenant = tenant_id
    if provider == "smartrecruiters":
        from services.discovery.sources.smartrecruiters import tenant_identifier

        # Keep the exact stored route and intent spelling for provenance.
        # Board enrollment uses the collector's canonical tenant identifier.
        try:
            collector_tenant = tenant_identifier(tenant_id)
        except ValueError:
            collector_tenant = None
    collector_supported = provider in COLLECTOR_PROVIDERS and collector_tenant is not None
    if collector_supported:
        from services.company_discovery.ats_enrollment import (
            route_intent_collector_endpoint,
        )
        collector_endpoint = route_intent_collector_endpoint(provider, collector_tenant)
    else:
        collector_endpoint = None
    return {
        "profile": profile,
        "policy_enabled": policy.get("company_discovery_enabled", True) is True,
        "job": dict(job),
        "source": source,
        "destination": destination,
        "provider": provider,
        "tenant": tenant_id,
        "tenant_record_id": tenant["id"],
        "destination_url": destination["url"],
        "collector_tenant": collector_tenant,
        "collector_endpoint": collector_endpoint,
        "collector_supported": collector_supported,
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


def _intent_receipt(connection, row):
    """Return the intent payload with the same outcome projection on every path."""
    payload = _intent_payload(row)
    payload["outcome"] = _route_intent_outcome(connection, row)
    return payload


def _route_intent_outcome(connection, row):
    """Project the durable worker state of an approved intent's operation.

    The intent row itself stays QUEUED after enqueue; the linked operation is
    the only durable source of progress. Any missing, foreign, or unrecognized
    state is reported as unknown rather than omitted.
    """
    if row["operation_id"] is None:
        return None
    operation = connection.execute(select(
        m.operations.c.kind, m.operations.c.entity_id, m.operations.c.state,
        m.operations.c.error, m.operations.c.params,
        m.operations.c.lease_expires_at, m.operations.c.updated_at,
    ).where(m.operations.c.id == row["operation_id"])).mappings().one_or_none()
    if (operation is None or operation["kind"] != "COMPANY_DISCOVER"
            or operation["entity_id"] != row["company_id"]
            or not isinstance(operation["params"], dict)
            or operation["params"].get("profile_id") != row["profile_id"]
            or operation["params"].get("verified_route_intent_id") != row["id"]):
        return {"status": "unknown", "reason": None,
                "operation_state": None, "updated_at": None}
    state = operation["state"]
    error = operation["error"]
    typed = error if isinstance(error, str) and _TYPED_REASON.fullmatch(error) else None
    reason = None
    if state == "QUEUED":
        status = "queued"
    elif state == "RUNNING":
        lease = operation["lease_expires_at"]
        status = "stale" if not lease or lease <= now() else "running"
    elif state == "COMPLETED":
        status = "succeeded"
    elif state == "BLOCKED":
        status, reason = "refused", typed or "UNRECOGNIZED_FAILURE"
    elif state in ("FAILED", "DEAD_LETTERED"):
        status, reason = "failed", typed or "UNRECOGNIZED_FAILURE"
    elif state == "CANCELLED":
        status, reason = "failed", "OPERATION_CANCELLED"
    else:
        status = "unknown"
    return {"status": status, "reason": reason,
            "operation_state": state, "updated_at": operation["updated_at"]}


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
    if str(resolver_result.get("provider") or "").casefold() not in DISCOVERY_PROVIDERS:
        # The route save itself is already verified; unknown or structurally
        # unqualified ATS labels create no intent and do not fail the save.
        return {"status": "UNSUPPORTED_PROVIDER", "intent": None}
    # Save phase two already holds the profile's version-fencing FOR SHARE lock;
    # do not upgrade it after the route rows are locked. Review/worker callers
    # retain the default exclusive profile lock through _context_for_row.
    context = _load_bound_context(
        connection, store, profile_id=profile_id, profile_version=profile_version,
        job_id=job_id, source_route_id=source_route_id,
        destination_route_id=destination_route_id, lock=True, profile_exclusive=False,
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
        m.company_sources.c.tenant == (context["collector_tenant"] or context["tenant"]),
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
    insert_by_dialect = {
        "postgresql": postgres_insert,
        "sqlite": sqlite_insert,
    }.get(connection.dialect.name)
    if insert_by_dialect is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_DATABASE_UNSUPPORTED")
    inserted_id = connection.execute(
        insert_by_dialect(m.verified_route_discovery_intents).values(**values)
        .on_conflict_do_nothing().returning(m.verified_route_discovery_intents.c.id)
    ).scalar_one_or_none()
    if inserted_id is None:
        # The unlocked idempotency reads above can race across different route
        # pairs sharing one request id, or same-pair requests with different
        # ids; recover the committed winner instead of leaking IntegrityError.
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
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_REQUEST_CONFLICT")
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


def _context_for_row(connection, store, row, *, lock, lock_tenant=True,
                     profile_exclusive=True):
    context = _load_bound_context(
        connection, store, profile_id=row["profile_id"], profile_version=row["profile_version"],
        job_id=row["job_id"], source_route_id=row["source_route_id"],
        destination_route_id=row["destination_route_id"], lock=lock,
        lock_tenant=lock_tenant, profile_exclusive=profile_exclusive,
    )
    _assert_snapshot(row, context)
    return context


def _lock_tenant_after_domain(connection, context, *, lock):
    if not lock or connection.dialect.name != "postgresql":
        return
    tenant = connection.execute(select(m.company_ats_tenants).where(
        m.company_ats_tenants.c.id == context["tenant_record_id"],
    ).with_for_update(read=True)).mappings().one_or_none()
    if (tenant is None or tenant["company_id"] != context["company_id"]
            or tenant["provider"] != context["provider"]
            or tenant["tenant_identifier"] != context["tenant"]):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
    if qualify_route_authority(connection, [context["destination"]])[0]["authority"] != "VERIFIED_ATS":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")


def _typed_enrollment_receipt(connection, row, operation_row, context, *, lock):
    collector_tenant = context["collector_tenant"]
    source_query = select(m.company_sources).where(
        m.company_sources.c.company_id == row["company_id"],
        m.company_sources.c.provider == row["provider"],
        m.company_sources.c.tenant == collector_tenant,
    ).order_by(m.company_sources.c.id)
    initial_sources = connection.execute(source_query).mappings().all()
    if lock:
        from services.company_discovery.source_host_locks import lock_company_source_hosts
        hosts = [context["collector_endpoint"], "https://" + context["origin"]["domain"]]
        hosts.extend(source["career_url"] for source in initial_sources if source["career_url"])
        lock_company_source_hosts(connection, hosts)
        if connection.dialect.name == "postgresql":
            source_query = source_query.with_for_update()
    sources = connection.execute(source_query).mappings().all()
    if ({source["id"] for source in initial_sources}
            != {source["id"] for source in sources}):
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    if not sources:
        return None
    if len(sources) != 1:
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    source = dict(sources[0])
    audit_rows = connection.execute(select(m.audit).where(
        m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
        m.audit.c.payload["discovery_operation_id"].as_string() == row["operation_id"],
    ).order_by(m.audit.c.id)).mappings().all()
    if len(audit_rows) != 1:
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    audit = dict(audit_rows[0])
    payload = audit["payload"] if isinstance(audit["payload"], dict) else {}
    attempt = payload.get("discovery_attempt")
    expected = {
        "company_source_id": source["id"],
        "provider": row["provider"],
        "tenant": collector_tenant,
        "discovery_request_id": row["id"],
        "discovery_operation_id": row["operation_id"],
        "verified_route_intent_id": row["id"],
        "verified_route_intent_fingerprint": row["fingerprint"],
        "source_route_id": row["source_route_id"],
        "destination_route_id": row["destination_route_id"],
        "endpoint": context["collector_endpoint"],
        "careers_url": source["career_url"],
        "discovery_authorization": "VERIFIED_ROUTE_TENANT",
    }
    if (audit["entity_id"] != row["company_id"]
            or type(attempt) is not int or not 1 <= attempt <= operation_row["attempt_count"]
            or any(type(payload.get(key)) is not type(value) or payload.get(key) != value
                   for key, value in expected.items())):
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    if (not source["enabled"] or not source["discovered_automatically"]
            or source["collector_source_id"] is None
            or source["endpoint"] != context["collector_endpoint"]
            or source["public_api_url"] != context["collector_endpoint"]
            or source["collection_strategy"] != "API"
            or source["career_url"] != payload["careers_url"]
            or not isinstance(source["career_url"], str)
            or not source["career_url"].startswith("https://")):
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    collector = connection.execute(select(m.job_sources).where(
        m.job_sources.c.id == source["collector_source_id"],
    )).mappings().one_or_none()
    tenant_record = connection.execute(select(m.company_ats_tenants).where(
        m.company_ats_tenants.c.id == source["ats_tenant_id"],
    )).mappings().one_or_none() if source["ats_tenant_id"] else None
    if (collector is None or collector["id"] != identity(row["provider"], collector_tenant)
            or collector["provider"] != row["provider"]
            or collector["tenant"] != collector_tenant or not collector["enabled"]
            or collector["strategy"] != "API" or tenant_record is None
            or tenant_record["company_id"] != row["company_id"]
            or tenant_record["provider"] != row["provider"]
            or tenant_record["tenant_identifier"] != collector_tenant):
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    return {
        "company_source_id": source["id"],
        "collector_source_id": source["collector_source_id"],
        "tenant_record_id": source["ats_tenant_id"],
        "endpoint": context["collector_endpoint"],
        "careers_url": source["career_url"],
        "attempt": attempt,
    }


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
    payload = _intent_payload(row, can_approve=(
        context["policy_enabled"] and context["collector_supported"]
        and row["state"] == "NEEDS_ORIGIN_REVIEW" and origin is not None
    ))
    payload["outcome"] = _route_intent_outcome(connection, row)
    return payload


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
    # FOR SHARE still blocks profile version updates, while remaining compatible
    # with the match foreign key's KEY SHARE lock during concurrent collection.
    profile_row = connection.execute(_lock_query(select(m.profiles).where(
        m.profiles.c.id == profile_id,
    ), connection, lock)).mappings().one_or_none()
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
    source = connection.execute(_lock_query(select(m.routes).where(
        m.routes.c.id == source_route_id, m.routes.c.job_id == job_id,
    ), connection, lock, exclusive=True)).mappings().one_or_none()
    if (source is None or source["company_id"] != company_id
            or route_authority(dict(source)) != "AGGREGATOR"):
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_ROUTE_BINDING_CHANGED")
    match = connection.execute(_lock_query(select(
        m.matches.c.id, m.matches.c.score,
    ).where(
        m.matches.c.job_id == job_id,
        m.matches.c.profile_id == profile_id,
        m.matches.c.profile_version == profile_version,
    ).limit(1), connection, lock)).mappings().one_or_none()
    policy = ((profile.get("preferences") or {}).get("company_discovery") or {})
    operation_mode = connection.execute(select(
        m.workspace_identity.c.operation_mode,
    ).where(m.workspace_identity.c.id == "workspace")).scalar_one_or_none()
    return bool(
        operation_mode == "PERSONAL"
        and policy.get("company_discovery_enabled", True) is True
        and match is not None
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
        return _intent_receipt(connection, row)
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
    return _intent_receipt(connection, dict(row, state="DISMISSED", revision=revision + 1))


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
    initial = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.profile_id == profile_id,
        m.verified_route_discovery_intents.c.request_id == request_id,
    )).mappings().one_or_none()
    if initial is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_INTENT_NOT_FOUND")
    from services.dedupe.ingestion_identity import lock_company_ingestion
    lock_company_ingestion(connection, [initial["company_id"]])
    row = _load_intent(connection, profile_id, request_id, lock=True)
    if row is None or row["company_id"] != initial["company_id"]:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_INTENT_NOT_FOUND")
    context = _context_for_row(connection, store, row, lock=True, lock_tenant=False)
    if row["profile_version"] != profile_version:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROFILE_STALE")
    if not context["policy_enabled"]:
        raise ValueError("COMPANY_DISCOVERY_DISABLED")
    if row["state"] == "QUEUED":
        if type(revision) is not int or revision not in {row["revision"], row["revision"] - 1}:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
        return _intent_receipt(connection, row)
    if row["state"] == "COALESCED":
        if type(revision) is not int or revision not in {row["revision"], row["revision"] - 1}:
            raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
        return _intent_receipt(connection, row)
    if type(revision) is not int or row["revision"] != revision:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_REVISION_CONFLICT")
    if row["state"] != "NEEDS_ORIGIN_REVIEW":
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_NOT_REVIEWABLE")

    origin = _origin_snapshot(connection, row["company_id"], lock=True)
    if origin is None:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN")
    if not context["collector_supported"]:
        raise ValueError("VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED")
    _lock_tenant_after_domain(connection, context, lock=True)
    origin_digest = _digest(origin)
    monitored_id = connection.execute(select(m.company_sources.c.id).where(
        m.company_sources.c.company_id == row["company_id"],
        m.company_sources.c.provider == row["provider"],
        m.company_sources.c.tenant == context["collector_tenant"],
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
        return _intent_receipt(connection, dict(row, state="COALESCED", revision=revision + 1))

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
    queued = dict(next_row, state="QUEUED", operation_id=operation_id)
    return _intent_receipt(connection, queued)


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
    initial = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.id == intent_id,
    )).mappings().one_or_none()
    if initial is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if lock:
        from services.dedupe.ingestion_identity import lock_company_ingestion
        lock_company_ingestion(connection, [initial["company_id"]])
    row = connection.execute(select(m.verified_route_discovery_intents).where(
        m.verified_route_discovery_intents.c.id == intent_id
    ).with_for_update() if lock and connection.dialect.name == "postgresql" else
        select(m.verified_route_discovery_intents).where(
            m.verified_route_discovery_intents.c.id == intent_id,
        )).mappings().one_or_none()
    if row is None or row["company_id"] != initial["company_id"]:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    # The typed worker later takes source-host fences for its enrollment
    # receipt. SHARE still fences profile-version updates while remaining
    # compatible with ordinary match inserts' FK KEY SHARE lock on profiles.
    # Keep approvals and state transitions on the default exclusive lock.
    context = _context_for_row(
        connection, store, row, lock=lock, lock_tenant=False,
        profile_exclusive=False,
    )
    if (not context["policy_enabled"] or not context["collector_supported"]
            or row["state"] != "QUEUED"):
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
    _lock_tenant_after_domain(connection, context, lock=lock)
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

    context = dict(context, origin=origin)
    receipt = _typed_enrollment_receipt(
        connection, dict(row), dict(operation_row), context, lock=lock,
    )
    if receipt is not None:
        context = dict(context, enrollment_receipt=receipt)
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
        "fingerprint": row["fingerprint"],
        "provider": row["provider"],
        "tenant": context["collector_tenant"],
        "source_route_id": row["source_route_id"],
        "destination_route_id": row["destination_route_id"],
        "destination_url": context["destination_url"],
        "collector_endpoint": context["collector_endpoint"],
        "attempt_count": operation_row["attempt_count"],
        "enrollment_receipt": receipt,
    }
