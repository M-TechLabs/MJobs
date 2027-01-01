"""Durable per-board policy and provider-independent persistence."""
from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
import hashlib
import json
import logging
from time import monotonic as _monotonic_clock
import unicodedata
import httpx
from urllib.parse import urlsplit

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.domain.operation_errors import source_collection_error_category
from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.agents.acceptance import (
    CollectionContract, CollectionValidation, validate_collection_output,
)
from services.agents.registry import AgentToolError
from services.ai.prompt_provenance import capture_parser
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.company_discovery.quality import posting_metrics, record_observation
from services.company_discovery.requests import record_discovery_requests
from services.dedupe.source_values import lock_candidate_job, record_candidate, resolve_job_values
from services.dedupe.ingestion_identity import canonical_ingestion_job, lock_company_ingestion
from services.discovery.pause import DiscoveryPaused
from services.discovery.source_timing import monotonic_elapsed_ms as _monotonic_elapsed_ms
from services.discovery.sources.contract import (
    CollectionStrategy, LocaleCapabilityState, QuarantinedSearchBatch,
    SourceCapabilities, SourceCapability, SourceLocaleCapabilities,
    SourceItem,
)
from services.discovery.sources.greenhouse import Greenhouse, SourceError, tenant_identifier
from services.discovery.sources.registry import source_adapter
from services.discovery.search_semantics import normalize_reported_timestamp, parse_timestamp

_LOGGER = logging.getLogger("mjobs.discovery.sources")


class SourceCollectionBoundaryError(RuntimeError):
    """A collection failure whose private or unstable details were withheld."""


class SourceCollectionContractError(SourceError):
    """A bounded collection result needs review before it can be imported."""

    def __init__(self, stop_reason, collection_result=None):
        super().__init__("REVIEW_REQUIRED")
        self.stop_reason = stop_reason
        self.collection_result = collection_result


def _close_source_adapter(adapter):
    try:
        close = getattr(adapter, "close", None) if adapter is not None else None
        if callable(close):
            close()
    except BaseException:
        # Cleanup must not replace a successful result, source failure, or
        # cancellation. Keep the diagnostic fixed and free of exception data.
        try:
            _LOGGER.warning("source_adapter_close_failed")
        except BaseException:
            pass


