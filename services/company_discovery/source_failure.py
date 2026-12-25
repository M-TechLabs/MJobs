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

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.domain.operation_errors import source_collection_error_category
from packages.persistence import models as m
from packages.persistence.store import identity
from services.automation.global_switches import company_discovery_profile_enabled
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.sources import _url
from workers.dispatch import enqueue_operation


FIRST_PARTY_PROVIDERS = frozenset({
    "ashby", "greenhouse", "lever", "recruitee", "smartrecruiters", "workable",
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


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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


def _verified_employer_resolution(store, connection, company, bound, *, lock):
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


def _running_broken_operation(connection, operation, params):
    """Prove the claimed operation itself owns the current COLLECTING attempt."""
    operation_id = operation.get("id")
    attempt = operation.get("attempt_count")
    if (not isinstance(operation_id, str) or not operation_id
            or type(attempt) is not int or attempt < 1):
        return False
    current = connection.execute(select(
        m.operations.c.kind, m.operations.c.entity_id, m.operations.c.state,
        m.operations.c.attempt_count, m.operations.c.params,
    ).where(m.operations.c.id == operation_id)).mappings().one_or_none()
    if (current is None or current["kind"] != "COMPANY_DISCOVER"
            or current["entity_id"] != operation.get("entity_id")
            or current["state"] != "RUNNING"
            or current["attempt_count"] != attempt):
        return False
    stored = current["params"] if isinstance(current["params"], dict) else {}
    return (
        stored.get("trigger_reason") == "KNOWN_SOURCE_BROKEN"
        and stored.get("source_broken_id") == params["source_broken_id"]
        and stored.get("source_broken_fingerprint") == params["source_broken_fingerprint"]
    )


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
        candidate = _candidate(bound, company)
        resolution = _resolution(resolved)
        fingerprint = _fingerprint(
            bound, collector, profile, candidate, resolution, failure_kind,
        )
        params = {
            "candidate": candidate,
            "fetch_mode": "PUBLIC_HTTPS",
            "trigger_reason": "KNOWN_SOURCE_BROKEN",
            "profile_id": profile_id,
            "profile_version": profile["version"],
            "resolution": resolution,
            "source_broken_id": bound["id"],
            "source_broken_collector_id": collector_id,
            "source_broken_failure_kind": failure_kind,
            "source_broken_fingerprint": fingerprint,
        }
        # One active COMPANY_DISCOVER operation per company (from any trigger),
        # and one deterministic operation per (source, profile version, last
        # success) failure episode. Replays never rewrite an existing row.
        active = connection.execute(select(m.operations.c.id).where(
            m.operations.c.kind == "COMPANY_DISCOVER",
            m.operations.c.entity_id == bound["company_id"],
            m.operations.c.state.in_(("QUEUED", "RUNNING")),
        ).limit(1)).scalar_one_or_none()
        if active is not None:
            return None
        task_key = identity(
            "company-source-broken-v1", bound["id"], profile_id,
            profile["version"], bound["last_success"] or "never",
        )
        operation_id = identity("operation-task", "COMPANY_DISCOVER", task_key)
        if connection.execute(select(m.operations.c.id).where(
                m.operations.c.id == operation_id)).first() is not None:
            return None
        operation_id = enqueue_operation(
            store, "COMPANY_DISCOVER", bound["company_id"], params,
            connection=connection, task_key=task_key,
        )
        store._audit(connection, bound["id"], _QUEUED_ACTION, {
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
        })
        return operation_id


def _validate_authorization(connection, store, operation):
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
            or bound["provider"] not in FIRST_PARTY_PROVIDERS
            or bound["provider"] != collector["provider"]
            or bound["tenant"] != collector["tenant"]
            or not collector["enabled"]
            or collector["strategy"] != "API"
            or not isinstance(bound["career_url"], str)
            or not bound["career_url"].startswith("https://")):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    try:
        _url(bound["career_url"], "CAREER_URL")
    except ValueError:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED") from None
    running = (
        _running_broken_operation(connection, operation, params)
        if collector["health_status"] in {"COLLECTING", "HEALTHY", "PARTIAL"}
        else False
    )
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
    candidate = _candidate(bound, company)
    resolution = _resolution(resolved)
    if (params.get("candidate") != candidate
            or params.get("resolution") != resolution):
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")
    expected = _fingerprint(
        bound, collector, profile, candidate, resolution, failure_kind,
    )
    if params.get("source_broken_fingerprint") != expected:
        raise ValueError("DISCOVERY_AUTHORIZATION_CHANGED")


def _requires_source_broken_authority(connection, operation, params):
    """Decide from durable state as well as params, which can lose markers.

    Monitoring rediscovery carries its own authority. Any other
    KNOWN_SOURCE_BROKEN operation is unmarked only when it is still the exact
    explicit request its content-derived id was computed from.
    """
    if any(key in params for key in _MARKER_KEYS):
        return True
    operation_id = operation.get("id")
    if connection.execute(select(m.audit.c.id).where(
            m.audit.c.action == _QUEUED_ACTION,
            m.audit.c.payload["operation_id"].as_string() == operation_id,
    ).limit(1)).first() is not None:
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
    """Revalidate the broken-source binding and origin before any egress."""
    try:
        with (nullcontext(connection) if connection is not None
              else store.engine.connect()) as active:
            _validate_authorization(active, store, operation)
    except ValueError as failure:
        raise SourceBrokenAuthorizationError(str(failure)) from None
