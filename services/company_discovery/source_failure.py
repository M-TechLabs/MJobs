"""Bounded KNOWN_SOURCE_BROKEN trigger for configured first-party collectors.

When a configured Greenhouse/Lever/Workable collector bound to one verified employer
source fails structurally (gone endpoint, changed/invalid board contract) or
reaches the bounded retryable-failure threshold, queue one reviewable
rediscovery operation for the owning profile. The trigger is read/write scoped
to persisted source health and never fetches by itself; the worker revalidates
the exact binding, verified employer origin, profile policy, and current broken
source state before any egress or enrollment.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.domain.operation_errors import source_collection_error_category
from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.automation.global_switches import company_discovery_profile_enabled
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.sources import _url
from workers.dispatch import enqueue_operation


FIRST_PARTY_PROVIDERS = frozenset({
    "greenhouse", "lever", "recruitee", "smartrecruiters", "workable",
})
STRUCTURAL_FAILURES = frozenset({
    "SOURCE_HTTP_404",
    "SOURCE_HTTP_410",
    "SOURCE_CHANGED",
    "SOURCE_INVALID_FORMAT",
    "SOURCE_INVALID_JSON",
    "SOURCE_INVALID_CONTENT_TYPE",
})
MAX_RETRYABLE_FAILURES = 3
_MARKER_KEYS = (
    "source_broken_id",
    "source_broken_collector_id",
    "source_broken_failure_kind",
    "source_broken_fingerprint",
)
_CONFLICTING_KEYS = (
    "discovery_request_id",
    "monitoring_source_id",
    "monitoring_revision",
    "verified_route_intent_id",
    "verified_route_intent_fingerprint",
    "fixture_monitoring",
    "fixture_source_id",
    "aggregator_bootstrap",
)
_FAILURE_KINDS = frozenset({"STRUCTURAL", "RETRYABLE"})
_QUEUED_ACTION = "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"
_ENROLLED_ACTION = "COMPANY_SOURCE_DISCOVERED"


class SourceBrokenAuthorizationError(PublicFetchError):
    """Local revocation of a broken-source rediscovery, never a provider failure."""


def classify_collection_failure(failure, operation_category):
    """Classify an already-sanitized collection failure for the bounded trigger.

    Uses the raw provider error only to decide whether this exact failure is
    structural or retryable; the worker never persists exception text.
    """
    from services.discovery.sources.errors import SourceError
    code = failure.code if isinstance(failure, SourceError) else None
    if type(code) is str and code in STRUCTURAL_FAILURES:
        return "STRUCTURAL"
    if operation_category == "NETWORK_ERROR":
        return "RETRYABLE"
    return None


def _personal(connection):
    return connection.execute(select(m.workspace_identity.c.operation_mode).where(
        m.workspace_identity.c.id == "workspace")).scalar_one_or_none() == "PERSONAL"


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _candidate(bound, company):
    return {
        "company_name": company["name"],
        "company_website": bound["career_url"],
        "application_url": bound["public_api_url"] or bound["endpoint"],
        "ats_provider": bound["provider"],
        "ats_tenant": bound["tenant"],
        "trigger_evidence": ["KNOWN_SOURCE_BROKEN"],
    }


def _resolution(resolved):
    return {
        "company_id": resolved["company_id"],
        "confidence": resolved["confidence"],
        "evidence": list(resolved["evidence"]),
    }


def _fingerprint(bound, collector, profile, candidate, resolution, failure_kind):
    return _digest({
        "schema": 1,
        "trigger": "KNOWN_SOURCE_BROKEN",
        "company_id": bound["company_id"],
        "source_broken_id": bound["id"],
        "source_broken_collector_id": collector["id"],
        "provider": bound["provider"],
        "tenant": bound["tenant"],
        "career_url": bound["career_url"],
        "profile_id": profile["id"],
        "profile_version": profile["version"],
        "candidate": candidate,
        "resolution": resolution,
        "failure_kind": failure_kind,
    })


def _operation_params(bound, collector, profile, company, resolved, failure_kind):
    candidate = _candidate(bound, company)
    resolution = _resolution(resolved)
    return {
        "candidate": candidate,
        "fetch_mode": "PUBLIC_HTTPS",
        "trigger_reason": "KNOWN_SOURCE_BROKEN",
        "profile_id": profile["id"],
        "profile_version": profile["version"],
        "resolution": resolution,
        "source_broken_id": bound["id"],
        "source_broken_collector_id": collector["id"],
        "source_broken_failure_kind": failure_kind,
        "source_broken_fingerprint": _fingerprint(
            bound, collector, profile, candidate, resolution, failure_kind),
    }


def _verified_employer_resolution(store, connection, company, bound, *, lock):
    if bound.get("identity_authorization") is not None:
        from services.company_discovery.requests import authorize_confirmed_source

        try:
            resolved = authorize_confirmed_source(connection, bound, lock=lock)
        except (PublicFetchError, ValueError, TypeError, KeyError, NoResultFound):
            return None
        if (resolved.get("company_id") != bound["company_id"]
                or "USER_CONFIRMED_DOMAIN" not in (resolved.get("evidence") or [])):
            return None
        try:
            confidence = float(bound.get("confidence") or 0.0)
        except (TypeError, ValueError):
            return None
        return {
            "company_id": resolved["company_id"],
            "confidence": confidence,
            "evidence": ["USER_CONFIRMED_DOMAIN"],
        }
    try:
        resolved = resolve_public_company(
            store, {"company_name": company["name"], "company_website": bound["career_url"]},
            connection=connection, lock_verified=lock,
        )
    except (PublicFetchError, ValueError, TypeError):
        return None
    if (resolved.get("company_id") != bound["company_id"]
            or "VERIFIED_DOMAIN_MATCH" not in (resolved.get("evidence") or [])):
        return None
    return resolved


def _network_failure_code(code):
    """Accept both legacy provider codes and the persisted public category.

    Raw httpx failures are persisted as the canonical ``NETWORK_ERROR``
    category, while SourceError network/timeout codes map to it.
    """
    return (isinstance(code, str)
            and (code == "NETWORK_ERROR"
                 or source_collection_error_category(code) == "NETWORK_ERROR"))


def _stored_failure_matches(collector, failure_kind, *, allow_collecting=False):
    status = collector["health_status"]
    if status not in {"FAILED", "RATE_LIMITED"} and not (
            allow_collecting and status == "COLLECTING"):
        return False
    if collector["last_failure_kind"] != failure_kind:
        return False
    failures = int(collector["consecutive_failures"] or 0)
    if failures < 1:
        return False
    code = collector["last_error"]
    if failure_kind == "RETRYABLE":
        return (failures >= MAX_RETRYABLE_FAILURES
                and _network_failure_code(code))
    if failure_kind != "STRUCTURAL":
        return False
    # Some provider errors (for example SOURCE_HTTP_404) are sanitized to a
    # fixed boundary failure before persistence; last_failure_kind is the
    # sanitized structural classification recorded by the failure handler.
    return code is None or (isinstance(code, str) and code in STRUCTURAL_FAILURES)


def _authority_id(operation_id):
    return identity("broken-source-authority", operation_id)


def _enrollment_id(operation_id):
    return identity("broken-source-enrollment", operation_id)


def _task_key(source_id, profile_id, profile_version, last_success,
              binding_fingerprint=None, authorization_receipt=None,
              authorization_receipt_issued_at=None):
    parts = ["company-source-broken-v1", source_id, profile_id,
             profile_version, last_success or "never"]
    if binding_fingerprint is not None:
        parts.append(binding_fingerprint)
    if authorization_receipt is not None:
        parts.append(authorization_receipt)
    if authorization_receipt_issued_at is not None:
        parts.append(authorization_receipt_issued_at)
    return identity(*parts)


def _queued_authority(connection, operation_id):
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == _authority_id(operation_id),
    )).mappings().one_or_none()
    if row is not None:
        return row
    # Operations queued before the keyed receipt used a random audit ID.
    rows = connection.execute(select(m.audit).where(
        m.audit.c.action == _QUEUED_ACTION,
        m.audit.c.payload["operation_id"].as_string() == operation_id,
    ).limit(2)).mappings().all()
    if len(rows) > 1:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    return rows[0] if rows else None


def _instant(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _authorization_receipt(connection, bound):
    """Return the live reviewed approval receipt digest and its issuance time."""
    reference = bound.get("identity_authorization")
    if not isinstance(reference, dict):
        return None, None
    digest = _digest(reference)
    request_id = reference.get("request_id")
    operation_id = reference.get("operation_id")
    revision = reference.get("revision")
    website = reference.get("website")
    proof_sha256 = reference.get("proof_sha256")
    if (not isinstance(request_id, str) or not request_id
            or not isinstance(operation_id, str) or not operation_id
            or type(revision) is not int or revision < 1
            or not isinstance(website, str) or not website
            or not isinstance(proof_sha256, str) or not proof_sha256):
        return digest, None
    rows = connection.execute(select(
        m.audit.c.timestamp, m.audit.c.payload,
    ).where(
        m.audit.c.entity_id == request_id,
        m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
    )).mappings().all()
    issued = []
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, dict):
            continue
        evidence = payload.get("domain_evidence")
        if (payload.get("operation_id") == operation_id
                and payload.get("authorization") == "USER_CONFIRMED_DOMAIN"
                and payload.get("website") == website
                and payload.get("reviewed_revision") == revision - 1
                and isinstance(evidence, list) and len(evidence) == 1
                and isinstance(evidence[0], dict)
                and evidence[0].get("sha256") == proof_sha256):
            observed = _instant(row["timestamp"])
            if observed is not None:
                issued.append(observed)
    return digest, (max(issued) if issued else None)


def _queued_during_receipt(connection, operation_id, receipt_issued):
    if receipt_issued is None:
        return False
    queued = _queued_authority(connection, operation_id)
    if queued is None:
        return False
    observed = _instant(queued["timestamp"])
    return observed is not None and observed >= receipt_issued


def _episode_identity_generations(connection, bound, profile_id,
                                  profile_version, last_success):
    """Return whether legacy or receipt-aware identity generations exist."""
    payloads = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.action == _QUEUED_ACTION,
        m.audit.c.entity_id == bound["id"],
        m.audit.c.payload["profile_id"].as_string() == profile_id,
        m.audit.c.payload["profile_version"].as_string() == profile_version,
    )).scalars().all()
    fingerprint_aware = False
    digest_aware = False
    receipt_aware = False
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        fingerprint = payload.get("binding_fingerprint")
        operation_id = payload.get("operation_id")
        if (payload.get("company_source_id") != bound["id"]
                or payload.get("last_success") != last_success
                or not isinstance(fingerprint, str) or not fingerprint
                or not isinstance(operation_id, str) or not operation_id):
            continue
        expected_legacy = identity("operation-task", "COMPANY_DISCOVER", _task_key(
            bound["id"], profile_id, profile_version, last_success, fingerprint))
        if operation_id == expected_legacy:
            fingerprint_aware = True
        receipt = payload.get("authorization_receipt")
        if isinstance(receipt, str) and receipt:
            expected_digest = identity("operation-task", "COMPANY_DISCOVER", _task_key(
                bound["id"], profile_id, profile_version, last_success,
                fingerprint, receipt))
            if operation_id == expected_digest:
                digest_aware = True
            issued = payload.get("authorization_receipt_issued_at")
            if isinstance(issued, str) and issued:
                expected_receipt = identity("operation-task", "COMPANY_DISCOVER", _task_key(
                    bound["id"], profile_id, profile_version, last_success,
                    fingerprint, receipt, issued))
                if operation_id == expected_receipt:
                    receipt_aware = True
    return fingerprint_aware, digest_aware, receipt_aware


def _operation_matches_episode(operation_params, params, bound, profile_id,
                               profile_version):
    return isinstance(operation_params, dict) and (
        operation_params.get("source_broken_fingerprint")
        == params["source_broken_fingerprint"]
        and operation_params.get("source_broken_id") == bound["id"]
        and operation_params.get("profile_id") == profile_id
        and operation_params.get("profile_version") == profile_version
    )


def _queued_recovery_lacks_current_authority(
        connection, active, bound_id, collector_id, fingerprint,
        receipt_digest, receipt_issued):
    active_params = active["params"]
    if not isinstance(active_params, dict):
        return False
    if active_params.get("trigger_reason") != "KNOWN_SOURCE_BROKEN":
        return False
    if any(not isinstance(active_params.get(key), str) or not active_params.get(key)
           for key in _MARKER_KEYS):
        return False
    if (active_params.get("source_broken_id") != bound_id
            or active_params.get("source_broken_collector_id") != collector_id
            or active_params.get("source_broken_fingerprint") != fingerprint):
        return True
    if receipt_digest is None:
        return False
    queued = _queued_authority(connection, active["id"])
    if queued is None or not isinstance(queued.get("payload"), dict):
        return False
    payload = queued["payload"]
    stored_receipt = payload.get("authorization_receipt")
    if stored_receipt is not None and stored_receipt != receipt_digest:
        return True
    if receipt_issued is None:
        return False
    if stored_receipt is None:
        return not _queued_during_receipt(connection, active["id"], receipt_issued)
    stored_issued = payload.get("authorization_receipt_issued_at")
    if stored_issued is None:
        return not _queued_during_receipt(connection, active["id"], receipt_issued)
    return stored_issued != receipt_issued.isoformat()


def queue_broken_source_rediscovery(store, collector_id, profile_id, failure_kind):
    """Queue at most one KNOWN_SOURCE_BROKEN rediscovery for a failure episode."""
    if (not isinstance(collector_id, str) or not collector_id
            or not isinstance(profile_id, str) or not profile_id
            or failure_kind not in _FAILURE_KINDS):
        return None
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        if not _personal(connection):
            return None
        collector = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == collector_id)).mappings().one_or_none()
        if collector is None or not collector["enabled"]:
            return None
        if collector["provider"] not in FIRST_PARTY_PROVIDERS:
            return None
        if collector["strategy"] != "API":
            return None
        if not _stored_failure_matches(collector, failure_kind):
            return None
        rows = connection.execute(select(m.company_sources).where(
            m.company_sources.c.collector_source_id == collector_id,
        ).order_by(m.company_sources.c.id)).mappings().all()
        if len(rows) != 1:
            return None
        bound = dict(rows[0])
        if (not bound["enabled"] or not bound["discovered_automatically"]
                or not bound["career_url"]
                or bound["provider"] not in FIRST_PARTY_PROVIDERS
                or bound["provider"] != collector["provider"]
                or bound["tenant"] != collector["tenant"]
                or bound["collection_strategy"] != "API"
                or (bound["public_api_url"] and bound["endpoint"] != bound["public_api_url"])
                or not isinstance(bound["career_url"], str)
                or not bound["career_url"].startswith("https://")):
            return None
        try:
            _url(bound["career_url"], "CAREER_URL")
        except ValueError:
            return None
        company = connection.execute(select(m.companies).where(
            m.companies.c.id == bound["company_id"])).mappings().one_or_none()
        if company is None:
            return None
        try:
            profile = store.profile(profile_id, connection=connection)
        except (NoResultFound, ValueError):
            return None
        if not company_discovery_profile_enabled(profile):
            return None
        resolved = _verified_employer_resolution(
            store, connection, company, bound, lock=True,
        )
        if resolved is None:
            return None
        params = _operation_params(bound, collector, profile, company, resolved, failure_kind)
        receipt_digest, receipt_issued = _authorization_receipt(connection, bound)
        receipt_issued_key = (receipt_issued.isoformat()
                              if receipt_issued is not None else None)
        # One current active COMPANY_DISCOVER operation per company (from any
        # trigger); stale queued broken-source recoveries that lost their
        # current binding or authority cannot block fresh admission. One
        # deterministic operation per (source, profile version, last success)
        # failure episode. Replays never rewrite an existing row.
        active_rows = connection.execute(select(m.operations).where(
            m.operations.c.kind == "COMPANY_DISCOVER",
            m.operations.c.entity_id == bound["company_id"],
            m.operations.c.state.in_(("QUEUED", "RUNNING")),
        )).mappings().all()
        for active in active_rows:
            if (active["state"] == "QUEUED"
                    and _queued_recovery_lacks_current_authority(
                        connection, active, bound["id"], collector_id,
                        params["source_broken_fingerprint"],
                        receipt_digest, receipt_issued)):
                # A queued recovery whose old binding or authority is no
                # longer current can only refuse typed; it must not block a
                # fresh approved recovery for the current binding.
                continue
            return None
        task_key = _task_key(
            bound["id"], profile_id, profile["version"], bound["last_success"],
            params["source_broken_fingerprint"], receipt_digest, receipt_issued_key,
        )
        operation_id = identity("operation-task", "COMPANY_DISCOVER", task_key)
        if connection.execute(select(m.operations.c.id).where(
                m.operations.c.id == operation_id)).first() is not None:
            return None
        # Preserve same-binding idempotency for pre-receipt identities, but
        # never let a stale generation shadow a current or restored approval.
        fingerprint_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
            bound["id"], profile_id, profile["version"], bound["last_success"],
            params["source_broken_fingerprint"],
        ))
        legacy_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
            bound["id"], profile_id, profile["version"], bound["last_success"],
        ))
        generations = _episode_identity_generations(
            connection, bound, profile_id, profile["version"], bound["last_success"],
        )
        fingerprint_aware, digest_aware, receipt_aware = generations
        fingerprint_row = connection.execute(select(m.operations.c.params).where(
            m.operations.c.id == fingerprint_id)).scalar_one_or_none()
        if _operation_matches_episode(
                fingerprint_row, params, bound, profile_id, profile["version"]):
            if receipt_digest is None:
                return None
            if (not digest_aware and not receipt_aware
                    and _queued_during_receipt(
                        connection, fingerprint_id, receipt_issued)):
                return None
        if receipt_digest is not None:
            previous_receipt_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
                bound["id"], profile_id, profile["version"], bound["last_success"],
                params["source_broken_fingerprint"], receipt_digest,
            ))
            previous_receipt_row = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == previous_receipt_id)).scalar_one_or_none()
            if _operation_matches_episode(
                    previous_receipt_row, params, bound, profile_id, profile["version"]):
                if (not receipt_aware
                        and _queued_during_receipt(
                            connection, previous_receipt_id, receipt_issued)):
                    return None
        legacy_row = connection.execute(select(m.operations.c.params).where(
            m.operations.c.id == legacy_id)).scalar_one_or_none()
        if _operation_matches_episode(
                legacy_row, params, bound, profile_id, profile["version"]):
            if receipt_digest is None:
                if not (fingerprint_aware or digest_aware or receipt_aware):
                    return None
            elif (not (fingerprint_aware or digest_aware or receipt_aware)
                    and _queued_during_receipt(
                        connection, legacy_id, receipt_issued)):
                return None
        operation_id = enqueue_operation(
            store, "COMPANY_DISCOVER", bound["company_id"], params,
            connection=connection, task_key=task_key,
        )
        payload = {
            "company_source_id": bound["id"],
            "company_id": bound["company_id"],
            "collector_source_id": collector_id,
            "provider": bound["provider"],
            "profile_id": profile_id,
            "profile_version": profile["version"],
            "operation_id": operation_id,
            "failure_kind": failure_kind,
            "error_code": collector["last_error"],
            "consecutive_failures": int(collector["consecutive_failures"] or 0),
            "last_success": bound["last_success"],
            "binding_fingerprint": params["source_broken_fingerprint"],
        }
        if receipt_digest is not None:
            payload["authorization_receipt"] = receipt_digest
            if receipt_issued_key is not None:
                payload["authorization_receipt_issued_at"] = receipt_issued_key
        connection.execute(m.audit.insert().values(
            id=_authority_id(operation_id), entity_id=bound["id"], action=_QUEUED_ACTION,
            payload=payload, timestamp=now()))
        return operation_id


def _has_competing_active_rediscovery(connection, operation_id, company_id, source_id,
                                      collector_id, binding_fingerprint,
                                      receipt_digest, receipt_issued):
    rows = connection.execute(select(m.operations).where(
        m.operations.c.id != operation_id,
        m.operations.c.kind == "COMPANY_DISCOVER",
        m.operations.c.entity_id == company_id,
        m.operations.c.state.in_(("QUEUED", "RUNNING")),
        m.operations.c.params["trigger_reason"].as_string() == "KNOWN_SOURCE_BROKEN",
        m.operations.c.params["source_broken_id"].as_string() == source_id,
    )).mappings().all()
    for row in rows:
        if row["state"] == "RUNNING":
            return True
        if not _queued_recovery_lacks_current_authority(
                connection, row, source_id, collector_id, binding_fingerprint,
                receipt_digest, receipt_issued):
            return True
    return False


def _validate_authorization(connection, store, operation, *, lock=False):
    if not isinstance(operation, dict) or operation.get("kind") != "COMPANY_DISCOVER":
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    params = operation.get("params")
    if not isinstance(params, dict):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if any(key in params for key in _CONFLICTING_KEYS):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if any(not isinstance(params.get(key), str) or not params.get(key)
           for key in _MARKER_KEYS):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    failure_kind = params["source_broken_failure_kind"]
    if failure_kind not in _FAILURE_KINDS:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if params.get("trigger_reason") != "KNOWN_SOURCE_BROKEN":
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if params.get("fetch_mode") != "PUBLIC_HTTPS":
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if not _personal(connection):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    operation_id = operation.get("id")
    current_query = select(m.operations).where(m.operations.c.id == operation_id)
    current = connection.execute(
        current_query.with_for_update() if lock else current_query).mappings().one_or_none()
    if (current is None or current["kind"] != "COMPANY_DISCOVER"
            or current["entity_id"] != operation.get("entity_id")
            or current["state"] not in {"QUEUED", "RUNNING"}
            or current["state"] != operation.get("state")
            or current["attempt_count"] != operation.get("attempt_count")
            or current["cancel_requested"]
            or _canonical_json(current["params"]) != _canonical_json(params)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    queued = _queued_authority(connection, operation_id)
    if (queued is None or queued["action"] != _QUEUED_ACTION
            or queued["entity_id"] != params["source_broken_id"]
            or not isinstance(queued["payload"], dict)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    payload = queued["payload"]
    if (payload.get("operation_id") != operation_id
            or payload.get("company_source_id") != params["source_broken_id"]
            or payload.get("company_id") != current["entity_id"]
            or payload.get("collector_source_id") != params["source_broken_collector_id"]
            or payload.get("profile_id") != params.get("profile_id")
            or payload.get("profile_version") != params.get("profile_version")
            or payload.get("failure_kind") != failure_kind
            or (queued["id"] == _authority_id(operation_id)
                and payload.get("binding_fingerprint") != params["source_broken_fingerprint"])
            or "last_success" not in payload):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    bound = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == params["source_broken_id"],
    )).mappings().one_or_none()
    if bound is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    bound = dict(bound)
    collector = connection.execute(select(m.job_sources).where(
        m.job_sources.c.id == params["source_broken_collector_id"],
    )).mappings().one_or_none()
    if collector is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    collector = dict(collector)
    company = connection.execute(select(m.companies).where(
        m.companies.c.id == bound["company_id"])).mappings().one_or_none()
    if company is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    company = dict(company)
    if (operation.get("entity_id") != bound["company_id"]
            or not bound["enabled"] or not bound["discovered_automatically"]
            or not bound["career_url"]
            or bound["collector_source_id"] != collector["id"]
            or [row for row in connection.execute(select(
                m.company_sources.c.id,
            ).where(
                m.company_sources.c.collector_source_id == collector["id"],
            ).order_by(m.company_sources.c.id).limit(2)).scalars()] != [bound["id"]]
            or bound["provider"] not in FIRST_PARTY_PROVIDERS
            or bound["provider"] != collector["provider"]
            or bound["provider"] != payload.get("provider")
            or bound["tenant"] != collector["tenant"]
            or bound["collection_strategy"] != "API"
            or (bound["public_api_url"] and bound["endpoint"] != bound["public_api_url"])
            or not collector["enabled"]
            or collector["strategy"] != "API"
            or not isinstance(bound["career_url"], str)
            or not bound["career_url"].startswith("https://")):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    receipt_digest, receipt_issued = _authorization_receipt(connection, bound)
    if _has_competing_active_rediscovery(
            connection, operation_id, bound["company_id"], bound["id"],
            collector["id"], params["source_broken_fingerprint"],
            receipt_digest, receipt_issued):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    try:
        _url(bound["career_url"], "CAREER_URL")
    except ValueError:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED") from None
    running = current["state"] == "RUNNING" and current["attempt_count"] > 0
    allow_collecting = collector["health_status"] == "COLLECTING" and running
    recovered_for_operation = (
        running and collector["health_status"] in {"HEALTHY", "PARTIAL"}
        and collector["last_success"] is not None
        and int(collector["consecutive_failures"] or 0) == 0
        and collector["last_error"] is None
        and collector["last_failure_kind"] is None
    )
    if not recovered_for_operation and not _stored_failure_matches(
            collector, failure_kind, allow_collecting=allow_collecting):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    profile_id = params.get("profile_id")
    if not isinstance(profile_id, str) or not profile_id:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    try:
        profile = store.profile(profile_id, connection=connection)
    except (NoResultFound, ValueError):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED") from None
    if (profile.get("version") != params.get("profile_version")
            or not company_discovery_profile_enabled(profile)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    resolved = _verified_employer_resolution(
        store, connection, company, bound, lock=False,
    )
    if resolved is None:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    expected = _operation_params(bound, collector, profile, company, resolved, failure_kind)
    if _canonical_json(params) != _canonical_json(expected):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    receipt_issued_key = (receipt_issued.isoformat()
                          if receipt_issued is not None else None)
    task_base = (
        params["source_broken_id"], params.get("profile_id"),
        params.get("profile_version"), payload["last_success"],
        params["source_broken_fingerprint"],
    )
    accepted_ids = {
        identity("operation-task", "COMPANY_DISCOVER", _task_key(*task_base)),
        identity("operation-task", "COMPANY_DISCOVER", _task_key(
            params["source_broken_id"], params.get("profile_id"),
            params.get("profile_version"), payload["last_success"],
        )),
    }
    if receipt_digest is not None:
        digest_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
            *task_base, receipt_digest))
        accepted_ids.add(digest_id)
        if receipt_issued_key is not None:
            receipt_id = identity("operation-task", "COMPANY_DISCOVER", _task_key(
                *task_base, receipt_digest, receipt_issued_key))
            accepted_ids.add(receipt_id)
        else:
            receipt_id = digest_id
        stored_receipt = payload.get("authorization_receipt")
        if stored_receipt is not None and stored_receipt != receipt_digest:
            raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
        stored_issued = payload.get("authorization_receipt_issued_at")
        if (stored_issued is not None and receipt_issued_key is not None
                and stored_issued != receipt_issued_key):
            raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if operation_id not in accepted_ids:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    if (receipt_digest is not None and operation_id != receipt_id
            and not _queued_during_receipt(
                connection, operation_id, receipt_issued)):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    source_authorization = None
    reference = bound.get("identity_authorization")
    if reference is not None:
        if not isinstance(reference, dict):
            raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
        source_authorization = {
            key: reference.get(key) for key in (
                "kind", "request_id", "revision", "operation_id",
                "website", "proof_sha256",
            )
        }
        if (source_authorization["kind"] != "USER_CONFIRMED_DOMAIN"
                or any(not isinstance(source_authorization[key], str)
                       or not source_authorization[key]
                       for key in ("request_id", "operation_id", "website", "proof_sha256"))
                or type(source_authorization["revision"]) is not int
                or source_authorization["revision"] < 1):
            raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    # The recovered source keeps the live reviewed identity basis: a
    # user-confirmed domain was not independently verified by discovery, so
    # its enrollment receipt must carry the reviewed-enrollment method and
    # verification flag rather than an official-board verification claim.
    reviewed_identity = source_authorization is not None
    receipt = {
        "company_source_id": bound["id"], "provider": bound["provider"],
        "tenant": bound["tenant"], "careers_url": bound["career_url"],
        "endpoint": bound["endpoint"], "collection_strategy": bound["collection_strategy"],
        "discovery_method": (
            "USER_CONFIRMED_ATS_BOARD" if reviewed_identity
            else "VERIFIED_OFFICIAL_ATS_BOARD"
        ),
        "independent_verification": not reviewed_identity,
        "discovery_authorization": "KNOWN_SOURCE_BROKEN",
        "discovery_operation_id": operation_id,
        "source_broken_id": bound["id"], "source_broken_collector_id": collector["id"],
    }
    existing = connection.execute(select(m.audit).where(
        m.audit.c.id == _enrollment_id(operation_id),
    )).mappings().one_or_none()
    if existing is not None and (existing["action"] != _ENROLLED_ACTION
            or existing["entity_id"] != bound["company_id"]
            or _canonical_json(existing["payload"]) != _canonical_json(receipt)):
        raise ValueError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    if recovered_for_operation and existing is None and queued["id"] == _authority_id(operation_id):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    authorization = None
    if source_authorization is not None:
        authorization = {
            "authorization": "USER_CONFIRMED_DOMAIN",
            "company_id": bound["company_id"],
            "source_authorization": source_authorization,
        }
    return receipt, existing, authorization


def _requires_source_broken_authority(connection, operation, params):
    """Decide from durable state as well as params, which can lose markers.

    Monitoring rediscovery carries its own authority. Any other
    KNOWN_SOURCE_BROKEN operation is unmarked only when it is still the exact
    explicit request its content-derived id was computed from.
    """
    if any(key in params for key in _MARKER_KEYS):
        return True
    operation_id = operation.get("id")
    if _queued_authority(connection, operation_id) is not None:
        return True
    return (params.get("trigger_reason") == "KNOWN_SOURCE_BROKEN"
            and not params.get("monitoring_source_id")
            and operation_id != identity(
                "COMPANY_DISCOVER", operation.get("entity_id"), params))


def validate_source_broken_dispatch(connection, store, operation):
    """Reject missing, partial or mixed markers before worker client creation.

    Returns True when the operation runs under broken-source authority.
    """
    if not isinstance(operation, dict) or operation.get("kind") != "COMPANY_DISCOVER":
        return False
    params = operation.get("params")
    if not isinstance(params, dict):
        return False
    if not _requires_source_broken_authority(connection, operation, params):
        return False
    _validate_authorization(connection, store, operation)
    return True


def authorize_source_broken_rediscovery(store, operation, *, connection=None):
    """Revalidate the broken-source binding and origin before any egress.

    Returns the live reviewed-source authorization when the bound source uses
    USER_CONFIRMED_DOMAIN identity, otherwise None for verified-domain sources.
    """
    try:
        with (nullcontext(connection) if connection is not None
              else store.engine.connect()) as active:
            _receipt, _existing, authorization = _validate_authorization(
                active, store, operation)
            return authorization
    except ValueError as failure:
        raise SourceBrokenAuthorizationError(str(failure)) from None


class SourceBrokenEnrollmentGuard:
    """Carry the claimed operation through source preservation and collection."""

    def __init__(self, store, operation):
        self.store = store
        self.operation = operation
        self.source_id = operation["params"]["source_broken_id"]
        self.source_broken_collector_id = operation["params"]["source_broken_collector_id"]

    def __call__(self, connection):
        authorize_source_broken_rediscovery(self.store, self.operation, connection=connection)

    def bind_ats(self, connection, *, company_id, provider, tenant, career_url, endpoint):
        """Record one exact enrollment for the source already owned by this operation."""
        try:
            receipt, existing, _authorization = _validate_authorization(
                connection, self.store, self.operation, lock=True)
            if (self.operation["state"] != "RUNNING" or self.operation["entity_id"] != company_id
                    or (provider, tenant, _url(career_url, "CAREER_URL"), _url(endpoint, "ENDPOINT"))
                    != (receipt["provider"], receipt["tenant"], receipt["careers_url"], receipt["endpoint"])):
                raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
            bound_row = connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source_id,
            )).mappings().one_or_none()
            if bound_row is None:
                raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
            authority_receipt, authority_issued = _authorization_receipt(
                connection, dict(bound_row),
            )
            if _has_competing_active_rediscovery(
                    connection, self.operation["id"], company_id, self.source_id,
                    self.source_broken_collector_id,
                    self.operation["params"]["source_broken_fingerprint"],
                    authority_receipt, authority_issued):
                raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
            if existing is None:
                # The primary key locates this receipt even if a payload field
                # changes. Subsequent attempts validate the original in place.
                connection.execute(m.audit.insert().values(
                    id=_enrollment_id(self.operation["id"]), entity_id=company_id,
                    action=_ENROLLED_ACTION, payload=receipt, timestamp=now()))
            return receipt
        except ValueError as failure:
            raise SourceBrokenAuthorizationError(str(failure)) from None