def _typed_import_authorization(import_guard, connection, source_id):
    if not (import_guard and getattr(import_guard, "typed_route_intent", False)):
        return None
    authority = import_guard(connection)
    receipt = authority.get("enrollment_receipt") if isinstance(authority, dict) else None
    if (not isinstance(receipt, dict)
            or receipt.get("collector_source_id") != source_id):
        raise SourceError("DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
    return authority


_SAFE_LEGACY_SOURCE_CODES = frozenset({
    "COMPANY_ATS_BINDING_REVIEW_REQUIRED",
    "COMPANY_ATS_JOB_TENANT_MISMATCH",
    "COMPANY_DOMAIN_REVIEW_REQUIRED",
    "COMPANY_SOURCE_DISABLED",
    "SOURCE_BACKOFF",
    "SOURCE_COOLDOWN",
    "SOURCE_DISABLED",
    "SOURCE_DUPLICATE_JOB_ID",
    "SOURCE_COMPANY_IDENTITY_CONFLICT",
    "SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED",
    "SOURCE_INVALID_CONTENT_TYPE",
    "SOURCE_INVALID_FORMAT",
    "SOURCE_INVALID_JOB",
    "SOURCE_INVALID_JOB_LOCATION",
    "SOURCE_INVALID_JSON",
    "SOURCE_JOB_ID_MISMATCH",
    "SOURCE_JOB_LIMIT",
    "SOURCE_JOB_NOT_FOUND",
    "SOURCE_JOIN_CONFLICT",
    "SOURCE_JOIN_MISMATCH",
    "SOURCE_JOIN_MISSING",
    "SOURCE_ALIAS_CONFLICT",
    "SOURCE_NO_VALID_JOBS",
    "SOURCE_PAYLOAD_INVALID",
    "SOURCE_PAYLOAD_LIMIT",
    "SOURCE_ROUTE_IDENTITY_CONFLICT",
    "SOURCE_UNAVAILABLE",
    "SOURCE_UNSUPPORTED",
})

_PUBLIC_TERMINAL_SOURCE_CATEGORIES = frozenset({
    "AUTH_REQUIRED",
    "SOURCE_BLOCKED",
    "SOURCE_CHANGED",
})


def _company_label(name):
    """Compare display labels without lossy slugging or punctuation removal."""
    return unicodedata.normalize("NFC", " ".join(name.split())).casefold()


_COMPANY_LABEL_ACTION = "AGGREGATOR_COMPANY_LABEL_BOUND"
_LEGACY_COMPANY_SNAPSHOT_LIMIT = 64
_GREENHOUSE_DETAIL_NAMESPACE = "_mjobs_verified_native_detail_v1"
_GREENHOUSE_DETAIL_LIMIT = 3


def _greenhouse_detail_candidates(normalized, profile, limit=_GREENHOUSE_DETAIL_LIMIT):
    """Choose a tiny deterministic set of metadata-only jobs matching stored roles."""
    preferences = profile.get("preferences") if isinstance(profile, dict) else None
    preferences = preferences if isinstance(preferences, dict) else {}
    desired = preferences.get("desired_roles")
    if not isinstance(desired, list):
        desired = preferences.get("desired_titles")
    if not isinstance(desired, list):
        return []
    from services.discovery.search_semantics import normalize_title

    role_titles = []
    for value in desired:
        if isinstance(value, str) and value.strip():
            role_titles.append((" ".join(value.split()).casefold(), normalize_title(value)))
    if not role_titles:
        return []
    selected = []
    for item, job in normalized:
        if job.get("attributes", {}).get("description_status") != "UNAVAILABLE":
            continue
        title = job.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        title_info = normalize_title(title)
        literal_title = " ".join(title.split()).casefold()
        exact = any(literal_title == role_title for role_title, _ in role_titles)
        family = (not exact and title_info.get("title_family") is not None
                  and any(title_info["title_family"] == role.get("title_family")
                          or (title_info["normalized_title"].casefold()
                              == role["normalized_title"].casefold())
                          for _, role in role_titles))
        if exact or family:
            raw_id = item.raw.get("id")
            if type(raw_id) is int and raw_id > 0:
                selected.append((0 if exact else 1, title_info["normalized_title"].casefold(), raw_id, item))
    selected.sort(key=lambda entry: entry[:3])
    return [entry[3] for entry in selected[:max(0, min(_GREENHOUSE_DETAIL_LIMIT, int(limit)))]]


def _verified_greenhouse_detail(original, detail, adapter, *, career_url=None):
    """Return a namespaced audit row and safe normalization input, or None."""
    if not isinstance(original, dict) or not isinstance(detail, dict):
        return None
    original_id = original.get("id")
    if (type(original_id) is not int or original_id <= 0
            or type(detail.get("id")) is not int or detail["id"] != original_id):
        return None
    if not isinstance(detail.get("title"), str) or detail["title"].strip() != str(original.get("title") or "").strip():
        return None
    original_url = adapter._application_url(original)
    try:
        detail_url = adapter._application_url(detail)
    except SourceError:
        return None
    if detail_url != original_url:
        return None
    if not original_url:
        # A verified board may publish an employer search URL instead of a
        # provider route. Use detail for matching only when both responses give
        # the same employer-owned URL with the exact native posting ID.
        fallback = original.get("absolute_url")
        if not isinstance(fallback, str) or detail.get("absolute_url") != fallback or not career_url:
            return None
        try:
            location = urlsplit(fallback)
            employer = urlsplit(career_url)
            exact_employer_job = (
                location.scheme == "https" and not location.username and not location.password
                and location.hostname == employer.hostname and location.port in (None, 443)
                and not location.fragment and location.query == f"gh_jid={original_id}"
            )
        except ValueError:
            return None
        if not exact_employer_job:
            return None
    merged = dict(original)
    for key in ("content", "pay_input_ranges", "first_published_at", "published_at", "updated_at"):
        if not merged.get(key) and detail.get(key):
            merged[key] = detail[key]
    persisted = dict(original)
    persisted[_GREENHOUSE_DETAIL_NAMESPACE] = {
        "version": 1,
        "provider": "greenhouse",
        "tenant": adapter.tenant,
        "native_job_id": original_id,
        "source_endpoint": adapter._request_url("/jobs/" + str(original_id)) + "?pay_transparency=true",
        "fetched_at": now(),
        "original_title": original["title"],
        "original_application_url": original_url,
        "detail": detail,
    }
    return persisted, merged


def _legacy_company_label(provider, raw):
    # Recover the full adapter label, never the 200-character display attribute.
    from services.discovery.sources import arbeitnow, remoteok, remotive, usajobs, wwr, yubhub
    if type(raw) is not dict:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    adapter = {"wwr": wwr, "remoteok": remoteok, "remotive": remotive}.get(provider)
    if provider == "wwr" and type(raw.get("title")) is str:
        label = wwr._extract_company_title(raw["title"])[0]
    elif provider == "remoteok":
        label = remoteok.plain_text(raw.get("company") or "Unknown Company")
    elif provider == "remotive":
        label = remotive.plain_text(raw.get("company_name") or "Unknown Company")
    elif provider in {"arbeitnow", "usajobs", "yubhub"}:
        module = {"arbeitnow": arbeitnow, "usajobs": usajobs, "yubhub": yubhub}[provider]
        company = module.company_identity(raw)
        return company.name, identity(*company.identity_parts)
    else:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    return label, identity(provider, adapter.company_slug(label))


def _retain_company_label(connection, company_id, company, provider, endpoint, check, existing_company):
    """Pin upstream identity separately from a user's mutable display name."""
    receipt_id = identity("aggregator-company-label-v1", provider, company_id)
    fingerprint = hashlib.sha256(_company_label(company.name).encode("utf-8")).hexdigest()
    receipt = connection.execute(select(m.audit).where(
        m.audit.c.id == receipt_id,
    )).mappings().one_or_none()
    if receipt is not None:
        payload = receipt["payload"]
        if (receipt["entity_id"] != company_id or receipt["action"] != _COMPANY_LABEL_ACTION
                or type(payload) is not dict
                or set(payload) != {"version", "provider", "label_sha256", "legacy_snapshot_ids"}
                or type(payload.get("version")) is not int or payload["version"] != 1
                or payload.get("provider") != provider
                or type(payload.get("label_sha256")) is not str
                or len(payload["label_sha256"]) != 64
                or any(character not in "0123456789abcdef" for character in payload["label_sha256"])
                or type(payload.get("legacy_snapshot_ids")) is not list
                or len(payload["legacy_snapshot_ids"]) > _LEGACY_COMPANY_SNAPSHOT_LIMIT
                or any(type(value) is not str for value in payload["legacy_snapshot_ids"])):
            raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
        if payload["label_sha256"] != fingerprint:
            raise SourceError("SOURCE_COMPANY_IDENTITY_CONFLICT")
        return

    # Existing immutable posting evidence can establish a legacy upstream label.
    # Bound the recovery work; missing/ambiguous history requires explicit review.
    candidate = m.posting_value_candidates
    snapshot = m.posting_snapshots
    qualifying_candidate = select(candidate.c.id).join(
        m.company_sources, m.company_sources.c.id == candidate.c.company_source_id,
    ).where(
        candidate.c.posting_snapshot_id == snapshot.c.id,
        candidate.c.posting_id == snapshot.c.posting_id,
        candidate.c.normalized["attributes"]["provider"].as_string() == provider,
        m.company_sources.c.company_id == company_id,
        m.company_sources.c.provider == provider,
        candidate.c.normalized["attributes"]["tenant"].as_string() == m.company_sources.c.tenant,
        candidate.c.normalized["attributes"]["source_endpoint"].as_string() == m.postings.c.source_url,
        candidate.c.normalized["attributes"]["source_id"].as_string().in_((
            m.company_sources.c.id, m.company_sources.c.collector_source_id,
        )),
    ).correlate(snapshot, m.postings).exists()
    posting_evidence = select(snapshot.c.id).where(
        snapshot.c.posting_id == m.postings.c.id, qualifying_candidate,
    ).correlate(m.postings).exists()
    missing_posting_evidence = connection.execute(select(m.postings.c.id).select_from(
        m.postings.join(m.jobs, m.jobs.c.id == m.postings.c.job_id),
    ).where(
        m.jobs.c.company_id == company_id,
        or_(m.postings.c.source == endpoint, m.postings.c.source_url == endpoint),
        ~posting_evidence,
    ).limit(1)).first()
    if missing_posting_evidence is not None:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    historical = snapshot.join(
        m.postings, m.postings.c.id == snapshot.c.posting_id,
    ).join(m.jobs, m.jobs.c.id == m.postings.c.job_id)
    unproven = connection.execute(select(snapshot.c.id).select_from(historical).where(
        m.jobs.c.company_id == company_id,
        or_(m.postings.c.source == endpoint, m.postings.c.source_url == endpoint),
        ~qualifying_candidate,
    ).limit(1)).first()
    if unproven is not None:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    rows = connection.execute(select(snapshot).select_from(historical).where(
        m.jobs.c.company_id == company_id, qualifying_candidate,
    ).order_by(snapshot.c.retrieved_at, snapshot.c.id).limit(
        _LEGACY_COMPANY_SNAPSHOT_LIMIT + 1,
    )).mappings().all()
    if len(rows) > _LEGACY_COMPANY_SNAPSHOT_LIMIT:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    if not rows and connection.execute(select(m.routes.c.id).where(
        m.routes.c.company_id == company_id, m.routes.c.provider == provider,
    ).limit(1)).first() is not None:
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    if (not rows and existing_company is not None
            and _company_label(existing_company["name"]) != _company_label(company.name)):
        # A bare row keyed by a lossy slug cannot authorize an arbitrary alias.
        raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
    for row in rows:
        check()
        raw = row["raw"]
        try:
            checksum = hashlib.sha256(json.dumps(
                raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED") from None
        if (checksum != row["sha256"]
                or row["id"] != identity(row["posting_id"], checksum)):
            raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
        label, recovered_company_id = _legacy_company_label(provider, raw)
        if recovered_company_id != company_id:
            raise SourceError("SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED")
        if _company_label(label) != _company_label(company.name):
            raise SourceError("SOURCE_COMPANY_IDENTITY_CONFLICT")
    connection.execute(m.audit.insert().values(
        id=receipt_id, entity_id=company_id, action=_COMPANY_LABEL_ACTION,
        timestamp=now(), payload={
            "version": 1, "provider": provider, "label_sha256": fingerprint,
            "legacy_snapshot_ids": [row["id"] for row in rows],
        },
    ))


def _safe_legacy_source_code(code):
    if type(code) is not str:
        return False
    return code in _SAFE_LEGACY_SOURCE_CODES


def _public_collection_failure(failure):
    if isinstance(failure, httpx.HTTPError):
        public_failure = SourceError("SOURCE_NETWORK_ERROR")
        category = "NETWORK_ERROR"
    elif isinstance(failure, SourceError):
        category = source_collection_error_category(failure.code)
        if category is None and not _safe_legacy_source_code(failure.code):
            return SourceCollectionBoundaryError("SOURCE_COLLECTION_FAILED"), None
        public_code = category if category in _PUBLIC_TERMINAL_SOURCE_CATEGORIES else failure.code
        public_failure = SourceError(public_code, retry_seconds=failure.retry_seconds)
    else:
        public_failure = SourceCollectionBoundaryError("SOURCE_COLLECTION_FAILED")
        category = None
    if category is not None:
        public_failure.operation_error_category = category
    return public_failure, category


_USE_PROVIDER_DEFAULT_RATE = object()

_UNSUPPORTED_SOURCE_FEATURES = frozenset({
    SourceCapability.DIRECT_APPLICATION,
    SourceCapability.APPLICATION_STATUS,
})


def _declared_capabilities(adapter):
    """Validate an extension or built-in declaration before it is persisted."""
    try:
        capabilities = adapter.capabilities()
    except Exception:
        raise ValueError("SOURCE_CAPABILITIES_INVALID") from None
    if (not isinstance(capabilities, SourceCapabilities)
            or not isinstance(capabilities.strategy, CollectionStrategy)
            or capabilities.strategy is CollectionStrategy.DISABLED
            or not isinstance(capabilities.features, frozenset)
            or not all(isinstance(feature, SourceCapability)
                       for feature in capabilities.features)
            or capabilities.features & _UNSUPPORTED_SOURCE_FEATURES):
        raise ValueError("SOURCE_CAPABILITIES_INVALID")
    locale = capabilities.locale_metadata
    if locale is not None and (
            not isinstance(locale, SourceLocaleCapabilities)
            or any(not isinstance(state, LocaleCapabilityState)
                   for state in (locale.country, locale.currency, locale.remote))):
        raise ValueError("SOURCE_CAPABILITIES_INVALID")
    try:
        capabilities.as_dict()
    except Exception:
        raise ValueError("SOURCE_CAPABILITIES_INVALID") from None
    return capabilities


def configure_source(store, tenant, provider="greenhouse", enabled=True, poll_interval=300, concurrency=1,
                     request_timeout=10, rate_limit=_USE_PROVIDER_DEFAULT_RATE, jitter_seconds=30, *, connection=None,
                     preserve_existing=False, registry=None):
    if provider == "remote_ok":
        provider = "remoteok"
    if rate_limit is _USE_PROVIDER_DEFAULT_RATE:
        rate_limit = 30 if provider == "yubhub" else 60
    if provider == "greenhouse":
        tenant = tenant_identifier(tenant)
    elif provider == "lever":
        from services.discovery.sources.lever import tenant_identity as lever_tenant_identity
        tenant = lever_tenant_identity(tenant)
    elif provider == "recruitee":
        from services.discovery.sources.recruitee import tenant_identity as recruitee_tenant_identity
        tenant = recruitee_tenant_identity(tenant)
    elif provider == "workable":
        from services.discovery.sources.workable import tenant_identifier as workable_tenant_identifier
        tenant = workable_tenant_identifier(tenant)
    elif provider == "smartrecruiters":
        from services.discovery.sources.smartrecruiters import tenant_identifier as smartrecruiters_tenant_identifier
        tenant = smartrecruiters_tenant_identifier(tenant)
    else:
        tenant = str(tenant or "default").strip().casefold()
    values = (poll_interval, concurrency, request_timeout, rate_limit, jitter_seconds)
    if type(enabled) is not bool or any(type(value) is not int for value in values):
        raise ValueError("Source policy values must use explicit boolean/integer types")
    if not 300 <= poll_interval <= 604800 or not 1 <= concurrency <= 8 or not 2 <= request_timeout <= 60:
        raise ValueError("Source poll interval, concurrency, or request timeout is outside supported bounds")
    if not 1 <= rate_limit <= 600 or not 0 <= jitter_seconds <= 300:
        raise ValueError("Source rate limit or jitter is outside supported bounds")
    source_id = identity(provider, tenant)
    policy = {"provider": provider, "tenant": tenant, "request_timeout": request_timeout,
              "rate_limit": rate_limit, "concurrency": concurrency}
    capabilities = _declared_capabilities(source_adapter(policy, registry=registry))
    declared = capabilities.as_dict()
    with (nullcontext(connection) if connection is not None else store.engine.begin()) as connection:
        if preserve_existing:
            insert = {'postgresql': postgres_insert, 'sqlite': sqlite_insert}[connection.dialect.name]
            connection.execute(insert(m.job_sources).values(
                id=source_id, provider=provider, tenant=tenant, name=tenant, enabled=enabled,
                strategy=capabilities.strategy.value, capabilities=declared,
                poll_interval=poll_interval, concurrency=concurrency, request_timeout=request_timeout,
                rate_limit=rate_limit, jitter_seconds=jitter_seconds, health_status='NOT_CHECKED'
            ).on_conflict_do_nothing())
            return source_id
        upsert(connection, m.job_sources, {"id": source_id, "provider": provider, "tenant": tenant,
            "name": tenant, "enabled": enabled, "strategy": capabilities.strategy.value,
            "capabilities": declared, "poll_interval": poll_interval, "concurrency": concurrency,
            "request_timeout": request_timeout, "rate_limit": rate_limit, "jitter_seconds": jitter_seconds,
            "health_status": "NOT_CHECKED"})
        connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id).values(
            enabled=enabled, strategy=capabilities.strategy.value, capabilities=declared,
            poll_interval=poll_interval, concurrency=concurrency, request_timeout=request_timeout,
            rate_limit=rate_limit, jitter_seconds=jitter_seconds))
        store._audit(connection, source_id, "SOURCE_CONFIGURED", {
            "provider": provider, "tenant": tenant, "strategy": capabilities.strategy.value,
            "poll_interval": poll_interval, "concurrency": concurrency,
            "request_timeout": request_timeout, "rate_limit": rate_limit, "jitter_seconds": jitter_seconds})
    return source_id


def _posting_checksum(raw):
    encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def persist_posting(connection, data):
    # Reserve the ID before comparing: a SELECT-before-upsert race could reparent
    # a posting when concurrent PostgreSQL collectors both initially see no row.
    insert = {'postgresql': postgres_insert, 'sqlite': sqlite_insert}[connection.dialect.name]
    # Both the ID and (source, native ID) identify a posting. An explicit conflict
    # target can still lose a concurrent race on the other unique constraint.
    created = connection.execute(insert(m.postings).values(**data).on_conflict_do_nothing()
                                 .returning(m.postings.c.id)).scalar_one_or_none() is not None
    previous = connection.execute(select(m.postings).where(m.postings.c.id == data['id']).with_for_update()).mappings().one_or_none()
    if previous is None or any(previous[key] != data[key] for key in ('job_id', 'source', 'source_job_id')):
        raise ValueError('POSTING_SOURCE_IDENTITY_CONFLICT')
    connection.execute(update(m.postings).where(m.postings.c.id == data['id']).values(
        **{key: data[key] for key in ('source_url', 'application_url', 'raw', 'fetched_at')}))
    checksum = _posting_checksum(data["raw"])
    upsert(connection, m.posting_snapshots, {"id": identity(data["id"], checksum), "posting_id": data["id"],
        "raw": data["raw"], "sha256": checksum, "retrieved_at": data["fetched_at"]})
    if created:
        return "new"
    return "unchanged" if _posting_checksum(previous["raw"]) == checksum else "updated"


def _latest_valid_posted_dates(connection, posting_id):
    """Return the newest parseable date claim for one exact posting."""
    before = None
    while True:
        statement = select(
            m.posting_value_candidates.c.id,
            m.posting_value_candidates.c.normalized,
            m.posting_value_candidates.c.observed_at,
        ).where(m.posting_value_candidates.c.posting_id == posting_id)
        if before is not None:
            statement = statement.where(or_(
                m.posting_value_candidates.c.observed_at < before['observed_at'],
                and_(m.posting_value_candidates.c.observed_at == before['observed_at'],
                     m.posting_value_candidates.c.id < before['id']),
            ))
        candidates = list(connection.execute(statement.order_by(
            m.posting_value_candidates.c.observed_at.desc(),
            m.posting_value_candidates.c.id.desc(),
        ).limit(64)).mappings())
        for candidate in candidates:
            attributes = (candidate['normalized'] or {}).get('attributes') or {}
            reference = next((parsed for value in (
                attributes.get('reported_posted_at_reference_at'),
                candidate['observed_at'],
                attributes.get('last_collected_at'),
                attributes.get('first_seen_at'),
            ) if (parsed := parse_timestamp(value)) is not None), None)
            if parse_timestamp(attributes.get('reported_posted_at'), reference_at=reference) is not None:
                return {**attributes, 'observed_at': candidate['observed_at']}
        if len(candidates) < 64:
            return {}
        before = candidates[-1]


def _approved_source_capabilities(source, adapter):
    """A registry change needs explicit source configuration before any egress."""
    from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut

    def _same_json_values(left, right):
        """Compare JSON values without Python's bool/int equality coercion."""
        try:
            return json.dumps(left, sort_keys=True, ensure_ascii=False,
                              separators=(",", ":"), allow_nan=False) == json.dumps(
                right, sort_keys=True, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return False

    approved = False
    try:
        capabilities = adapter.capabilities()
        declared = capabilities.as_dict() if isinstance(capabilities, SourceCapabilities) else None
        stored = source.get("capabilities")
        # Locale metadata is display-only. Preserve collection for sources
        # configured before this optional projection was introduced, but
        # accept a legacy row only when every prior capability field is
        # byte-for-byte equivalent to today's declaration. Any stored locale
        # object, strategy drift, or other stale/malformed capability still
        # requires explicit source reconfiguration before egress.
        legacy_locale_only = (
            isinstance(stored, dict)
            and isinstance(declared, dict)
            and "locale_metadata" not in stored
            and "locale_metadata" in declared
            and _same_json_values(
                stored, {key: value for key, value in declared.items()
                         if key != "locale_metadata"})
        )
        # JSON values must match by type as well as value: persisted booleans
        # and integers compare equal in Python but are distinct JSON values.
        declaration_matches = _same_json_values(stored, declared)
        approved = (isinstance(capabilities, SourceCapabilities)
            and isinstance(capabilities.strategy, CollectionStrategy)
            and capabilities.strategy is not CollectionStrategy.DISABLED
            and isinstance(capabilities.features, frozenset)
            and all(isinstance(value, SourceCapability) for value in capabilities.features)
            and not (capabilities.features & _UNSUPPORTED_SOURCE_FEATURES)
            and source['strategy'] == capabilities.strategy.value
            and (declaration_matches or legacy_locale_only))
    except (DiscoveryPaused, OperationCancelled, OperationControlUnavailable, OperationTimedOut):
        raise
    except Exception:
        # Declaration callbacks are not a trusted public diagnostic boundary.
        # Raise outside this handler so private exception chains are not retained.
        pass
    if not approved:
        raise SourceError('SOURCE_CHANGED')
    return capabilities


def _terminal_bootstrap_heads(connection, source, profile, company_ids):
    """Prefilter consumed attempts, never authorize a new request or retry."""
    request, operation, bound = m.company_discovery_requests, m.operations, m.company_sources
    rows = connection.execute(select(request.c.company_id, operation).select_from(
        request.join(operation, operation.c.id == request.c.operation_id)
        .join(bound, bound.c.id == request.c.company_source_id)).where(
            request.c.company_id.in_(sorted(company_ids)),
            request.c.profile_id == profile['id'], request.c.profile_version == profile['version'],
            request.c.authorization.in_({'AGGREGATOR_BOOTSTRAP_PENDING', 'AGGREGATOR_BOOTSTRAP_VERIFIED'}),
            bound.c.collector_source_id == source['id'], bound.c.provider == source['provider'],
            bound.c.tenant == source['tenant'], operation.c.kind == 'COMPANY_DISCOVER',
            operation.c.state.in_({'BLOCKED', 'FAILED', 'DEAD_LETTERED', 'COMPLETED'}),
            operation.c.attempt_count > 0, operation.c.completed_at.is_not(None),
            operation.c.next_attempt_at.is_(None), operation.c.lease_expires_at.is_(None),
            operation.c.cancel_requested.is_(False))).mappings()
    return {row['company_id']: {key: row[key] for key in operation.c.keys()} for row in rows}


def _prepare_aggregator_bootstrap_hints(store, source, profile, normalized, check):
    """Parse at most two untrusted pointers without holding a DB transaction."""
    if (not profile or source['provider'] not in {'wwr', 'remotive', 'yubhub'}
            or source['tenant'] != 'default' or not normalized):
        return {}
    policy = (profile.get('preferences') or {}).get('company_discovery') or {}
    if policy.get('company_discovery_enabled', True) is not True:
        return {}
    company_ids = {identity(*item.company.identity_parts) for item, _ in normalized}
    from services.company_discovery.aggregator_bootstrap import (
        canonical_digest, extract_bootstrap_hint, normalized_projection,
    )
    from services.company_discovery.requests import _authorize_discovery_request
    from services.company_discovery.public_client import PublicFetchError
    from services.discovery.matching import score_ordinary_match
    from services.matching.user_match_feedback import list_feedback_preferences_on

    # YubHub supplies the exact outbound link in its bounded response.
    # Skip unsupported ATS links before allocating the same two child slots.
    if source['provider'] == 'yubhub':
        admitted = []
        for item, job in normalized:
            check()
            if extract_bootstrap_hint(item.raw, job) is not None:
                admitted.append((item, job))
        normalized = admitted
        if not normalized:
            return {}
    planned = []
    attempted_companies = set()
    with store.engine.connect() as connection:
        if connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == profile['id'])).scalar_one_or_none() != profile['version']:
            return {}
        feedback_preferences = list_feedback_preferences_on(
            connection, profile['id'],
        )["items"]
        existing = set(connection.execute(select(m.companies.c.id).where(
            m.companies.c.id.in_(sorted(company_ids)))).scalars())
        terminal = _terminal_bootstrap_heads(connection, source, profile, company_ids)
        consumed = {}
        for item, job in normalized:
            check()
            if len(attempted_companies) >= 2:
                break
            company_id = identity(*item.company.identity_parts)
            if company_id in attempted_companies or job['attributes'].get('fictional'):
                continue
            if company_id in existing:
                score = score_ordinary_match(
                    job, profile, feedback_preferences=feedback_preferences,
                )['score']
                minimum = policy.get('minimum_match_for_discovery', 60)
                # An unavailable score cannot satisfy an admission threshold.
                # Preserve a measured zero when a caller explicitly sets zero.
                if score is None or score < minimum:
                    continue
            if company_id in terminal and company_id not in consumed:
                try:
                    # Reuse the canonical observational validator, without its
                    # write-lock path. Validate only terminal heads encountered
                    # before the fresh budget fills; malformed/stale authority
                    # must not let a caller steer selection past an employer.
                    authority = _authorize_discovery_request(
                        store, terminal[company_id], connection, lock=False)
                    consumed[company_id] = authority['aggregator_bootstrap_pending']['binding']
                except (PublicFetchError, AttributeError, KeyError, TypeError, ValueError):
                    consumed[company_id] = None
            prior = consumed.get(company_id)
            if (prior is not None and prior['selected_requisition'] == job['requisition']
                    and prior['raw_sha256'] == canonical_digest(item.raw)
                    and prior['normalized_sha256'] == canonical_digest(normalized_projection(job))):
                continue
            attempted_companies.add(company_id)
            planned.append((item, job))

    hints = {}
    for item, job in planned:
        check()
        company_id = identity(*item.company.identity_parts)
        hint = extract_bootstrap_hint(item.raw, job)
        check()
        if hint is not None:
            hints[(company_id, job['requisition'])] = hint
    return hints


