"""Reviewed persisted ATS migration detection for issue #78 / MJ-REQ-077.

Detection remains review-gated. A supported provider board linked from a
verified employer career page can be validated and recorded as one durable
pending proposal. Explicit approval inserts the validated source/collector,
disables the previous source and its collector when no other active source
uses it, transfers an existing monitoring policy, and retains all previous
source/job history. Ambiguous or unsupported detections never create a
proposal or mutate the prior source.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
from services.company_discovery.sources import (
    _url,
    register_ats_tenant,
    upsert_company_job_source,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    source_adapter,
)


REVIEW_ACTION = "COMPANY_SOURCE_MIGRATION_REVIEW"
APPROVED_ACTION = "COMPANY_SOURCE_MIGRATION_APPROVED"
MIGRATION_KIND = "ATS_BOARD"
_SOURCE_FIELDS = (
    "company_id",
    "provider",
    "tenant",
    "endpoint",
    "career_url",
    "collection_strategy",
    "collector_source_id",
)
_MONITOR_POLICY_FIELDS = (
    "authorization",
    "domain_evidence",
    "poll_interval",
    "request_timeout",
    "rate_limit",
    "concurrency",
    "jitter_seconds",
    "request_not_before",
)


def _begin(connection):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _personal(connection):
    if connection.execute(
        select(m.workspace_identity.c.operation_mode).where(
            m.workspace_identity.c.id == "workspace"
        )
    ).scalar_one_or_none() != "PERSONAL":
        raise ValueError("ATS_MIGRATION_PERSONAL_WORKSPACE_REQUIRED")


def _snapshot(source):
    return {key: source[key] for key in _SOURCE_FIELDS}


def source_version(source):
    return hashlib.sha256(
        json.dumps(_snapshot(source), sort_keys=True).encode()
    ).hexdigest()


def proposal_digest(payload):
    return hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def classify_ats_migration_detection(detected, previous_source=None):
    """Classify an ATS detection result without mutating any persisted state.

    Only an unambiguous MATCH for a registered public collector can proceed to
    configuration validation. Ambiguous, unsupported and unchanged detections
    remain review-only or no-op.
    """
    status = getattr(detected, "status", None)
    provider = getattr(detected, "provider", None)
    if status == "AMBIGUOUS":
        return {"outcome": "AMBIGUOUS", "provider": None}
    if status != "MATCH" or not isinstance(provider, str) or not provider:
        return {"outcome": "NO_MATCH", "provider": provider if isinstance(provider, str) else None}
    contract = public_ats_provider_contract(provider)
    if contract is None:
        return {"outcome": "UNSUPPORTED_REVIEW_ONLY", "provider": provider}
    if previous_source is not None:
        if not isinstance(previous_source, Mapping):
            return {"outcome": "PREVIOUS_SOURCE_INVALID", "provider": provider}
        previous_provider = previous_source.get("provider")
        if (
            previous_provider is not None
            and public_ats_provider_contract(previous_provider) is None
        ):
            return {"outcome": "PREVIOUS_SOURCE_INVALID", "provider": provider}
        if previous_source.get("collection_strategy") != "API":
            return {"outcome": "PREVIOUS_SOURCE_INVALID", "provider": provider}
    return {"outcome": "VALIDATE_SUPPORTED", "provider": provider}


def validate_ats_migration_configuration(
    *, career_url, html, provider, previous_source, check=None
):
    """Validate a supported provider config and read one bounded synthetic board.

    Returns only canonical source facts and a tenant-qualified inventory digest;
    no raw provider jobs or credentials are persisted.
    """
    if not isinstance(previous_source, Mapping):
        raise ValueError("ATS_MIGRATION_SOURCE_INVALID")
    previous_provider = previous_source.get("provider")
    if (
        not isinstance(previous_provider, str)
        or public_ats_provider_contract(previous_provider) is None
        or previous_source.get("collection_strategy") != "API"
    ):
        raise ValueError("ATS_MIGRATION_SOURCE_UNSUPPORTED")
    contract = public_ats_provider_contract(provider)
    if contract is None:
        raise ValueError("ATS_MIGRATION_PROVIDER_UNSUPPORTED")
    try:
        normalized_career = _url(str(career_url), "CAREER_URL")
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_CAREER_URL_INVALID") from None
    if normalized_career != previous_source.get("career_url"):
        raise ValueError("ATS_MIGRATION_CAREER_URL_CHANGED")
    try:
        tenants = contract.tenant_candidates(normalized_career, str(html or ""))
    except ValueError:
        raise ValueError("ATS_MIGRATION_TENANT_AMBIGUOUS") from None
    if len(tenants) != 1:
        raise ValueError("ATS_MIGRATION_TENANT_AMBIGUOUS")
    tenant = tenants[0]
    try:
        endpoint = contract.build_endpoint(tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY)
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_CONFIGURATION_INVALID") from None
    from services.ats_detection.detector import detect_ats

    try:
        detection = detect_ats(normalized_career, str(html or ""))
    except (ValueError, RecursionError):
        raise ValueError("ATS_MIGRATION_VALIDATION_FAILED") from None
    if detection.status == "AMBIGUOUS":
        raise ValueError("ATS_MIGRATION_AMBIGUOUS")
    if detection.status != "MATCH" or detection.provider != provider:
        raise ValueError("ATS_MIGRATION_DETECTION_MISMATCH")
    if (
        previous_provider == provider
        and previous_source.get("tenant") == tenant
        and previous_source.get("endpoint") == endpoint
    ):
        raise ValueError("ATS_MIGRATION_TARGET_UNCHANGED")
    policy = {
        "provider": provider,
        "tenant": tenant,
        "request_timeout": 10,
        "rate_limit": 30 if provider == "yubhub" else 60,
        "concurrency": 1,
    }
    adapter = source_adapter(policy, check=check)
    try:
        batch = adapter.search()
        items = tuple(batch.items)
        if batch.complete_inventory is not True:
            raise ValueError("ATS_MIGRATION_VALIDATION_FAILED")
        source_company = batch.source_company
        if source_company is not None:
            parts = tuple(getattr(source_company, "identity_parts", ()))
            if parts and parts != (provider, tenant):
                raise ValueError("ATS_MIGRATION_VALIDATION_FAILED")
        requisitions = sorted(
            str(adapter.normalize(item.raw).get("requisition") or "")
            for item in items
        )
        if any(not value for value in requisitions):
            raise ValueError("ATS_MIGRATION_VALIDATION_FAILED")
    except ValueError as failure:
        if str(failure) == "ATS_MIGRATION_VALIDATION_FAILED":
            raise
        raise ValueError("ATS_MIGRATION_VALIDATION_FAILED") from None
    except (SourceError, httpx.HTTPError, TypeError):
        raise ValueError("ATS_MIGRATION_VALIDATION_FAILED") from None
    digest = hashlib.sha256(
        json.dumps(
            {
                "provider": provider,
                "tenant": tenant,
                "endpoint": endpoint,
                "requisitions": requisitions,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "provider": provider,
        "tenant": tenant,
        "endpoint": endpoint,
        "careers_url": normalized_career,
        "collection_strategy": "API",
        "jobs_enumerated": len(items),
        "complete_inventory": True,
        "inventory_sha256": digest,
        "validation_evidence": [
            "ATS_BOARD_INVENTORY_VALIDATED",
            "REGISTERED_PROVIDER_CONTRACT",
        ],
    }


def _validate_validation(validation):
    if not isinstance(validation, Mapping):
        raise ValueError("ATS_MIGRATION_VALIDATION_INVALID")
    provider = validation.get("provider")
    tenant = validation.get("tenant")
    endpoint = validation.get("endpoint")
    careers_url = validation.get("careers_url")
    digest = validation.get("inventory_sha256")
    count = validation.get("jobs_enumerated")
    if (
        not isinstance(provider, str)
        or public_ats_provider_contract(provider) is None
        or validation.get("collection_strategy") != "API"
        or validation.get("complete_inventory") is not True
        or not isinstance(tenant, str)
        or not tenant
        or not isinstance(endpoint, str)
        or not endpoint
        or not isinstance(careers_url, str)
        or not careers_url
        or type(count) is not int
        or count < 0
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest.casefold())
    ):
        raise ValueError("ATS_MIGRATION_VALIDATION_INVALID")
    contract = public_ats_provider_contract(provider)
    try:
        canonical_endpoint = contract.build_endpoint(
            tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY
        )
        normalized_career = _url(careers_url, "CAREER_URL")
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_VALIDATION_INVALID") from None
    if canonical_endpoint != endpoint or normalized_career != careers_url:
        raise ValueError("ATS_MIGRATION_VALIDATION_INVALID")
    return {
        "provider": provider,
        "tenant": tenant,
        "endpoint": endpoint,
        "careers_url": careers_url,
        "collection_strategy": "API",
        "jobs_enumerated": count,
        "complete_inventory": True,
        "inventory_sha256": digest,
        "validation_evidence": list(validation.get("validation_evidence") or []),
    }


def _operation_source_binding(operation, previous_source, *, monitoring_revision):
    params = operation.get("params")
    if not isinstance(params, dict):
        raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
    if (
        operation.get("kind") != "COMPANY_DISCOVER"
        or operation.get("entity_id") != previous_source["company_id"]
    ):
        raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
    if params.get("monitoring_source_id") == previous_source["id"]:
        if params.get("monitoring_revision") != monitoring_revision:
            raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        return params
    if params.get("source_broken_id") == previous_source["id"]:
        if monitoring_revision is not None:
            raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        collector_id = params.get("source_broken_collector_id")
        if collector_id is not None and collector_id != previous_source[
            "collector_source_id"
        ]:
            raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        return params
    raise ValueError("ATS_MIGRATION_OPERATION_INVALID")


def _verified_domain(connection, company_id, career_url):
    host = urlsplit(str(career_url)).hostname
    if not host:
        raise ValueError("ATS_MIGRATION_DOMAIN_UNVERIFIED")
    row = connection.execute(
        select(m.company_domains.c.id).where(
            m.company_domains.c.company_id == company_id,
            m.company_domains.c.domain == host,
            m.company_domains.c.verified.is_(True),
        ).limit(1)
    ).first()
    return row is not None


def record_ats_migration_review(
    store,
    *,
    previous_source_id,
    validation,
    operation_id,
    operation_attempt=None,
    monitoring_revision=None,
    detected_evidence=(),
):
    """Persist one pending review proposal without mutating the prior source."""
    if not isinstance(store, Store):
        raise ValueError("ATS_MIGRATION_STORE_REQUIRED")
    normalized = _validate_validation(validation)
    if (
        not isinstance(previous_source_id, str)
        or not previous_source_id
        or not isinstance(operation_id, str)
        or not operation_id
    ):
        raise ValueError("ATS_MIGRATION_REVIEW_ARGUMENT_INVALID")
    if operation_attempt is not None and (
        type(operation_attempt) is not int or operation_attempt < 1
    ):
        raise ValueError("ATS_MIGRATION_REVIEW_ARGUMENT_INVALID")
    if monitoring_revision is not None and (
        type(monitoring_revision) is not int or monitoring_revision < 1
    ):
        raise ValueError("ATS_MIGRATION_REVIEW_ARGUMENT_INVALID")
    detected_evidence = list(detected_evidence) if detected_evidence else []
    if any(not isinstance(item, str) for item in detected_evidence):
        raise ValueError("ATS_MIGRATION_REVIEW_ARGUMENT_INVALID")
    with store.engine.begin() as connection:
        _begin(connection)
        _personal(connection)
        previous = dict(
            connection.execute(
                select(m.company_sources)
                .where(m.company_sources.c.id == previous_source_id)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
            or {}
        )
        if not previous:
            raise ValueError("COMPANY_SOURCE_NOT_FOUND")
        if previous["enabled"] is not True:
            raise ValueError("ATS_MIGRATION_SOURCE_DISABLED")
        if (
            previous["collection_strategy"] != "API"
            or public_ats_provider_contract(previous["provider"]) is None
        ):
            raise ValueError("ATS_MIGRATION_SOURCE_UNSUPPORTED")
        if not _verified_domain(connection, previous["company_id"], previous["career_url"]):
            raise ValueError("ATS_MIGRATION_DOMAIN_UNVERIFIED")
        if normalized["careers_url"] != previous["career_url"]:
            raise ValueError("ATS_MIGRATION_CAREER_URL_CHANGED")
        if (
            normalized["provider"] == previous["provider"]
            and normalized["tenant"] == previous["tenant"]
            and normalized["endpoint"] == previous["endpoint"]
        ):
            raise ValueError("ATS_MIGRATION_TARGET_UNCHANGED")
        operation = connection.execute(
            select(m.operations)
            .where(m.operations.c.id == operation_id)
            .with_for_update()
        ).mappings().one_or_none()
        if (
            operation is None
            or operation["state"] != "RUNNING"
            or operation["cancel_requested"]
            or operation["attempt_count"] < 1
        ):
            raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        operation = dict(operation)
        if operation_attempt is None:
            operation_attempt = operation["attempt_count"]
        elif operation["attempt_count"] != operation_attempt:
            raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        if (
            monitoring_revision is None
            and isinstance(operation["params"], dict)
            and operation["params"].get("monitoring_source_id") == previous["id"]
        ):
            monitoring_revision = operation["params"].get("monitoring_revision")
            if type(monitoring_revision) is not int or monitoring_revision < 1:
                raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        params = _operation_source_binding(
            operation,
            previous,
            monitoring_revision=monitoring_revision,
        )
        if params.get("monitoring_source_id") == previous["id"]:
            monitor = connection.execute(
                select(m.company_source_monitoring)
                .where(
                    m.company_source_monitoring.c.source_id == previous["id"]
                )
                .with_for_update()
            ).mappings().one_or_none()
            if (
                monitor is None
                or monitor["enabled"] is not True
                or monitor["revision"] != monitoring_revision
                or monitor["rediscovery_operation_id"] != operation_id
                or monitor["source_snapshot"] != _snapshot(previous)
            ):
                raise ValueError("ATS_MIGRATION_OPERATION_INVALID")
        pending = []
        for row in connection.execute(
            select(m.audit)
            .where(
                m.audit.c.entity_id == previous["id"],
                m.audit.c.action == REVIEW_ACTION,
            )
            .order_by(m.audit.c.timestamp, m.audit.c.id)
        ).mappings():
            payload = row["payload"] if isinstance(row["payload"], dict) else {}
            if (
                payload.get("migration_kind") == MIGRATION_KIND
                and payload.get("proposal_state") == "PENDING"
            ):
                pending.append((row, payload))
        proposal_id = identity(
            "ats-migration-review-v1",
            previous["id"],
            normalized["provider"],
            normalized["tenant"],
            normalized["endpoint"],
            source_version(previous),
            operation_id,
            operation_attempt,
        )
        existing = connection.execute(
            select(m.audit).where(
                m.audit.c.id == proposal_id,
                m.audit.c.action == REVIEW_ACTION,
            )
        ).mappings().one_or_none()
        payload = {
            "proposal_version": 1,
            "proposal_state": "PENDING",
            "consent_ready": True,
            "migration_kind": MIGRATION_KIND,
            "company_source_id": previous["id"],
            "previous_company_id": previous["company_id"],
            "previous_provider": previous["provider"],
            "previous_tenant": previous["tenant"],
            "previous_endpoint": previous["endpoint"],
            "previous_collection_strategy": previous["collection_strategy"],
            "previous_career_url": previous["career_url"],
            "proposed_company_id": previous["company_id"],
            "provider": normalized["provider"],
            "tenant": normalized["tenant"],
            "endpoint": normalized["endpoint"],
            "careers_url": normalized["careers_url"],
            "proposed_collection_strategy": "API",
            "source_version": source_version(previous),
            "monitoring_operation_id": operation_id,
            "monitoring_operation_attempt": operation_attempt,
            "monitoring_revision": monitoring_revision,
            "verified_company_id": previous["company_id"],
            "verified_tenant": normalized["tenant"],
            "verified_origin": (
                urlsplit(normalized["careers_url"]).scheme
                + "://"
                + str(urlsplit(normalized["careers_url"]).netloc)
            ),
            "verified_domain_match": True,
            "identity_authorization": "VERIFIED_DOMAIN_MATCH",
            "resolution_evidence": ["VERIFIED_DOMAIN_MATCH"],
            "detected_evidence": detected_evidence,
            "validated_board": {
                "provider": normalized["provider"],
                "tenant": normalized["tenant"],
                "endpoint": normalized["endpoint"],
                "careers_url": normalized["careers_url"],
                "collection_strategy": "API",
                "jobs_enumerated": normalized["jobs_enumerated"],
                "complete_inventory": True,
                "inventory_sha256": normalized["inventory_sha256"],
                "validation_evidence": normalized["validation_evidence"],
            },
        }
        if existing is not None:
            existing_payload = (
                dict(existing["payload"])
                if isinstance(existing["payload"], dict)
                else None
            )
            if (
                existing_payload is None
                or proposal_digest(existing_payload) != proposal_digest(payload)
            ):
                raise ValueError("ATS_MIGRATION_REVIEW_CONFLICT")
            return {
                "proposal_id": proposal_id,
                "proposal_digest": proposal_digest(existing_payload),
                "payload": existing_payload,
                "replay": True,
            }
        blocking_review_conflict = False
        for row, pending_payload in pending:
            same_target = (
                pending_payload.get("provider") == payload["provider"]
                and pending_payload.get("tenant") == payload["tenant"]
                and pending_payload.get("endpoint") == payload["endpoint"]
                and pending_payload.get("source_version") == payload["source_version"]
            )
            if not same_target:
                blocking_review_conflict = True
                continue
            same_operation = (
                pending_payload.get("monitoring_operation_id") == operation_id
                and pending_payload.get("monitoring_revision") == monitoring_revision
            )
            if not same_operation:
                blocking_review_conflict = True
                continue
            pending_attempt = pending_payload.get("monitoring_operation_attempt")
            if pending_attempt == operation_attempt:
                return {
                    "proposal_id": row["id"],
                    "proposal_digest": proposal_digest(pending_payload),
                    "payload": pending_payload,
                    "replay": True,
                }
            if (
                type(pending_attempt) is int
                and pending_attempt < operation_attempt
            ):
                # The worker crashed or lost its lease after recording review
                # for an earlier attempt. Keep the old audit immutable but let
                # the current retry attempt record a fresh reviewable proposal.
                continue
            blocking_review_conflict = True
        if blocking_review_conflict:
            raise ValueError("ATS_MIGRATION_REVIEW_CONFLICT")
        connection.execute(
            m.audit.insert().values(
                id=proposal_id,
                entity_id=previous["id"],
                action=REVIEW_ACTION,
                payload=payload,
                timestamp=now(),
            )
        )
        return {
            "proposal_id": proposal_id,
            "proposal_digest": proposal_digest(payload),
            "payload": payload,
            "replay": False,
        }


def evaluate_preserved_ats_enrollment(
    store,
    *,
    previous_source_id,
    provider,
    tenant,
    endpoint,
    career_url,
    html,
    operation_id=None,
    check=None,
    detected_evidence=(),
):
    """Decide the projected preserved-source enrollment hook outcome.

    ``SAME_TARGET`` is the only outcome that permits ordinary enrollment to
    continue, and only when provider, tenant, endpoint and career URL exactly
    match the existing source. A changed identity requires an operation
    identity and successful bounded validation; either refusal raises before
    any ordinary enrollment mutation, while success records one durable
    pending review and returns ``REVIEW_REQUIRED`` so the caller cannot treat
    it as ordinary enrollment.
    """
    if not isinstance(store, Store):
        raise ValueError("ATS_MIGRATION_STORE_REQUIRED")
    if not isinstance(previous_source_id, str) or not previous_source_id:
        raise ValueError("ATS_MIGRATION_SOURCE_INVALID")
    if not all(
        isinstance(value, str) and value
        for value in (provider, tenant, endpoint, career_url)
    ):
        raise ValueError("ATS_MIGRATION_TARGET_INVALID")
    try:
        normalized_career = _url(career_url, "CAREER_URL")
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_CAREER_URL_INVALID") from None
    with store.engine.connect() as connection:
        previous_row = connection.execute(
            select(m.company_sources).where(
                m.company_sources.c.id == previous_source_id
            )
        ).mappings().one_or_none()
    if previous_row is None:
        raise ValueError("COMPANY_SOURCE_NOT_FOUND")
    previous = dict(previous_row)
    if (
        previous["collection_strategy"] != "API"
        or public_ats_provider_contract(previous["provider"]) is None
    ):
        raise ValueError("ATS_MIGRATION_SOURCE_UNSUPPORTED")
    if (
        previous["provider"] == provider
        and previous["tenant"] == tenant
        and previous["endpoint"] == endpoint
        and previous["career_url"] == normalized_career
        and previous["collection_strategy"] == "API"
    ):
        return {
            "outcome": "SAME_TARGET",
            "previous_source_id": previous["id"],
            "provider": provider,
            "tenant": tenant,
            "endpoint": endpoint,
            "career_url": normalized_career,
            "proposal_id": None,
        }
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("ATS_MIGRATION_OPERATION_REQUIRED")
    validation = validate_ats_migration_configuration(
        career_url=normalized_career,
        html=html,
        provider=provider,
        previous_source=previous,
        check=check,
    )
    if validation["tenant"] != tenant or validation["endpoint"] != endpoint:
        raise ValueError("ATS_MIGRATION_CONFIGURATION_INVALID")
    recorded = record_ats_migration_review(
        store,
        previous_source_id=previous["id"],
        validation=validation,
        operation_id=operation_id,
        detected_evidence=detected_evidence,
    )
    return {
        "outcome": "REVIEW_REQUIRED",
        "previous_source_id": previous["id"],
        "proposal_id": recorded["proposal_id"],
        "proposal_digest": recorded["proposal_digest"],
        "source_version": recorded["payload"]["source_version"],
        "replay": recorded["replay"],
        "provider": validation["provider"],
        "tenant": validation["tenant"],
        "endpoint": validation["endpoint"],
        "career_url": validation["careers_url"],
        "validation": validation,
    }


def propose_ats_migration_from_detection(
    store,
    *,
    previous_source_id,
    detected,
    career_url,
    html,
    operation_id=None,
    check=None,
    detected_evidence=(),
):
    """Owner-scoped normal caller boundary from a detection result to review.

    Ambiguous, unsupported, missing or invalid detections raise before any
    source mutation. A supported unambiguous provider routes to the preserved
    enrollment evaluator, which records durable review for a changed identity
    or returns SAME_TARGET for ordinary enrollment.
    """
    if not isinstance(store, Store):
        raise ValueError("ATS_MIGRATION_STORE_REQUIRED")
    if not isinstance(previous_source_id, str) or not previous_source_id:
        raise ValueError("ATS_MIGRATION_SOURCE_INVALID")
    with store.engine.connect() as connection:
        previous_row = connection.execute(
            select(m.company_sources).where(
                m.company_sources.c.id == previous_source_id
            )
        ).mappings().one_or_none()
    if previous_row is None:
        raise ValueError("COMPANY_SOURCE_NOT_FOUND")
    previous = dict(previous_row)
    classification = classify_ats_migration_detection(detected, previous)
    outcome = classification["outcome"]
    if outcome == "AMBIGUOUS":
        raise ValueError("ATS_MIGRATION_AMBIGUOUS")
    if outcome == "UNSUPPORTED_REVIEW_ONLY":
        raise ValueError("ATS_MIGRATION_PROVIDER_UNSUPPORTED")
    if outcome == "NO_MATCH":
        raise ValueError("ATS_MIGRATION_NO_MATCH")
    if outcome == "PREVIOUS_SOURCE_INVALID":
        raise ValueError("ATS_MIGRATION_SOURCE_UNSUPPORTED")
    provider = classification["provider"]
    contract = public_ats_provider_contract(provider)
    if contract is None:
        raise ValueError("ATS_MIGRATION_PROVIDER_UNSUPPORTED")
    try:
        normalized_career = _url(str(career_url), "CAREER_URL")
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_CAREER_URL_INVALID") from None
    try:
        tenants = contract.tenant_candidates(normalized_career, str(html or ""))
    except ValueError:
        raise ValueError("ATS_MIGRATION_TENANT_AMBIGUOUS") from None
    if len(tenants) != 1:
        raise ValueError("ATS_MIGRATION_TENANT_AMBIGUOUS")
    tenant = tenants[0]
    try:
        endpoint = contract.build_endpoint(tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY)
    except (TypeError, ValueError):
        raise ValueError("ATS_MIGRATION_CONFIGURATION_INVALID") from None
    return evaluate_preserved_ats_enrollment(
        store,
        previous_source_id=previous_source_id,
        provider=provider,
        tenant=tenant,
        endpoint=endpoint,
        career_url=career_url,
        html=html,
        operation_id=operation_id,
        check=check,
        detected_evidence=detected_evidence,
    )


def approve_ats_migration(
    store,
    proposal_id,
    digest,
    *,
    expected_source_id,
    expected_source_version,
    operation_id,
    operation_attempt,
    approved,
    monitoring_revision=None,
    profile_id=None,
    profile_version=None,
):
    """Apply one explicitly approved ATS migration, idempotently across restarts."""
    if approved is not True:
        raise ValueError("ATS_MIGRATION_APPROVAL_REQUIRED")
    if (
        not isinstance(store, Store)
        or not isinstance(proposal_id, str)
        or not isinstance(digest, str)
        or not isinstance(expected_source_id, str)
        or not isinstance(expected_source_version, str)
        or not isinstance(operation_id, str)
        or type(operation_attempt) is not int
        or operation_attempt < 1
    ):
        raise ValueError("ATS_MIGRATION_APPROVAL_ARGUMENT_INVALID")
    if monitoring_revision is not None and (
        type(monitoring_revision) is not int or monitoring_revision < 1
    ):
        raise ValueError("ATS_MIGRATION_APPROVAL_ARGUMENT_INVALID")
    with store.engine.begin() as connection:
        _begin(connection)
        _personal(connection)
        receipt = connection.execute(
            select(m.audit)
            .where(
                m.audit.c.id == proposal_id,
                m.audit.c.action == REVIEW_ACTION,
            )
            .with_for_update()
        ).mappings().one_or_none()
        if (
            receipt is None
            or receipt["entity_id"] != expected_source_id
            or not isinstance(receipt["payload"], dict)
            or proposal_digest(receipt["payload"]) != digest
        ):
            raise ValueError("ATS_MIGRATION_RECEIPT_INVALID")
        payload = dict(receipt["payload"])
        if (
            payload.get("migration_kind") != MIGRATION_KIND
            or payload.get("proposal_version") != 1
            or payload.get("proposal_state") != "PENDING"
            or payload.get("consent_ready") is not True
            or payload.get("company_source_id") != expected_source_id
            or payload.get("monitoring_operation_id") != operation_id
            or payload.get("monitoring_operation_attempt") != operation_attempt
        ):
            raise ValueError("ATS_MIGRATION_PROPOSAL_STALE")
        if payload.get("monitoring_revision") != monitoring_revision:
            raise ValueError("ATS_MIGRATION_PROPOSAL_STALE")
        try:
            normalized = _validate_validation(payload.get("validated_board"))
        except ValueError:
            raise ValueError("ATS_MIGRATION_RECEIPT_INVALID") from None
        previous_company_id = payload.get("proposed_company_id")
        provider = normalized["provider"]
        tenant = normalized["tenant"]
        endpoint = normalized["endpoint"]
        careers_url = normalized["careers_url"]
        if (
            payload.get("provider") != provider
            or payload.get("tenant") != tenant
            or payload.get("endpoint") != endpoint
            or payload.get("careers_url") != careers_url
            or payload.get("proposed_collection_strategy") != "API"
            or payload.get("verified_company_id") != previous_company_id
            or payload.get("verified_tenant") != tenant
            or payload.get("verified_domain_match") is not True
            or payload.get("identity_authorization") != "VERIFIED_DOMAIN_MATCH"
            or payload.get("resolution_evidence") != ["VERIFIED_DOMAIN_MATCH"]
        ):
            raise ValueError("ATS_MIGRATION_RECEIPT_INVALID")
        already = connection.execute(
            select(m.audit)
            .where(
                m.audit.c.entity_id == expected_source_id,
                m.audit.c.action == APPROVED_ACTION,
                m.audit.c.payload["proposal_id"].as_string() == proposal_id,
            )
            .order_by(m.audit.c.timestamp, m.audit.c.id)
            .limit(1)
        ).mappings().one_or_none()
        if already is not None:
            approved_payload = already["payload"] if isinstance(already["payload"], dict) else {}
            if approved_payload.get("proposal_digest") != digest:
                raise ValueError("ATS_MIGRATION_ALREADY_APPLIED")
            return {
                "company_source_id": expected_source_id,
                "replacement_source_id": approved_payload.get("replacement_source_id"),
                "monitoring_revision": approved_payload.get("monitoring_revision"),
                "approved": True,
            }
        old_host = urlsplit(str(careers_url)).hostname
        if not old_host:
            raise ValueError("ATS_MIGRATION_RECEIPT_INVALID")
        from services.company_discovery.domains import lock_domain_evidence

        lock_domain_evidence(connection, old_host)
        replacement_id = identity(
            previous_company_id, provider, tenant, careers_url
        )
        locked_sources = {
            row["id"]: dict(row)
            for row in connection.execute(
                select(m.company_sources)
                .where(
                    (m.company_sources.c.id.in_(sorted({expected_source_id, replacement_id})))
                    | (
                        (m.company_sources.c.company_id == previous_company_id)
                        & (m.company_sources.c.provider == provider)
                        & (m.company_sources.c.tenant == tenant)
                        & (m.company_sources.c.career_url == careers_url)
                    )
                )
                .order_by(m.company_sources.c.id)
                .with_for_update()
            ).mappings()
        }
        old = locked_sources.get(expected_source_id)
        if old is None:
            raise ValueError("COMPANY_SOURCE_NOT_FOUND")
        if (
            source_version(old) != expected_source_version
            or payload.get("source_version") != expected_source_version
            or payload.get("previous_company_id") != old["company_id"]
            or payload.get("previous_provider") != old["provider"]
            or payload.get("previous_tenant") != old["tenant"]
            or payload.get("previous_endpoint") != old["endpoint"]
            or payload.get("previous_collection_strategy")
            != old["collection_strategy"]
            or payload.get("previous_career_url") != old["career_url"]
            or payload.get("proposed_company_id") != old["company_id"]
            or old["collection_strategy"] != "API"
            or public_ats_provider_contract(old["provider"]) is None
            or old["enabled"] is not True
        ):
            raise ValueError("ATS_MIGRATION_SOURCE_STALE")
        if not _verified_domain(connection, old["company_id"], old["career_url"]):
            raise ValueError("ATS_MIGRATION_DOMAIN_UNVERIFIED")
        replacement_conflict = any(
            source_id != expected_source_id for source_id in locked_sources
        )
        if replacement_conflict:
            raise ValueError("ATS_MIGRATION_SOURCE_CONFLICT")
        monitor_rows = {
            row["source_id"]: dict(row)
            for row in connection.execute(
                select(m.company_source_monitoring)
                .where(
                    m.company_source_monitoring.c.source_id.in_(
                        sorted({expected_source_id, replacement_id})
                    )
                )
                .order_by(m.company_source_monitoring.c.source_id)
                .with_for_update()
            ).mappings()
        }
        old_monitor = monitor_rows.get(expected_source_id)
        if monitoring_revision is not None:
            if (
                old_monitor is None
                or old_monitor["enabled"] is not True
                or old_monitor["revision"] != monitoring_revision
                or old_monitor["rediscovery_operation_id"] != operation_id
                or old_monitor["source_snapshot"] != _snapshot(old)
            ):
                raise ValueError("ATS_MIGRATION_SOURCE_STALE")
        elif old_monitor is not None and old_monitor["rediscovery_operation_id"] == operation_id:
            raise ValueError("ATS_MIGRATION_PROPOSAL_STALE")
        operation = connection.execute(
            select(m.operations)
            .where(m.operations.c.id == operation_id)
            .with_for_update()
        ).mappings().one_or_none()
        if (
            operation is None
            or operation["state"] != "BLOCKED"
            or operation["cancel_requested"]
            or operation["error"] != "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED"
            or operation["attempt_count"] != operation_attempt
        ):
            raise ValueError("ATS_MIGRATION_OPERATION_STALE")
        operation = dict(operation)
        _operation_source_binding(
            operation,
            old,
            monitoring_revision=monitoring_revision,
        )
        if profile_id is not None:
            profile = connection.execute(
                select(m.profiles)
                .where(m.profiles.c.id == profile_id)
                .with_for_update()
            ).mappings().one_or_none()
            if profile is None or profile["version"] != profile_version:
                raise ValueError("ATS_MIGRATION_PROFILE_STALE")
        stamp = now()
        from services.discovery.sources.collect import configure_source

        collector_id = configure_source(
            store,
            tenant,
            provider=provider,
            connection=connection,
            preserve_existing=True,
        )
        collector = connection.execute(
            select(m.job_sources)
            .where(m.job_sources.c.id == collector_id)
            .with_for_update()
        ).mappings().one_or_none()
        if collector is None or collector["enabled"] is not True:
            raise ValueError("ATS_MIGRATION_COLLECTOR_UNAVAILABLE")
        tenant_kwargs = {}
        if provider == "lever" and ":" in tenant:
            organization, board = tenant.split(":", 1)
            tenant_kwargs = {
                "organization_identifier": organization,
                "board_identifier": board,
            }
        tenant_record = register_ats_tenant(
            connection,
            previous_company_id,
            provider=provider,
            tenant_identifier=tenant,
            confidence=0.99,
            evidence=[
                "Reviewed ATS migration from " + old["provider"],
                "Validated public " + provider + " board: " + tenant,
            ],
            **tenant_kwargs,
        )
        replacement = upsert_company_job_source(
            connection,
            company_id=previous_company_id,
            provider=provider,
            tenant_identifier=tenant,
            career_url=careers_url,
            public_api_url=endpoint,
            collection_strategy="API",
            confidence=0.99,
            enabled=True,
            priority=old["priority"],
            discovered_automatically=old["discovered_automatically"],
            ats_tenant_id=tenant_record["id"],
            last_validation=stamp,
        )
        connection.execute(
            update(m.company_sources)
            .where(m.company_sources.c.id == replacement["id"])
            .values(collector_source_id=collector_id, origin=old["origin"])
        )
        replacement = dict(
            connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.id == replacement["id"]
                )
            ).mappings().one()
        )
        connection.execute(
            update(m.company_sources)
            .where(m.company_sources.c.id == expected_source_id)
            .values(enabled=False)
        )
        old_collector_id = old.get("collector_source_id")
        if isinstance(old_collector_id, str) and old_collector_id:
            other_bound = connection.execute(
                select(m.company_sources.c.id)
                .where(
                    m.company_sources.c.collector_source_id == old_collector_id,
                    m.company_sources.c.id != expected_source_id,
                    m.company_sources.c.enabled.is_(True),
                )
                .limit(1)
            ).first()
            if other_bound is None:
                connection.execute(
                    update(m.job_sources)
                    .where(m.job_sources.c.id == old_collector_id)
                    .values(enabled=False)
                )
        replacement_monitoring_revision = None
        if old_monitor is not None:
            policy = {
                key: old_monitor[key] for key in _MONITOR_POLICY_FIELDS
            }
            replacement_monitor = dict(
                id=replacement["id"],
                source_id=replacement["id"],
                source_snapshot=_snapshot(replacement),
                authorization=policy["authorization"],
                domain_evidence=policy["domain_evidence"],
                revision=1,
                enabled=True,
                poll_interval=policy["poll_interval"],
                request_timeout=policy["request_timeout"],
                rate_limit=policy["rate_limit"],
                concurrency=policy["concurrency"],
                jitter_seconds=policy["jitter_seconds"],
                request_not_before=policy["request_not_before"],
                status="IDLE",
                last_attempt=None,
                next_due=now(),
                last_error=None,
                failure_count=0,
                operation_id=None,
                rediscovery_operation_id=None,
                completed_operation_id=None,
                created_at=stamp,
                updated_at=stamp,
            )
            upsert(connection, m.company_source_monitoring, replacement_monitor)
            replacement_monitoring_revision = 1
            connection.execute(
                update(m.company_source_monitoring)
                .where(m.company_source_monitoring.c.id == old_monitor["id"])
                .values(
                    enabled=False,
                    revision=old_monitor["revision"] + 1,
                    status="BLOCKED",
                    last_error="MONITOR_SOURCE_REPLACED",
                    updated_at=stamp,
                )
            )
        result = {
            "company_source_id": expected_source_id,
            "replacement_source_id": replacement["id"],
            "monitoring_revision": replacement_monitoring_revision,
            "approved": True,
        }
        store._audit(
            connection,
            expected_source_id,
            APPROVED_ACTION,
            {
                "proposal_id": proposal_id,
                "proposal_digest": digest,
                "company_source_id": expected_source_id,
                "replacement_source_id": replacement["id"],
                "operation_id": operation_id,
                "operation_attempt": operation_attempt,
                "monitoring_revision": replacement_monitoring_revision,
                "profile_id": profile_id,
                "profile_version": profile_version,
                "provider": provider,
                "tenant": tenant,
                "endpoint": endpoint,
                "careers_url": careers_url,
                "approved_at": stamp,
            },
        )
        return result


def read_ats_migration_proposal(store, proposal_id, expected_source_id):
    """Read one pending ATS migration receipt without fetching any URL."""
    if not isinstance(store, Store):
        raise ValueError("ATS_MIGRATION_STORE_REQUIRED")
    with store.engine.connect() as connection:
        _personal(connection)
        row = connection.execute(
            select(m.audit).where(
                m.audit.c.id == proposal_id,
                m.audit.c.entity_id == expected_source_id,
                m.audit.c.action == REVIEW_ACTION,
            )
        ).mappings().one_or_none()
        if row is None or not isinstance(row["payload"], dict):
            raise ValueError("ATS_MIGRATION_PROPOSAL_NOT_FOUND")
        payload = dict(row["payload"])
        if (
            payload.get("migration_kind") != MIGRATION_KIND
            or payload.get("proposal_state") != "PENDING"
            or payload.get("consent_ready") is not True
        ):
            raise ValueError("ATS_MIGRATION_PROPOSAL_NOT_APPROVABLE")
        source = connection.execute(
            select(m.company_sources).where(
                m.company_sources.c.id == expected_source_id
            )
        ).mappings().one_or_none()
        monitor = connection.execute(
            select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == expected_source_id
            )
        ).mappings().one_or_none()
    if source is None:
        raise ValueError("ATS_MIGRATION_SOURCE_STATE_MISSING")
    source = dict(source)
    if source_version(source) != payload.get("source_version"):
        raise ValueError("ATS_MIGRATION_SOURCE_STATE_STALE")
    return {
        "payload": payload,
        "proposal_digest": proposal_digest(payload),
        "source": source,
        "monitor": dict(monitor) if monitor is not None else None,
    }


def list_pending_ats_migration_proposals(store, limit=25):
    """List bounded current-only ATS migration proposals without fetching URLs."""
    if not isinstance(store, Store):
        raise ValueError("ATS_MIGRATION_STORE_REQUIRED")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("ATS_MIGRATION_LIST_LIMIT_INVALID")
    eligible = []
    with store.engine.connect() as connection:
        _personal(connection)
        receipts = list(
            connection.execute(
                select(m.audit)
                .where(m.audit.c.action == REVIEW_ACTION)
                .order_by(m.audit.c.timestamp.desc(), m.audit.c.id)
                .limit(500)
            ).mappings()
        )
        for receipt in receipts:
            payload = receipt["payload"]
            if (
                not isinstance(payload, dict)
                or payload.get("migration_kind") != MIGRATION_KIND
                or payload.get("proposal_version") != 1
                or payload.get("proposal_state") != "PENDING"
                or payload.get("consent_ready") is not True
            ):
                continue
            source_id = payload.get("company_source_id")
            if not isinstance(source_id, str) or receipt["entity_id"] != source_id:
                continue
            source = connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.id == source_id
                )
            ).mappings().one_or_none()
            if source is None:
                continue
            source = dict(source)
            try:
                normalized = _validate_validation(payload.get("validated_board"))
            except ValueError:
                continue
            if (
                source_version(source) != payload.get("source_version")
                or not source["enabled"]
                or source["collection_strategy"] != "API"
                or public_ats_provider_contract(source["provider"]) is None
                or payload.get("previous_provider") != source["provider"]
                or payload.get("previous_tenant") != source["tenant"]
                or payload.get("previous_endpoint") != source["endpoint"]
                or payload.get("previous_company_id") != source["company_id"]
                or payload.get("previous_collection_strategy")
                != source["collection_strategy"]
                or payload.get("previous_career_url") != source["career_url"]
                or payload.get("proposed_company_id") != source["company_id"]
                or payload.get("provider") != normalized["provider"]
                or payload.get("tenant") != normalized["tenant"]
                or payload.get("endpoint") != normalized["endpoint"]
                or payload.get("careers_url") != normalized["careers_url"]
                or payload.get("proposed_collection_strategy") != "API"
                or payload.get("verified_domain_match") is not True
                or payload.get("identity_authorization") != "VERIFIED_DOMAIN_MATCH"
                or payload.get("resolution_evidence") != ["VERIFIED_DOMAIN_MATCH"]
            ):
                continue
            operation_id = payload.get("monitoring_operation_id")
            operation = connection.execute(
                select(m.operations).where(
                    m.operations.c.id == operation_id
                )
            ).mappings().one_or_none()
            if operation is None:
                continue
            operation = dict(operation)
            try:
                _operation_source_binding(
                    operation,
                    source,
                    monitoring_revision=payload.get("monitoring_revision"),
                )
            except ValueError:
                continue
            if (
                operation["state"] != "BLOCKED"
                or operation["cancel_requested"]
                or operation["error"]
                != "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED"
                or operation["attempt_count"]
                != payload.get("monitoring_operation_attempt")
            ):
                continue
            if payload.get("monitoring_revision") is not None:
                monitor = connection.execute(
                    select(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == source_id
                    )
                ).mappings().one_or_none()
                if (
                    monitor is None
                    or not monitor["enabled"]
                    or monitor["revision"] != payload.get("monitoring_revision")
                    or monitor["rediscovery_operation_id"] != operation_id
                    or monitor["source_snapshot"] != _snapshot(source)
                ):
                    continue
            already = connection.execute(
                select(m.audit.c.id).where(
                    m.audit.c.action == APPROVED_ACTION,
                    m.audit.c.payload["proposal_id"].as_string()
                    == receipt["id"],
                ).limit(1)
            ).first()
            if already is not None:
                continue
            replacement_id = identity(
                source["company_id"],
                normalized["provider"],
                normalized["tenant"],
                normalized["careers_url"],
            )
            conflict = connection.execute(
                select(m.company_sources.c.id)
                .where(
                    (m.company_sources.c.id == replacement_id)
                    | (
                        (m.company_sources.c.company_id == source["company_id"])
                        & (m.company_sources.c.provider == normalized["provider"])
                        & (m.company_sources.c.tenant == normalized["tenant"])
                        & (
                            m.company_sources.c.career_url
                            == normalized["careers_url"]
                        )
                    )
                )
                .limit(1)
            ).first()
            if conflict is not None:
                continue
            eligible.append(
                {
                    "result": "PENDING_REVIEW",
                    "migration_kind": MIGRATION_KIND,
                    "proposal_id": receipt["id"],
                    "proposal_sha256": proposal_digest(payload),
                    "source_id": source_id,
                    "source_version": payload["source_version"],
                    "monitoring_revision": payload.get("monitoring_revision"),
                    "operation_id": operation_id,
                    "operation_attempt": payload["monitoring_operation_attempt"],
                    "origin": payload.get("verified_origin"),
                    "previous_strategy": source["collection_strategy"],
                    "proposed_strategy": "API",
                    "previous_provider": source["provider"],
                    "proposed_provider": normalized["provider"],
                    "proposed_tenant": normalized["tenant"],
                    "proposed_endpoint": normalized["endpoint"],
                    "inventory_sha256": normalized["inventory_sha256"],
                }
            )
            if len(eligible) >= limit:
                break
    return eligible