def _aggregator_bootstrap_candidates(connection, profile, candidate_ids, new_company_ids, prepared, check):
    """Bind generated hints to exact current winners; hints grant no authority."""
    if not profile or not candidate_ids or not prepared:
        return {}
    policy = (profile.get('preferences') or {}).get('company_discovery') or {}
    if policy.get('company_discovery_enabled', True) is not True:
        return {}
    if connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile['id'])).scalar_one_or_none() != profile['version']:
        return {}
    from services.company_discovery.aggregator_bootstrap import canonical_digest, normalized_projection

    candidate = m.posting_value_candidates
    snapshot = m.posting_snapshots
    rows = connection.execute(select(
        candidate.c.id, candidate.c.normalized, candidate.c.application_url,
        snapshot.c.raw, m.jobs.c.company_id, m.jobs.c.attributes.label('job_attributes'),
        m.matches.c.score,
    ).select_from(candidate.join(m.postings, m.postings.c.id == candidate.c.posting_id)
        .join(m.jobs, m.jobs.c.id == m.postings.c.job_id)
        .join(snapshot, and_(snapshot.c.id == candidate.c.posting_snapshot_id,
                             snapshot.c.posting_id == candidate.c.posting_id))
        .outerjoin(m.matches, and_(m.matches.c.job_id == m.jobs.c.id,
            m.matches.c.profile_id == profile['id'], m.matches.c.profile_version == profile['version']))
    ).where(candidate.c.id.in_(sorted(candidate_ids)), candidate.c.application_url.in_([
        hint['candidate_url'] if hint['provider'] == 'yubhub' else hint['listing_url']
        for hint in prepared.values()
    ]))).mappings()
    ordered = sorted(rows, key=lambda row: (-(row['score'] or 0), row['company_id'], row['id']))
    hints = {}
    for row in ordered:
        check()
        attrs = row['job_attributes'] or {}
        if ((attrs.get('source_resolution') or {}).get('selected_candidate_id') != row['id']
                or attrs.get('fictional')):
            continue
        if row['company_id'] not in new_company_ids and (
                row['score'] is None or row['score'] < policy.get('minimum_match_for_discovery', 60)):
            continue
        normalized = dict(row['normalized'], application_url=row['application_url'])
        hint = prepared.get((row['company_id'], normalized['requisition']))
        if (hint is not None and hint['raw_sha256'] == canonical_digest(row['raw'])
                and hint['normalized_sha256'] == canonical_digest(normalized_projection(normalized))):
            hints[row['id']] = hint
    return hints


def _collection_parent_lineage(connection, source_id, profile, operation_id, attempt, *, lock=False):
    """Bind a staged child to the currently running source-collection attempt."""
    if operation_id is None and attempt is None:
        return {}
    if (not isinstance(operation_id, str) or not operation_id or len(operation_id) > 128
            or type(attempt) is not int or attempt < 1 or profile is None):
        raise SourceError('SOURCE_CHANGED')
    operation_query = select(m.operations).where(m.operations.c.id == operation_id)
    if lock:
        operation_query = operation_query.with_for_update()
    operation = connection.execute(operation_query).mappings().one_or_none()
    if (operation is None or operation['kind'] != 'DISCOVER'
            or operation['state'] != 'RUNNING' or operation['cancel_requested']
            or operation['attempt_count'] != attempt or operation['entity_id'] != profile['id']):
        raise SourceError('SOURCE_CHANGED')
    try:
        lease = datetime.fromisoformat(operation['lease_expires_at'])
        live = lease.tzinfo is not None and lease > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        live = False
    params = operation['params']
    if (not live or not isinstance(params, dict) or params.get('source_id') != source_id
            or params.get('rescore_only')
            or ('profile_version' in params and params['profile_version'] != profile['version'])
            or ('profile_ids' in params and (
                not isinstance(params['profile_ids'], list) or not params['profile_ids']
                or any(not isinstance(value, str) or not value for value in params['profile_ids'])
                or params['profile_ids'][0] != profile['id']))
            or connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == profile['id'])).scalar_one_or_none() != profile['version']):
        raise SourceError('SOURCE_CHANGED')
    return {'parent_operation_id': operation_id, 'parent_operation_attempt': attempt}


def _configured_company_source_disabled(connection, source, source_id):
    from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
    if public_ats_provider_contract(source.get("provider")) is None:
        return False
    return connection.execute(select(m.company_sources.c.id).where(
        m.company_sources.c.collector_source_id == source_id,
        m.company_sources.c.enabled.is_(False),
    ).limit(1)).first() is not None


def _global_source_snapshot_eligible(
        strategy, collection_contract, native_posting_id, bound, collection_operation):
    """Only expose counts from ordinary source-wide searches to /sources."""
    return (native_posting_id is None and collection_contract is None
            and strategy not in {CollectionStrategy.BROWSER,
                                 CollectionStrategy.ACCESSIBILITY}
            and bound is None
            and collection_operation is None)


def collect_source(store, source_id, profile_id, profile_version=None, check=None, transport=None,
                   *, refresh_matches=True, import_guard=None, registry=None,
                   collection_contract=None, parent_operation_id=None, parent_operation_attempt=None,
                   collection_operation=None, native_posting_id=None, persist_resume_checkpoint=None,
                   persist_match_handoff=None):
    """Capture source values, optionally deferring profile scoring to the caller.

    Saved-search workers defer scoring until persisted criteria admit candidates.
    The profile still supplies discovery-request ownership during capture.
    A supplied parent pair identifies only that live source-collection attempt.
    Its optional replay checkpoint is written in the same transaction as the postings.
    An optional match handoff is staged in that same transaction with the
    deduplicated canonical job IDs when deferred matching follows collection.
    Native posting selection observes one posting from a fresh, unbound Greenhouse
    collector. It neither reconciles the board inventory nor updates withdrawals.
    """
    check = check or (lambda: None)
    profile = store.profile(profile_id, profile_version) if profile_id is not None else None
    check()
    timestamp = now()
    started_monotonic = _monotonic_clock()
    adapter = None
    capabilities = None
    source = None
    bound = None
    from services.company_discovery.ats_enrollment import bound_company_source

    def begin_collection():
        nonlocal adapter, bound, capabilities, source
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            _collection_parent_lineage(connection, source_id, profile,
                                       parent_operation_id, parent_operation_attempt)
            source = dict(connection.execute(select(m.job_sources).where(m.job_sources.c.id == source_id)).mappings().one())
            if import_guard and getattr(import_guard, "typed_route_intent", False):
                # Typed authority locks the company, profile, job and exact
                # route pair before generic source binding takes domain/source locks.
                _typed_import_authorization(import_guard, connection, source_id)
            bound = bound_company_source(store, connection, source, lock=True)
            source = dict(connection.execute(select(m.job_sources).where(m.job_sources.c.id == source_id).with_for_update()).mappings().one())
            if _configured_company_source_disabled(connection, source, source_id):
                raise SourceError("COMPANY_SOURCE_DISABLED")
            if not source["enabled"]:
                raise SourceError("SOURCE_DISABLED")
            # Only the exact broken collector named by a validated rediscovery
            # skips its own backoff; every other source keeps its policy.
            if getattr(import_guard, "source_broken_collector_id", None) != source_id:
                if source["backoff_until"] and source["backoff_until"] > timestamp:
                    raise SourceError("SOURCE_BACKOFF")
                if source["last_attempt"] and datetime.fromisoformat(source["last_attempt"]) + timedelta(seconds=source["poll_interval"]) > datetime.now(timezone.utc):
                    raise SourceError("SOURCE_COOLDOWN")
            adapter = source_adapter(
                source, transport=transport, check=check, registry=registry,
            )
            capabilities = _approved_source_capabilities(source, adapter)
            if isinstance(adapter, Greenhouse):
                adapter.set_authoritative_tenant_binding(bound is not None)
            if native_posting_id is not None and (
                    type(native_posting_id) is not int or native_posting_id <= 0
                    or source["provider"] != "greenhouse"
                    or not isinstance(adapter, Greenhouse) or bound is not None
                    or parent_operation_id is None or profile is None):
                raise SourceError("SOURCE_CHANGED")
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id).values(last_attempt=timestamp, health_status="COLLECTING"))

    try:
        # This transaction spans source locks, authority reads, and state
        # updates. Bound each database lifecycle call without applying a
        # shorter arbitrary deadline to the full multi-statement block.
        begin_collection()
    except BaseException:
        _close_source_adapter(adapter)
        raise
    available = None
    observed_endpoint = None
    enumerated = accepted = completeness_sum = salary_known = None
    authority_rejected = False
    deferred_public_failure = None
    try:
        if capabilities.strategy in {CollectionStrategy.BROWSER,
                                    CollectionStrategy.ACCESSIBILITY}:
            if not callable(getattr(check, "consume_page", None)):
                raise SourceCollectionContractError("PAGE_BUDGET_REQUIRED")
            if not isinstance(collection_contract, CollectionContract):
                raise SourceCollectionContractError("COLLECTION_CONTRACT_REQUIRED")
        batch = (adapter.search() if native_posting_id is None
                 else adapter.search_posting(native_posting_id))
        observed_endpoint = batch.endpoint
        available = True
        collection_result = None
        quarantined = batch.quarantined_id_count if isinstance(batch, QuarantinedSearchBatch) else 0
        enumerated = len(batch.items) + quarantined
        complete_inventory = batch.complete_inventory and not quarantined
        # These are aggregate full-feed source collections only. A native
        # single-posting fetch, a browser session, or an explicitly bounded
        # collection contract cannot define global source totals.
        global_snapshot_eligible = _global_source_snapshot_eligible(
            capabilities.strategy, collection_contract, native_posting_id,
            bound, collection_operation)
        normalized = []
        rejected = quarantined
        for item in batch.items:
            check()
            try:
                provenance = capture_parser(adapter)
                parsed = adapter.normalize(item.raw)
                # Greenhouse retains its explicit metadata-only inventory contract.
                # Direct normalizers retain their sparse-description behavior.
                if source["provider"] in {
                        "lever", "recruitee", "remotive", "remoteok", "workable", "wwr"}:
                    description = parsed.get("description")
                    if not isinstance(description, str) or not description.strip():
                        raise SourceError("SOURCE_INVALID_JOB")
                parsed['attributes']['prompt_provenance'] = provenance
                normalized.append((item, parsed))
            except SourceError:
                rejected += 1
        # Verified automatic employer collections may enrich only a few
        # profile-relevant metadata-only rows. Revalidate the same live
        # bootstrap lease and source binding before each bounded detail phase;
        # ordinary Greenhouse polling keeps its original request behavior.
        if (collection_operation is not None
                and source["provider"] == "greenhouse"
                and isinstance(adapter, Greenhouse)
                and bound is not None and complete_inventory and not rejected):
            detail_candidates = _greenhouse_detail_candidates(normalized, profile)
            if detail_candidates:
                from services.company_discovery.bootstrap_posting_identity import authorized_native_context
                candidate_ids = {id(item) for item in detail_candidates}
                for index, (item, original_job) in enumerate(normalized):
                    if id(item) not in candidate_ids:
                        continue
                    check()
                    with store.engine.begin() as connection:
                        if connection.dialect.name == 'sqlite':
                            connection.exec_driver_sql('BEGIN IMMEDIATE')
                        authorized_native_context(connection, store, collection_operation,
                                                  profile, source, bound)
                    try:
                        detail = adapter.fetch(item.raw['id'])
                    except (SourceError, httpx.HTTPError):
                        # Optional enrichment must not invalidate a complete
                        # metadata inventory. A worker stop remains authoritative.
                        check()
                        continue
                    if not detail.get('content'):
                        continue
                    verified = _verified_greenhouse_detail(
                        item.raw, detail, adapter, career_url=bound["career_url"])
                    if verified is None:
                        continue
                    persisted_raw, normalized_raw = verified
                    enriched = adapter.normalize(normalized_raw)
                    enriched['attributes']['prompt_provenance'] = original_job['attributes'].get(
                        'prompt_provenance')
                    normalized[index] = (SourceItem(persisted_raw, item.company), enriched)
        if collection_contract is not None:
            collection_output = {
                # Completeness anchors describe the provider batch, not only
                # the subset that survived local normalization.
                "items": [item.raw for item in batch.items],
            }
            if collection_contract.count_key is not None and complete_inventory:
                # A declared complete inventory makes the enumerated batch size
                # authoritative. Never synthesize provider count evidence from
                # the subset that happened to normalize successfully.
                collection_output[collection_contract.count_key] = len(batch.items)
            collection_result = validate_collection_output(collection_output, collection_contract)
            if collection_result.code == "OUTPUT_VALID" and rejected:
                collection_result = CollectionValidation(
                    "STRUCTURE_INVALID", len(batch.items), None,
                )
            if collection_result.code != "OUTPUT_VALID":
                raise SourceCollectionContractError(collection_result.code, collection_result)
        if bound:
            for _, job in normalized:
                url = job.get('application_url')
                if source['provider']=='lever':
                    from services.discovery.sources.lever import listing_url
                    valid = listing_url(source['tenant'],url,identifier=job['requisition']) is not None
                elif source['provider'] == 'workable':
                    parsed = urlsplit(url) if url else None
                    valid = not url or (
                        parsed.scheme == 'https' and parsed.hostname == 'apply.workable.com'
                        and parsed.path == f"/{source['tenant']}/j/{job['requisition']}"
                        and parsed.query == '' and parsed.fragment == '')
                elif source['provider'] == 'recruitee':
                    parsed = urlsplit(url) if url else None
                    valid = not url or (
                        parsed.scheme == 'https'
                        and parsed.hostname == f"{source['tenant']}.recruitee.com"
                        and parsed.path == f"/o/{job['requisition']}"
                        and parsed.query == '' and parsed.fragment == '')
                else:
                    valid = not url or urlsplit(url).path.split('/')[:2] == ['',source['tenant']]
                if not valid:
                    raise SourceError('COMPANY_ATS_JOB_TENANT_MISMATCH')
        accepted = len(normalized)
        metrics = [posting_metrics(job, job.get('application_url')) for _, job in normalized]
        completeness_sum = sum(metric[0] for metric in metrics)
        salary_known = sum(int(metric[1]) for metric in metrics)
        if batch.items and not normalized:
            raise SourceError("SOURCE_NO_VALID_JOBS")
        # A stateful extension cannot change its declared collection authority
        # after fetching and have that new authority silently persisted.
        try:
            _approved_source_capabilities(source, adapter)
        except SourceError:
            authority_rejected = True
            raise
        strategy = capabilities.strategy.value
        direct_application = capabilities.supports(SourceCapability.DIRECT_APPLICATION)
        prepared_bootstrap = _prepare_aggregator_bootstrap_hints(store, source, profile, normalized, check)
        with store.engine.begin() as connection:
            if connection.dialect.name == 'sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            # Reauthorize in the shared ingestion/domain/source lock order.
            try:
                # Typed authorization takes profile/job/route locks before the
                # domain and source locks acquired by bound_company_source.
                # Keep the ordinary import order unchanged; the later check
                # below revalidates after binding locks are held.
                if import_guard and getattr(import_guard, "typed_route_intent", False):
                    _typed_import_authorization(import_guard, connection, source_id)
                fresh_bound = bound_company_source(store, connection, source, lock=True)
                if import_guard:
                    if import_guard and getattr(import_guard, "typed_route_intent", False):
                        _typed_import_authorization(import_guard, connection, source_id)
                    else:
                        import_guard(connection)
                current_source = connection.execute(select(m.job_sources).where(
                    m.job_sources.c.id == source_id).with_for_update()).mappings().one()
                if (global_snapshot_eligible
                        and (current_source['last_attempt'] != timestamp
                             or current_source['health_status'] != 'COLLECTING')):
                    raise SourceError('SOURCE_CHANGED')
                if _configured_company_source_disabled(connection, source, source_id):
                    raise SourceError("COMPANY_SOURCE_DISABLED")
                if not current_source['enabled']:
                    raise SourceError('SOURCE_DISABLED')
                if any(current_source[key] != source[key] for key in (
                        'provider', 'tenant', 'strategy', 'capabilities',
                        'request_timeout', 'rate_limit', 'concurrency')):
                    raise SourceError('SOURCE_CHANGED')
                if (fresh_bound or {}).get('id') != (bound or {}).get('id'):
                    raise SourceError('COMPANY_ATS_BINDING_REVIEW_REQUIRED')
                _collection_parent_lineage(connection, source_id, profile,
                                           parent_operation_id, parent_operation_attempt,
                                           lock=global_snapshot_eligible)
            except Exception:
                authority_rejected = True
                raise
            bound = fresh_bound
            from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
            first_party_ats = public_ats_provider_contract(source.get("provider")) is not None
            aggregator_identity = not bound and source["provider"] in {
                "wwr", "remoteok", "remotive", "arbeitnow", "usajobs", "yubhub",
            }
            def company_identity(company):
                return bound['company_id'] if bound else identity(*company.identity_parts)
            check()
            companies = {}
            new_companies = set()
            company_sources = {}
            pending_candidates = []
            batch_postings = {}
            duplicate_postings = 0
            batch_identities = {}
            posting_activity = {"new": 0, "unchanged": 0, "updated": 0}
            for company in ([batch.source_company] if batch.source_company else []) + [item.company for item, _ in normalized]:
                company_id = company_identity(company)
                previous_company = companies.get(company_id)
                if (aggregator_identity and previous_company is not None
                        and _company_label(previous_company.name) != _company_label(company.name)):
                    raise SourceError("SOURCE_COMPANY_IDENTITY_CONFLICT")
                companies[company_id] = company
            lock_company_ingestion(connection, companies)
            for company_id, company in sorted(companies.items()):
                existing_company = connection.execute(select(m.companies).where(
                    m.companies.c.id == company_id
                )).mappings().one_or_none()
                if existing_company is None:
                    new_companies.add(company_id)
                # The lock also serializes first-observation receipts. A curated
                # display name is not evidence of the original upstream label.
                if aggregator_identity:
                    _retain_company_label(
                        connection, company_id, company, source["provider"],
                        batch.endpoint, check, existing_company,
                    )
                # Aggregator adapters identify the listing origin, not an employer
                # website or employer-specific ATS tenant. Keep that distinction in
                # company records even when the feed attributes a posting to a company.
                upsert(connection, m.companies, {
                    "id": company_id,
                    "name": company.name if not bound and (first_party_ats or existing_company is None) else existing_company["name"],
                    "domain": company.domain if first_party_ats and not bound else (
                        existing_company["domain"] if existing_company else ""
                    ),
                }, replace=True)
                if bound:
                    connection.execute(update(m.company_sources).where(m.company_sources.c.id == bound['id'])
                                       .values(last_validation=timestamp, last_success=timestamp))
                    company_sources[company_id] = bound['id']
                    continue
                tenant_record = None
                if first_party_ats:
                    tenant_record = register_ats_tenant(
                        connection, company_id, provider=source["provider"], tenant_identifier=source["tenant"],
                        confidence=0.9, evidence=["configured public job source adapter"],
                    )
                company_source = upsert_company_job_source(
                    connection, company_id=company_id, provider=source["provider"], tenant_identifier=source["tenant"],
                    public_api_url=batch.endpoint if strategy in {"API", "PUBLIC_JSON"} else None,
                    feed_url=batch.endpoint if strategy == "FEED" else None,
                    search_url=batch.endpoint if strategy in {"PUBLIC_HTML", "BROWSER", "ACCESSIBILITY"} else None,
                    collection_strategy=strategy, confidence=0.9 if tenant_record else 0.45, enabled=True,
                    priority="NORMAL", discovered_automatically=False, preserve_controls=True,
                    ats_tenant_id=tenant_record["id"] if tenant_record else None,
                    last_validation=timestamp, last_success=timestamp,
                )
                connection.execute(update(m.company_sources).where(m.company_sources.c.id == company_source['id'])
                                   .values(collector_source_id=source_id))
                company_sources[company_id] = company_source['id']
            receipt_candidate_id = None
            if collection_operation is not None:
                from services.company_discovery.bootstrap_posting_identity import receipt_native_job_id
                receipt_candidate_id = receipt_native_job_id(connection, collection_operation)
            for item, job in sorted(normalized, key=lambda pair: (company_identity(pair[0].company), pair[1]['requisition'])):
                company_id = company_identity(item.company)
                native_job_id = identity(company_id, source["provider"], source["tenant"], job["requisition"])
                url = job.pop("application_url")
                source_job_id = (job["requisition"] if batch.source_company == item.company else identity(company_id, job["requisition"]))
                posting_id = identity(source_id, source_job_id)
                canonical = canonical_ingestion_job(connection, company_id=company_id,
                    proposed_id=native_job_id, posting_id=posting_id, application_url=url,
                    provider=source['provider'], tenant=source['tenant'], requisition=job['requisition'],
                    batch_identities=batch_identities)
                if (canonical is None and collection_operation is not None
                        and str(item.raw.get('id')) == receipt_candidate_id):
                    from services.company_discovery.bootstrap_posting_identity import bootstrap_posting_job
                    canonical = bootstrap_posting_job(connection, store, operation=collection_operation,
                        profile=profile, source=source, bound=bound, raw=item.raw,
                        requisition=job['requisition'], proposed_id=native_job_id,
                        posting_id=posting_id, source_job_id=source_job_id, batch_identities=batch_identities)
                job_id = canonical['id'] if canonical else native_job_id
                batch_identities.setdefault(job_id, []).append((source['provider'], source['tenant'], job['requisition']))
                existing_attributes = connection.execute(select(m.jobs.c.attributes).where(m.jobs.c.id == job_id)).scalar_one_or_none()
                existing_attributes = dict(existing_attributes or {})
                # The anchor belongs to this posting, not another canonical source
                # or a later poll. Prior valid snapshots carry the stable reference
                # while still allowing an explicit absolute source correction.
                previous_dates = _latest_valid_posted_dates(connection, posting_id) or (
                    existing_attributes if existing_attributes.get('source_id') == source_id else {})
                attrs = job['attributes']
                raw_date = attrs.get('reported_posted_at_raw', attrs.get('reported_posted_at'))
                # Adapters may validate another native field (RemoteOK epoch).
                # A missing/malformed display date must not erase that absolute
                # timestamp; keep the display claim and raw posting as provenance.
                absolute_date = parse_timestamp(attrs.get('reported_posted_at'))
                dates = normalize_reported_timestamp(
                    absolute_date.isoformat() if absolute_date else raw_date,
                    reference_at=timestamp, previous=previous_dates)
                if absolute_date:
                    dates['reported_posted_at_raw'] = raw_date
                attrs.update(dates)
                job["attributes"].update(
                    provider=source['provider'], tenant=source['tenant'],
                    source_id=source_id,
                    source_endpoint=batch.endpoint,
                    first_seen_at=existing_attributes.get("first_seen_at") or timestamp,
                    last_seen_at=timestamp,
                    last_collected_at=timestamp,
                )
                lock_candidate_job(connection, {"id": job_id, "company_id": company_id, **job,
                    'requisition': canonical['requisition'] if canonical else job['requisition']})
                # Attaching an authorized first-party posting to an existing job
                # retains its exact tenant route as an alias. Preserve the old
                # route and job identity; verified ATS filters need this binding.
                existing_route = None
                if job_id == native_job_id or bound:
                    existing_route = connection.execute(select(m.routes).where(
                        m.routes.c.company_id == company_id, m.routes.c.provider == source['provider'],
                        m.routes.c.tenant == source['tenant'], m.routes.c.requisition == job['requisition']
                    )).mappings().one_or_none()
                    if existing_route and existing_route['job_id'] != job_id:
                        raise SourceError('SOURCE_ROUTE_IDENTITY_CONFLICT')
                if (job_id == native_job_id or bound) and existing_route is None:
                    upsert(connection, m.routes, {"id": native_job_id, "job_id": job_id, "company_id": company_id, "provider": source["provider"],
                        "tenant": source["tenant"], "requisition": job["requisition"], "url": url})
                raw_key = json.dumps(item.raw, sort_keys=True, ensure_ascii=False)
                if posting_id in batch_postings:
                    if batch_postings[posting_id] != raw_key:
                        raise SourceError('SOURCE_DUPLICATE_JOB_ID')
                    # Count only a repeated exact source posting identity with
                    # identical raw evidence in this batch. Cross-source aliases
                    # and later re-observations are not duplicate evidence.
                    duplicate_postings += 1
                batch_postings[posting_id] = raw_key
                activity = persist_posting(connection, {"id": posting_id, "job_id": job_id,
                    "source": batch.endpoint, "source_job_id": source_job_id,
                    "source_url": batch.endpoint, "application_url": url,
                    "raw": item.raw, "fetched_at": timestamp})
                posting_activity[activity] += 1
                pending_candidates.append((posting_id, company_sources[company_id], job_id, job))
            success_values = {
                **({"name": batch.source_company.name} if batch.source_company else {}),
                "last_success": timestamp, "consecutive_failures": 0, "last_error": None,
                "last_failure_kind": None,
                "backoff_until": None, "health_status": "PARTIAL" if rejected else "HEALTHY",
                "jobs_seen": len(normalized),
            }
            if global_snapshot_eligible:
                # Keep the established success update before quality observation,
                # candidate resolution, and request admission. This row update
                # remains inside the shared ingestion transaction.
                try:
                    _collection_parent_lineage(
                        connection, source_id, profile, parent_operation_id,
                        parent_operation_attempt, lock=True)
                except SourceError:
                    authority_rejected = True
                    raise
                duration_ms = _monotonic_elapsed_ms(started_monotonic, _monotonic_clock())
                success_values.update(
                    last_collection_at=timestamp,
                    last_collection_new_postings=posting_activity["new"],
                    last_collection_duplicates=duplicate_postings,
                    last_collection_rejected=rejected,
                    last_collection_operation_id=parent_operation_id,
                    last_collection_attempt=parent_operation_attempt,
                    last_collection_duration_ms=duration_ms,
                )
                changed = connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == source_id,
                    m.job_sources.c.last_attempt == timestamp,
                    m.job_sources.c.health_status == "COLLECTING",
                ).values(**success_values))
                if changed.rowcount != 1:
                    raise SourceError("SOURCE_CHANGED")
            else:
                # Preserve the original write order and update behavior for
                # query-bounded, browser, and native single-posting collections.
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == source_id).values(**success_values))
            observation_at = now()
            observation_id = record_observation(connection, configured_source_id=source_id, observed_at=observation_at,
                source_endpoint=observed_endpoint,
                succeeded=True, available=available, enumerated=enumerated, accepted=accepted,
                completeness_sum=completeness_sum, salary_known=salary_known)
            generated_candidate_ids = set()
            for posting_id, company_source_id, _, values in pending_candidates:
                generated_candidate_ids.add(record_candidate(connection, posting_id=posting_id,
                    company_source_id=company_source_id, observation_id=observation_id, normalized=values))
            for job_id in sorted({entry[2] for entry in pending_candidates}):
                resolve_job_values(connection, job_id, at=observation_at, seen_at=timestamp,
                                   profile=profile if refresh_matches else None)
            if complete_inventory and not rejected:
                from services.discovery.lifecycle import reconcile_inventory
                reconcile_inventory(connection, endpoint=batch.endpoint, posting_ids=set(batch_postings),
                                    observation_id=observation_id)
            if profile is not None:
                bootstrap = _aggregator_bootstrap_candidates(connection, profile,
                    generated_candidate_ids, new_companies, prepared_bootstrap, check)
                try:
                    parent_lineage = _collection_parent_lineage(connection, source_id, profile,
                        parent_operation_id, parent_operation_attempt,
                        lock=global_snapshot_eligible)
                except SourceError:
                    authority_rejected = True
                    raise
                record_discovery_requests(connection, {entry[2] for entry in pending_candidates}, profile,
                    new_company_ids=new_companies,
                    aggregator_bootstrap_candidates=bootstrap,
                    allow_source_less=collection_operation is None,
                    **parent_lineage)
            completion = {"jobs_seen": len(normalized), "duplicates": duplicate_postings,
                          "rejected": rejected, "provider": source["provider"],
                          "posting_activity": posting_activity}
            if native_posting_id is not None:
                completion.update(
                    native_posting_id=native_posting_id, observation_id=observation_id,
                    parent_operation_id=parent_operation_id, parent_operation_attempt=parent_operation_attempt,
                )
            if collection_operation is not None:
                from services.discovery.source_collection_receipts import build_native_inventory
                completion['native_inventory'] = build_native_inventory(
                    connection, store, collection_operation, profile, source, bound,
                    observation_id=observation_id, started_at=timestamp,
                    provider_complete=complete_inventory, enumerated=enumerated,
                    accepted=accepted, rejected=rejected)
            store._audit(connection, source_id, "SOURCE_COLLECTION_COMPLETE", completion)
            result = {"source_id": source_id, "jobs_seen": len(normalized),
                      "duplicates": duplicate_postings, "rejected": rejected,
                      "posting_activity": posting_activity,
                      "strategy": strategy, "direct_application": direct_application,
                      "collection_result": ({
                          "code": collection_result.code,
                          "observed_count": collection_result.observed_count,
                          "tail_matches": collection_result.tail_matches,
                      } if collection_result is not None else None)}
            if persist_match_handoff is not None:
                try:
                    if parent_operation_id is None:
                        raise SourceError("SOURCE_CHANGED")
                    _collection_parent_lineage(connection, source_id, profile, parent_operation_id,
                                               parent_operation_attempt, lock=True)
                except SourceError:
                    authority_rejected = True
                    raise
                persist_match_handoff(
                    connection,
                    sorted({entry[2] for entry in pending_candidates}),
                    result,
                )
            if persist_resume_checkpoint is not None:
                try:
                    if parent_operation_id is None:
                        raise SourceError("SOURCE_CHANGED")
                    _collection_parent_lineage(connection, source_id, profile, parent_operation_id,
                                               parent_operation_attempt, lock=True)
                except SourceError:
                    authority_rejected = True
                    raise
                persist_resume_checkpoint(connection, result)
        return result
    except Exception as failure:
        from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut
        from services.company_discovery.source_failure import SourceBrokenAuthorizationError
        if isinstance(failure, AgentToolError) and failure.code == "PAGE_BUDGET_EXHAUSTED":
            failure = SourceCollectionContractError(failure.code)
        # Other public-fetch failures stay on the provider-failure path below.
        if authority_rejected or isinstance(
                failure, (DiscoveryPaused, OperationCancelled, OperationControlUnavailable,
                          OperationTimedOut, SourceCollectionContractError,
                          SourceBrokenAuthorizationError)):
            # A local authority revocation or budget stop is not a provider failure.
            # Restore the last observed health and failure metadata instead of
            # poisoning source availability or imposing provider backoff.
            with store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == source_id,
                    m.job_sources.c.last_attempt == timestamp,
                    m.job_sources.c.health_status == 'COLLECTING',
                ).values(
                    health_status=source["health_status"],
                    consecutive_failures=source["consecutive_failures"],
                    last_error=source["last_error"],
                    last_failure_kind=source.get("last_failure_kind"),
                    backoff_until=source["backoff_until"],
                    last_attempt=source["last_attempt"],
                ))
            if authority_rejected and isinstance(failure, SourceError):
                category = source_collection_error_category(failure.code)
                if category is not None:
                    failure.operation_error_category = category
            if isinstance(failure, SourceCollectionContractError):
                raise failure from None
            raise
        provider_boundary = available is None
        if provider_boundary:
            public_failure, operation_category = _public_collection_failure(failure)
            source_health_error = (failure.code if isinstance(failure, SourceError)
                                       and (operation_category is not None
                                            or _safe_legacy_source_code(failure.code))
                                       else operation_category)
        else:
            # Once a fetch has completed, failures belong to local normalization,
            # authorization, or persistence. Keep their transactional exception
            # semantics while persisting only a stable code/type, never its text.
            public_failure = failure
            operation_category = (source_collection_error_category(failure.code)
                                  if isinstance(failure, SourceError) else None)
            if operation_category is not None:
                failure.operation_error_category = operation_category
            source_health_error = (failure.code if isinstance(failure, SourceError)
                                   and (operation_category is not None
                                        or _safe_legacy_source_code(failure.code))
                                   else type(failure).__name__)
        # Only external fetch failures count against availability. Cancellation,
        # DB failures and local programming errors are not evidence of an outage.
        if available is None and (isinstance(failure, httpx.HTTPError) or isinstance(failure, SourceError)
                                 and type(failure.code) is str
                                 and (failure.code.startswith('SOURCE_HTTP_') or failure.code in {
                                     'SOURCE_RATE_LIMITED', 'SOURCE_REDIRECT_BLOCKED', 'SOURCE_TIME_LIMIT',
                                     'SOURCE_TIMEOUT', 'SOURCE_NETWORK_ERROR', 'SOURCE_SERVER_ERROR'})):
            available = False
        seconds = failure.retry_seconds if isinstance(failure, SourceError) else 60
        disabled = seconds > 31536000
        try:
            backoff = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        except OverflowError:
            backoff = datetime.max.replace(tzinfo=timezone.utc)
        from services.company_discovery.source_failure import classify_collection_failure
        failure_kind = classify_collection_failure(failure, operation_category)
        with store.engine.begin() as connection:
            record_observation(connection, configured_source_id=source_id, observed_at=now(),
                source_endpoint=observed_endpoint,
                succeeded=False, available=available, enumerated=enumerated, accepted=accepted,
                completeness_sum=completeness_sum, salary_known=salary_known,
                error_code=source_health_error)
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id).values(
                consecutive_failures=m.job_sources.c.consecutive_failures + 1,
                health_status="RATE_LIMITED" if operation_category == "RATE_LIMITED" else "FAILED",
                last_error=source_health_error,
                last_failure_kind=failure_kind,
                backoff_until=backoff.isoformat(),
                **({"enabled": False} if disabled else {})))
            if operation_category is not None:
                store._audit(connection, source_id, "SOURCE_COLLECTION_FAILED", {
                    "error_category": operation_category,
                    "provider": source["provider"],
                })
        if bound is not None and profile_id is not None and failure_kind is not None:
            from services.company_discovery.source_failure import (
                FIRST_PARTY_PROVIDERS,
                queue_broken_source_rediscovery,
            )
            if source["provider"] in FIRST_PARTY_PROVIDERS:
                try:
                    queue_broken_source_rediscovery(
                        store, source_id, profile_id, failure_kind,
                    )
                except Exception as trigger_failure:
                    # The configured-source failure remains authoritative even
                    # if the bounded trigger could not be persisted.
                    _LOGGER.warning(
                        "company_source_broken_trigger_failed:%s",
                        f"{type(trigger_failure).__module__}.{type(trigger_failure).__name__}",
                    )
        if public_failure is failure:
            raise
        deferred_public_failure = public_failure
    finally:
        _close_source_adapter(adapter)
    if deferred_public_failure is not None:
        raise deferred_public_failure from None
