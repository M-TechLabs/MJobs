"""Durable company ATS tenant/source records and explicit company hierarchy."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime
import math
import re
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import String, and_, cast, func, literal, or_, select, union_all, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.audit_history import record_company_discovered, record_company_source_enrolled
from services.company_discovery.source_host_locks import lock_company_source_hosts
from services.company_discovery.capabilities import company_source_capabilities
from services.discovery.source_timing import valid_duration_ms
from services.matching.engine import CATEGORY_THRESHOLDS


_PRIORITIES = {"USER_PINNED", "HIGH", "NORMAL", "LOW", "DORMANT"}
_COLLECTION_STRATEGIES = {
    "UNKNOWN", "API", "FEED", "PUBLIC_JSON", "PUBLIC_HTML", "ASSISTED", "MANUAL", "DISABLED",
    "PUBLIC_API", "RSS", "STRUCTURED_JSON", "SEARCH_PAGE", "HTML", "BROWSER", "ACCESSIBILITY", "FIXTURE",
}
_UNSET = object()
_ORIGIN_CONTEXT_BATCH_SIZE = 64
_COMPANY_SOURCE_HISTORY_ACTIONS = (
    "COMPANY_SOURCE_DISCOVERED",
    "COMPANY_FEED_IMPORT_COMPLETE",
    "COMPANY_SOURCE_REFRESHED",
    "COMPANY_SOURCE_REFRESH_FAILED",
    "COMPANY_SOURCE_MIGRATION_REVIEW",
    "COMPANY_SOURCE_MONITORING_REVIEWED",
)

_RELEVANT_MATCH_MINIMUM_SCORE = next(
    threshold for threshold, category, _label in CATEGORY_THRESHOLDS
    if category == "POSSIBLE"
)

# These are the only collection origins for which the employer-bootstrap path
# currently stores enough durable, profile-bound posting lineage to display a
# source label and public job identifier.
_DISCOVERED_FROM_LABELS = {
    "remotive": "Remotive",
    "wwr": "We Work Remotely",
    "yubhub": "YubHub",
}
# Reviewed (user-confirmed) enrollments may additionally credit other
# default-tenant aggregators whose collector stamps source_id/source_endpoint
# and a native job ID. This is user-reported attribution bound to the exact
# request/operation/revision; it is never accepted on the verified-receipt path,
# which stays limited to the aggregators the bootstrap verifier understands.
# TestedRecruits is excluded: it is not a default-tenant source.
_REVIEWED_ORIGIN_LABELS = {
    **_DISCOVERED_FROM_LABELS,
    "remoteok": "Remote OK",
    "arbeitnow": "Arbeitnow",
    "usajobs": "USAJOBS",
}
_PUBLIC_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA256_HEX = re.compile(r"[a-f0-9]{64}\Z")


def _token(value, name, maximum, *, required=True, fold=False):
    result = str(value or "").strip()
    if required and not result:
        raise ValueError(f"COMPANY_SOURCE_{name}_REQUIRED")
    if len(result) > maximum:
        raise ValueError(f"COMPANY_SOURCE_{name}_INVALID")
    return result.casefold() if fold else result


def _recorded_ats_provider(source, tenant):
    """Project only a validated, recognized ATS identity bound to this source."""
    if not isinstance(tenant, dict):
        return None
    if (tenant.get("id") != source.get("ats_tenant_id")
            or tenant.get("company_id") != source.get("company_id")
            or tenant.get("provider") != source.get("provider")
            or tenant.get("tenant_identifier") != source.get("tenant")):
        return None
    try:
        source_confidence = source.get("confidence")
        tenant_confidence = tenant.get("confidence")
        if (type(source_confidence) not in (int, float)
                or type(tenant_confidence) not in (int, float)
                or not math.isfinite(source_confidence) or not math.isfinite(tenant_confidence)
                or source_confidence < 0.90 or tenant_confidence < 0.90):
            return None
        validation = source.get("last_validation")
        if not isinstance(validation, str):
            return None
        checked_at = datetime.fromisoformat(validation.replace("Z", "+00:00"))
        if checked_at.tzinfo is None or checked_at.utcoffset() is None:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    evidence = tenant.get("evidence")
    if (not isinstance(evidence, list)
            or not any(isinstance(item, str) and item.strip() for item in evidence)):
        return None
    # A provider string identifies ATS only if the shared resolver recognizes it.
    # This is a display fact, independent of source enablement or collection rights.
    from services.company_discovery.resolution import candidate_ats_provider
    provider = tenant.get("provider")
    return provider if candidate_ats_provider({"ats_provider": provider}) == provider else None


def _confidence(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("COMPANY_SOURCE_CONFIDENCE_INVALID")
    return float(value)


def _url(value, name, *, required=False):
    raw = str(value or "").strip()
    if not raw:
        if required:
            raise ValueError(f"COMPANY_SOURCE_{name}_REQUIRED")
        return None
    try:
        parsed = urlsplit(raw)
        valid = (parsed.scheme.casefold() in {"http", "https"} and bool(parsed.hostname)
                 and parsed.username is None and parsed.password is None and len(raw) <= 2000)
        port = parsed.port
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(f"COMPANY_SOURCE_{name}_INVALID")
    scheme = parsed.scheme.casefold()
    hostname = parsed.hostname.casefold().rstrip(".")
    if ":" in hostname:  # IPv6 literals require brackets in the authority.
        hostname = f"[{hostname}]"
    if port is not None and not ((scheme == "http" and port == 80)
                                 or (scheme == "https" and port == 443)):
        hostname = f"{hostname}:{port}"
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urlunsplit((scheme, hostname, path, parsed.query, ""))


def register_ats_tenant(store, company_id, *, provider, tenant_identifier,
                        organization_identifier="", board_identifier="", confidence=0.45,
                        evidence=()):
    """Persist a provider tenant with evidence and monotonic confidence."""
    company_id = _token(company_id, "COMPANY_ID", 128)
    provider = _token(provider, "PROVIDER", 32, fold=True)
    tenant = _token(tenant_identifier, "TENANT", 128)
    organization = _token(organization_identifier, "ORGANIZATION", 128, required=False)
    board = _token(board_identifier, "BOARD", 128, required=False)
    confidence = _confidence(confidence)
    if not isinstance(evidence, (list, tuple)) or any(not isinstance(item, str) for item in evidence):
        raise ValueError("COMPANY_SOURCE_EVIDENCE_INVALID")
    evidence = list(dict.fromkeys(item.strip()[:1000] for item in evidence if item.strip()))[:50]
    timestamp = now()
    tenant_id = identity(company_id, provider, tenant, organization, board)
    context = store.engine.begin() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        if connection.execute(select(m.companies.c.id).where(m.companies.c.id == company_id)).first() is None:
            raise ValueError("COMPANY_SOURCE_COMPANY_NOT_FOUND")
        existing = connection.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.company_id == company_id,
            m.company_ats_tenants.c.provider == provider,
            m.company_ats_tenants.c.tenant_identifier == tenant,
            m.company_ats_tenants.c.organization_identifier == organization,
            m.company_ats_tenants.c.board_identifier == board,
        )).mappings().one_or_none()
        if existing:
            merged_evidence = list(dict.fromkeys([*existing["evidence"], *evidence]))[:50]
            connection.execute(update(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == existing["id"]
            ).values(confidence=max(float(existing["confidence"]), confidence),
                     evidence=merged_evidence, last_seen_at=timestamp))
            return dict(connection.execute(select(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == existing["id"]
            )).mappings().one())
        upsert(connection, m.company_ats_tenants, {
            "id": tenant_id, "company_id": company_id, "provider": provider,
            "tenant_identifier": tenant, "organization_identifier": organization,
            "board_identifier": board, "confidence": confidence, "evidence": evidence,
            "first_seen_at": timestamp, "last_seen_at": timestamp,
        })
        return dict(connection.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.id == tenant_id
        )).mappings().one())


def upsert_company_job_source(store, *, company_id, provider, tenant_identifier,
                              career_url=None, search_url=None, feed_url=None, public_api_url=None,
                              collection_strategy="UNKNOWN", confidence=0.45, enabled=True,
                              priority="NORMAL", discovered_automatically=False, ats_tenant_id=None,
                              last_validation=None, last_success=_UNSET, profile_id=None,
                              preserve_controls=False):
    """Refresh source facts; collectors can preserve choices under the row lock."""
    company_id = _token(company_id, "COMPANY_ID", 128)
    provider = _token(provider, "PROVIDER", 32, fold=True)
    tenant = _token(tenant_identifier, "TENANT", 128)
    career_url = _url(career_url, "CAREER_URL")
    search_url = _url(search_url, "SEARCH_URL")
    feed_url = _url(feed_url, "FEED_URL")
    public_api_url = _url(public_api_url, "PUBLIC_API_URL")
    endpoint = public_api_url or feed_url or search_url or career_url
    if endpoint is None:
        raise ValueError("COMPANY_SOURCE_ENDPOINT_REQUIRED")
    strategy = _token(collection_strategy, "COLLECTION_STRATEGY", 32, fold=True).upper()
    if strategy not in _COLLECTION_STRATEGIES:
        raise ValueError("COMPANY_SOURCE_COLLECTION_STRATEGY_INVALID")
    confidence = _confidence(confidence)
    if (type(enabled) is not bool or type(discovered_automatically) is not bool
            or type(preserve_controls) is not bool):
        raise ValueError("COMPANY_SOURCE_BOOLEAN_INVALID")
    priority = _token(priority, "PRIORITY", 32, fold=True).upper()
    if priority not in _PRIORITIES:
        raise ValueError("COMPANY_SOURCE_PRIORITY_INVALID")
    last_validation = _token(last_validation, "LAST_VALIDATION", 64, required=False) or None
    if last_success is not _UNSET:
        last_success = _token(last_success, "LAST_SUCCESS", 64, required=False) or None
    ats_tenant_id = _token(ats_tenant_id, "ATS_TENANT_ID", 128, required=False) or None
    # The portal URL is part of the deterministic identity, so multiple portals
    # for one company/ATS tenant remain distinct durable sources.
    context = store.engine.begin() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        if preserve_controls and isinstance(store, Store) and connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Serialize source writes against reviewed-domain owner scans. Acquire
        # all URL host suffixes before reading or changing any portal row.
        lock_company_source_hosts(connection, (endpoint, career_url, search_url, feed_url, public_api_url))
        if connection.execute(select(m.companies.c.id).where(m.companies.c.id == company_id)).first() is None:
            raise ValueError("COMPANY_SOURCE_COMPANY_NOT_FOUND")
        if ats_tenant_id:
            tenant_row = connection.execute(select(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == ats_tenant_id
            )).mappings().one_or_none()
            if (tenant_row is None or tenant_row["company_id"] != company_id
                    or tenant_row["provider"] != provider or tenant_row["tenant_identifier"] != tenant):
                raise ValueError("COMPANY_SOURCE_ATS_TENANT_MISMATCH")
        # A pre-migration source has no portal URL. Reuse one legacy record for
        # its first validation so schema expansion does not duplicate it; later
        # portals receive distinct identities based on their visible URL.
        legacy = None
        if career_url is None:
            # A legacy row has no portal identity. Reuse it only when the new
            # source also lacks a career URL and its endpoint matches exactly;
            # otherwise retain it and create a distinct portal record.
            legacy = connection.execute(select(m.company_sources.c.id).where(
                m.company_sources.c.company_id == company_id,
                m.company_sources.c.provider == provider,
                m.company_sources.c.tenant == tenant,
                m.company_sources.c.career_url.is_(None),
                m.company_sources.c.endpoint == endpoint,
            ).order_by(m.company_sources.c.id).limit(1)).first()
        source_id = legacy.id if legacy else identity(company_id, provider, tenant, career_url or endpoint)
        existing = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id
        ).with_for_update()).mappings().one_or_none()
        origin = "AUTO_DISCOVERED" if discovered_automatically else "USER_WATCHED"
        if existing:
            if last_success is _UNSET:
                last_success = existing["last_success"]
            if discovered_automatically and existing["origin"] == "USER_WATCHED":
                # Automated rediscovery refreshes source facts but cannot silently
                # erase a user's watch preference or reprioritize that source.
                origin = "USER_WATCHED"
                priority = existing["priority"]
            if discovered_automatically:
                enabled = existing["enabled"]
                if existing["priority"] == "USER_PINNED":
                    priority = "USER_PINNED"
            if preserve_controls:
                # A collection refresh owns source facts, not user controls.
                # Read them only after acquiring the same row lock as setters;
                # a snapshot passed by the caller could predate a user change.
                enabled = existing["enabled"]
                priority = existing["priority"]
                origin = existing["origin"]
                discovered_automatically = existing["discovered_automatically"]
        elif last_success is _UNSET:
            last_success = None
        upsert(connection, m.company_sources, {
            "id": source_id, "company_id": company_id, "provider": provider,
            "tenant": tenant, "endpoint": endpoint,
            "discovered_automatically": discovered_automatically,
            "origin": origin,
            "ats_tenant_id": ats_tenant_id, "career_url": career_url,
            "search_url": search_url, "feed_url": feed_url, "public_api_url": public_api_url,
            "collection_strategy": strategy, "confidence": confidence, "enabled": enabled,
            "priority": priority, "last_validation": last_validation, "last_success": last_success,
        }, replace=True)
        if profile_id:
            record_company_discovered(connection, profile_id, company_id)
            if not existing:
                record_company_source_enrolled(connection, profile_id, company_id, source_id)
        return dict(connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id
        )).mappings().one())


def list_company_job_sources(store, company_id=None):
    """Return durable employer sources, optionally scoped to one company."""
    context = store.engine.connect() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        query = select(m.company_sources).order_by(m.company_sources.c.company_id,
                                                    m.company_sources.c.provider,
                                                    m.company_sources.c.tenant,
                                                    m.company_sources.c.id)
        if company_id:
            query = query.where(m.company_sources.c.company_id == _token(company_id, "COMPANY_ID", 128))
        return [dict(row) for row in connection.execute(query).mappings()]


def list_company_job_sources_page(store, company_id=None, *, limit=40, offset=0):
    """Return a bounded page of durable employer sources with exact total_count."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("COMPANY_SOURCE_PAGE_LIMIT_INVALID")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("COMPANY_SOURCE_PAGE_OFFSET_INVALID")
    normalized_company_id = _token(company_id, "COMPANY_ID", 128) if company_id else None
    context = store.engine.connect() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        count_query = select(func.count()).select_from(m.company_sources)
        query = select(m.company_sources).order_by(
            m.company_sources.c.company_id,
            m.company_sources.c.provider,
            m.company_sources.c.tenant,
            m.company_sources.c.id,
        )
        if normalized_company_id is not None:
            count_query = count_query.where(m.company_sources.c.company_id == normalized_company_id)
            query = query.where(m.company_sources.c.company_id == normalized_company_id)
        total_count = int(connection.execute(count_query).scalar_one())
        rows = [dict(row) for row in connection.execute(query.limit(limit).offset(offset)).mappings()]
        return {"company_sources": rows, "total_count": total_count}


def list_company_catalog(store, *, query="", limit=100, offset=0):
    """List persisted companies independently of whether they have a source."""
    context = store.engine.connect() if isinstance(store, Store) else nullcontext(store)
    statement = select(
        m.companies.c.id,
        m.companies.c.name,
        func.count(m.company_sources.c.id).label("source_count"),
    ).select_from(m.companies.outerjoin(
        m.company_sources, m.company_sources.c.company_id == m.companies.c.id,
    )).group_by(m.companies.c.id, m.companies.c.name)
    term = str(query or "").strip()
    if term:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        statement = statement.where(m.companies.c.name.ilike(f"%{escaped}%", escape="\\"))
    statement = statement.order_by(func.lower(m.companies.c.name), m.companies.c.id) \
        .limit(limit).offset(offset)
    with context as connection:
        return [dict(row) for row in connection.execute(statement).mappings()]


def _record_enrolled_profile_setting_changes(store, connection, source_id):
    enrolled_rows = connection.execute(select(
        m.audit.c.entity_id, m.audit.c.payload
    ).where(m.audit.c.action == "COMPANY_SOURCE_ENROLLED")).mappings()
    profile_ids = {
        row["entity_id"] for row in enrolled_rows
        if row["entity_id"] and isinstance(row["payload"], dict)
        and row["payload"].get("company_source_id") == source_id
    }
    for profile_id in profile_ids:
        store._audit(connection, profile_id, "SETTING_CHANGED", {})


def set_company_source_watch(store, source_id, *, watched):
    """Explicitly set source watch state; auto refreshes preserve watched priority."""
    source_id = _token(source_id, "SOURCE_ID", 128)
    if type(watched) is not bool:
        raise ValueError("COMPANY_SOURCE_WATCH_INVALID")
    context = store.engine.begin() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        if connection.dialect.name == "sqlite" and isinstance(store, Store):
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id
        ).with_for_update()).mappings().one_or_none()
        if current is None:
            raise ValueError("COMPANY_SOURCE_NOT_FOUND")
        origin = ("USER_WATCHED" if watched or not current["discovered_automatically"]
                  else "AUTO_DISCOVERED")
        if current["origin"] != origin:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source_id
            ).values(origin=origin))
            _record_enrolled_profile_setting_changes(store, connection, source_id)
        return dict(connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id
        )).mappings().one())


def link_company_parent(store, parent_company_id, child_company_id, relationship_type):
    """Record a hierarchy edge without merging either company identity."""
    parent_id = _token(parent_company_id, "PARENT_COMPANY_ID", 128)
    child_id = _token(child_company_id, "CHILD_COMPANY_ID", 128)
    relationship = _token(relationship_type, "RELATIONSHIP_TYPE", 32, fold=True).upper()
    if parent_id == child_id or not re.fullmatch(r"[A-Z][A-Z0-9_]*", relationship):
        raise ValueError("COMPANY_PARENT_RELATIONSHIP_INVALID")
    context = store.engine.begin() if isinstance(store, Store) else nullcontext(store)
    with context as connection:
        if connection.dialect.name == "postgresql":
            # Serialize hierarchy writes so concurrent requests cannot each
            # validate against a stale ancestor chain and jointly form a cycle.
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(718349201)")
        elif connection.dialect.name == "sqlite" and isinstance(store, Store):
            # BEGIN IMMEDIATE reserves SQLite's single writer before reading
            # the parent chain; this connection has not issued SQL yet.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        existing = set(connection.execute(select(m.companies.c.id).where(
            m.companies.c.id.in_([parent_id, child_id])
        )).scalars())
        if existing != {parent_id, child_id}:
            raise ValueError("COMPANY_PARENT_COMPANY_NOT_FOUND")
        current = parent_id
        visited = set()
        while current is not None:
            if current == child_id or current in visited:
                raise ValueError("COMPANY_PARENT_RELATIONSHIP_INVALID")
            visited.add(current)
            current = connection.execute(select(m.companies.c.parent_company_id).where(
                m.companies.c.id == current
            )).scalar_one_or_none()
        connection.execute(update(m.companies).where(m.companies.c.id == child_id).values(
            parent_company_id=parent_id, relationship_type=relationship,
        ))
        return {"parent_company_id": parent_id, "child_company_id": child_id,
                "relationship_type": relationship}


def _set_source_control(store, source_id, column, value, action):
    """Set an explicit user choice once, preserving unrelated source fields."""
    source_id = _token(source_id, "SOURCE_ID", 128)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id).with_for_update()).mappings().one_or_none()
        if current is None:
            raise ValueError("COMPANY_SOURCE_NOT_FOUND")
        if current[column] != value:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == source_id).values(**{column: value}))
            store._audit(connection, source_id, action, {
                "company_source_id": source_id, "previous": current[column], "value": value,
            })
            _record_enrolled_profile_setting_changes(store, connection, source_id)
            if column == 'enabled':
                connection.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.source_id == source_id)
                    .values(revision=m.company_source_monitoring.c.revision+1, status='IDLE' if value else 'BLOCKED',
                            next_due=now(), last_error=None if value else 'MONITOR_SOURCE_DISABLED', updated_at=now()))
        return dict(connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id)).mappings().one())


def set_company_source_pin(store, source_id, *, pinned):
    if type(pinned) is not bool:
        raise ValueError("COMPANY_SOURCE_PIN_INVALID")
    return _set_source_control(store, source_id, "priority", "USER_PINNED" if pinned else "NORMAL",
                               "COMPANY_SOURCE_PIN_CHANGED")


def set_company_source_enabled(store, source_id, *, enabled):
    if type(enabled) is not bool:
        raise ValueError("COMPANY_SOURCE_ENABLED_INVALID")
    return _set_source_control(store, source_id, "enabled", enabled, "COMPANY_SOURCE_ENABLED_CHANGED")


def _view_url(value):
    """No network access. Exclude user-info, query strings and fragments from view evidence."""
    try:
        parsed = urlsplit(str(value or "")[:2000])
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
        parsed.port
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", ""))
    except ValueError:
        return None


def _view_web_search_origin(value):
    """Accept only the compact, canonical selected-site origin shape."""
    if type(value) is not dict or set(value) != {"kind", "site"} or value.get("kind") != "WEB_SEARCH":
        return None
    site = value.get("site")
    if type(site) is not str:
        return None
    try:
        parsed = urlsplit(site)
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                or not parsed.hostname):
            return None
        host = parsed.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
        from services.company_discovery.domains import normalize_domain
        if site != f"https://{host}" or not normalize_domain(host):
            return None
        return {"kind": "WEB_SEARCH", "site": f"https://{host}"}
    except (UnicodeError, ValueError):
        return None


def _view_event(row):
    payload = row["payload"] if isinstance(row["payload"], dict) else {}
    fields = ("company_source_id", "discovery_method", "provider", "tenant", "collection_strategy",
              "strategy", "jobs_enumerated", "jobs_imported", "matched_jobs", "evaluated_profile_count", "resolution_confidence", "status", "error_code")
    details = {}
    for key in fields:
        value = payload.get(key)
        if isinstance(value, str):
            details[key] = value[:250]
        elif type(value) in (int, float) and math.isfinite(value):
            details[key] = value
    for key in ("endpoint", "careers_url", "homepage_url"):
        if value := _view_url(payload.get(key)):
            details[key] = value
    if "feed_declaration" in payload:
        declaration = _view_feed_declaration(payload.get("feed_declaration"))
        if declaration is not None:
            details["feed_declaration"] = declaration
    return {"id": row["id"], "action": row["action"], "timestamp": row["timestamp"], "details": details}


def _view_feed_declaration(value):
    """Project one validated documented-feed receipt without raw payloads."""
    if type(value) is not dict:
        return None
    from services.company_discovery.endpoints import (
        _external_documentation_url_reason,
    )
    from services.company_discovery.monitoring import (
        _valid_feed_declaration_receipt,
    )
    if not _valid_feed_declaration_receipt(value):
        return None
    # Legacy receipts predate independent external documentation provenance
    # and use a different key set. Keep them in the audit ledger and omit them
    # from this readback projection so every serialized receipt validates under
    # the current external-documentation contract.
    if "external_documentation_verified" not in value:
        return None
    verification = value.get("verification")
    if type(verification) is not dict:
        return None

    def documentation_url(item):
        if (not isinstance(item, str)
                or _external_documentation_url_reason(item) is not None):
            return None
        return _view_url(item)

    declaration = {
        "page_url": _view_url(value.get("page_url")),
        "media_type": value.get("media_type"),
        "basis": value.get("basis"),
        "endpoint_documentation_verified": value.get(
            "endpoint_documentation_verified"),
        "same_origin_declaration_verified": value.get(
            "same_origin_declaration_verified",
            value.get("endpoint_documentation_verified")),
        "external_documentation_verified": bool(
            value.get("external_documentation_verified", False)),
        "external_documentation_url": documentation_url(
            value.get("external_documentation_url")),
        "verification": {
            "status": verification.get("status"),
            "basis": verification.get("basis"),
            "precedence_tier": verification.get("precedence_tier"),
            "precedence_order": verification.get("precedence_order"),
            "observed_media_type": verification.get("observed_media_type"),
            "reasons": list(verification.get("reasons") or ()),
        },
    }
    if "observed_format" in verification:
        declaration["verification"]["observed_format"] = verification.get(
            "observed_format")
    if declaration["external_documentation_verified"]:
        declaration["verification"]["external_documentation_url"] = (
            documentation_url(verification.get("external_documentation_url")))
        declaration["verification"]["external_documentation_basis"] = (
            verification.get("external_documentation_basis"))
        chain = verification.get("external_documentation_redirect_chain")
        if isinstance(chain, list):
            declaration["verification"][
                "external_documentation_redirect_chain"] = [
                    documentation_url(item) for item in chain
                ]
    return declaration


def _project_discovered_origins(connection, event_contexts, profile_id):
    """Project origins with fixed-size set-based reads and fail-closed lineage.

    Existing source history is bounded to 20 events per source by the view
    projection. This function further caps every lineage query to 64 contexts;
    all reads derived from those contexts (including each IN set and audit OR
    expression) therefore remain below SQLite's conservative 999-bind limit.
    Duplicate request/operation event bindings are rejected across batch
    boundaries before processing, so batching cannot turn ambiguous evidence
    into a positive result.
    """
    if not profile_id or not event_contexts:
        return {}
    eligible = []
    pair_counts = {}
    for event, source_row, associated in event_contexts:
        payload = event["payload"] if isinstance(event["payload"], dict) else {}
        request_id, operation_id = payload.get("discovery_request_id"), payload.get("discovery_operation_id")
        if (associated and event["action"] == "COMPANY_SOURCE_DISCOVERED"
                and event["entity_id"] == source_row["company_id"]
                and payload.get("company_source_id") == source_row["id"]
                and isinstance(request_id, str) and request_id
                and isinstance(operation_id, str) and operation_id):
            eligible.append((event, source_row, associated, request_id, operation_id))
            pair = (request_id, operation_id)
            pair_counts[pair] = pair_counts.get(pair, 0) + 1
    eligible = [item for item in eligible if pair_counts[(item[3], item[4])] == 1]
    eligible.sort(key=lambda item: (item[1]["id"], item[0]["id"]))
    results = {}
    for offset in range(0, len(eligible), _ORIGIN_CONTEXT_BATCH_SIZE):
        batch = eligible[offset:offset + _ORIGIN_CONTEXT_BATCH_SIZE]
        results.update(_project_discovered_origins_batch(connection, batch, profile_id))
    return results


def _project_discovered_origins_batch(connection, event_contexts, profile_id):
    """Batch exact lineage reads for at most 64 already-scoped events.

    Audit reads are constrained to exact request, operation, and revision
    tuples. The caller rejects duplicate event bindings across the full list.
    """
    if not profile_id or not event_contexts:
        return {}
    from services.company_discovery.aggregator_bootstrap import canonical_digest, normalized_projection
    from services.company_discovery.requests import AGGREGATOR_BOOTSTRAP_PENDING

    contexts = []
    for event, source_row, associated, request_id, operation_id in event_contexts:
        payload = event["payload"] if isinstance(event["payload"], dict) else {}
        if (associated and event["action"] == "COMPANY_SOURCE_DISCOVERED"
                and event["entity_id"] == source_row["company_id"]
                and payload.get("company_source_id") == source_row["id"]
                and isinstance(request_id, str) and request_id
                and isinstance(operation_id, str) and operation_id):
            contexts.append((event, source_row, request_id, operation_id))
    if not contexts:
        return {}

    request_ids = {item[2] for item in contexts}
    operation_ids = {item[3] for item in contexts}
    requests = {row["id"]: row for row in connection.execute(select(
        m.company_discovery_requests).where(m.company_discovery_requests.c.id.in_(request_ids))).mappings()}
    operations = {row["id"]: row for row in connection.execute(select(
        m.operations).where(m.operations.c.id.in_(operation_ids))).mappings()}
    valid_contexts = []
    pair_context_counts = {}
    for event, source_row, request_id, operation_id in contexts:
        request, operation = requests.get(request_id), operations.get(operation_id)
        params = (operation or {}).get("params") or {}
        revision = params.get("discovery_request_revision") if isinstance(params, dict) else None
        request_profile_version = (request or {}).get("profile_version")
        operation_profile_version = params.get("profile_version") if isinstance(params, dict) else None
        if (request is None or request["company_id"] != source_row["company_id"]
                or request.get("profile_id") != profile_id
                or not isinstance(request_profile_version, str) or not request_profile_version
                or not isinstance(params, dict) or type(revision) is not int
                or operation is None or operation["kind"] != "COMPANY_DISCOVER"
                or operation["entity_id"] != source_row["company_id"]
                or params.get("discovery_request_id") != request_id
                or params.get("profile_id") != profile_id
                or not isinstance(operation_profile_version, str) or not operation_profile_version
                or operation_profile_version != request_profile_version):
            continue
        pair = (request_id, operation_id, revision)
        pair_context_counts[pair] = pair_context_counts.get(pair, 0) + 1
        valid_contexts.append((event, source_row, pair))
    if not valid_contexts:
        return {}
    pairs = list(pair_context_counts)
    pair_terms = [and_(m.audit.c.entity_id == request_id,
        m.audit.c.payload["operation_id"].as_string() == operation_id,
        m.audit.c.payload["authorization"].as_string().in_(
            (AGGREGATOR_BOOTSTRAP_PENDING, "USER_CONFIRMED_DOMAIN")),
        cast(m.audit.c.payload["new_revision"].as_string(), String) == str(revision))
        for request_id, operation_id, revision in pairs]
    authorized = connection.execute(select(m.audit).where(
        m.audit.c.action == "COMPANY_DISCOVERY_REQUEST_AUTHORIZED",
        or_(*pair_terms)).limit(len(pairs) + 1)).mappings().all()
    verified_terms = [and_(m.audit.c.entity_id == request_id,
        cast(m.audit.c.payload["revision"].as_string(), String) == str(revision))
        for request_id, _, revision in pairs]
    verified = connection.execute(select(m.audit).where(
        m.audit.c.action == "COMPANY_DISCOVERY_AGGREGATOR_BOOTSTRAP_VERIFIED",
        or_(*verified_terms)).limit(len(pairs) + 1)).mappings().all()
    # The explicit limit prevents corrupt duplicate ledgers from turning this
    # endpoint into an unbounded audit scan. Any overflow is ambiguous evidence.
    if len(authorized) > len(pairs) or len(verified) > len(pairs):
        return {}
    authorized_by_pair, verified_by_pair, authorization_by_pair = {}, {}, {}
    # SQL JSON scalar accessors differ across dialects (some extractors coerce
    # JSON values to text). Revalidate the exact persisted JSON types in Python
    # before using any receipt field as a dictionary key or candidate ID.
    request_revision_operations = {}
    for request_id, operation_id, revision in pairs:
        request_revision_operations.setdefault((request_id, revision), set()).add(operation_id)
    for row in authorized:
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        operation_id, revision = payload.get("operation_id"), payload.get("new_revision")
        authorization = payload.get("authorization")
        if (not isinstance(row["entity_id"], str) or not isinstance(operation_id, str)
                or type(revision) is not int
                or authorization not in (AGGREGATOR_BOOTSTRAP_PENDING, "USER_CONFIRMED_DOMAIN")):
            return {}
        pair = (row["entity_id"], operation_id, revision)
        if pair not in pair_context_counts:
            return {}
        authorized_by_pair[pair] = authorized_by_pair.get(pair, 0) + 1
        if pair in authorization_by_pair and authorization_by_pair[pair] != authorization:
            # Mixed authorizations for one exact request/operation/revision are
            # ambiguous and must never be turned into a positive attribution.
            return {}
        authorization_by_pair[pair] = authorization
    for row in verified:
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        revision, candidate_id = payload.get("revision"), payload.get("candidate_id")
        if (not isinstance(row["entity_id"], str) or type(revision) is not int
                or not isinstance(candidate_id, str) or not candidate_id):
            return {}
        pair = (row["entity_id"], None, revision)
        if (row["entity_id"], revision) not in request_revision_operations:
            return {}
        # Count every matching verifier row, even malformed candidate IDs. A
        # malformed or duplicate receipt must make this request/revision
        # ambiguous instead of leaving a valid sibling receipt usable.
        verified_by_pair[pair] = verified_by_pair.get(pair, 0) + 1
    # Only retain a receipt after its entire request/operation/revision context
    # has exactly one source event, authorization receipt, and verifier receipt.
    # This prevents a duplicated receipt for one request from borrowing a
    # candidate fetched for a different qualifying request in the same batch.
    verified_candidates = {}
    for row in verified:
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        revision, candidate_id = payload.get("revision"), payload.get("candidate_id")
        if (not isinstance(row["entity_id"], str) or type(revision) is not int
                or not isinstance(candidate_id, str) or not candidate_id):
            continue
        matching_operations = request_revision_operations.get((row["entity_id"], revision), set())
        if len(matching_operations) == 1 and verified_by_pair.get((row["entity_id"], None, revision)) == 1:
            operation_id = next(iter(matching_operations))
            pair = (row["entity_id"], operation_id, revision)
            if (pair_context_counts.get(pair) == 1 and authorized_by_pair.get(pair) == 1
                    and authorization_by_pair.get(pair) == AGGREGATOR_BOOTSTRAP_PENDING
                    and pair not in verified_candidates):
                verified_candidates[pair] = payload
    # A reviewed enrollment keeps the exact triggering request/operation in its
    # source audit. It has no aggregator verifier receipt, so accept it only
    # when the whole request/operation/revision pair is unique and carries the
    # matching reviewed authorization and no stray verifier row.
    reviewed_candidates = {}
    for pair, authorization in authorization_by_pair.items():
        if authorization != "USER_CONFIRMED_DOMAIN":
            continue
        request_id, operation_id, revision = pair
        request = requests.get(request_id)
        if (request is None or request.get("authorization") != "USER_CONFIRMED_DOMAIN"
                or pair_context_counts.get(pair) != 1 or authorized_by_pair.get(pair) != 1
                or verified_by_pair.get((request_id, None, revision)) is not None):
            continue
        candidate_id = request.get("candidate_id")
        if isinstance(candidate_id, str) and candidate_id:
            reviewed_candidates[pair] = candidate_id
    candidate_ids = set()
    for pair, payload in verified_candidates.items():
        candidate_id = payload.get("candidate_id") if isinstance(payload, dict) else None
        if isinstance(candidate_id, str) and candidate_id:
            candidate_ids.add(candidate_id)
    candidate_ids.update(reviewed_candidates.values())
    if not candidate_ids:
        return {}

    candidate_rows = connection.execute(select(
        m.posting_value_candidates, m.postings.c.source.label("posting_source"),
        m.postings.c.source_url, m.jobs.c.company_id.label("posting_company_id"),
    ).select_from(m.posting_value_candidates).join(m.postings,
        m.postings.c.id == m.posting_value_candidates.c.posting_id).join(m.jobs,
        m.jobs.c.id == m.postings.c.job_id).where(
            m.posting_value_candidates.c.id.in_(candidate_ids))).mappings().all()
    candidates = {row["id"]: row for row in candidate_rows}
    source_ids = {row["company_source_id"] for row in candidate_rows}
    sources = {row["id"]: row for row in connection.execute(select(m.company_sources).where(
        m.company_sources.c.id.in_(source_ids))).mappings()} if source_ids else {}
    snapshot_ids = {row["posting_snapshot_id"] for row in candidate_rows}
    snapshots = {row["id"]: row["raw"] for row in connection.execute(select(
        m.posting_snapshots.c.id, m.posting_snapshots.c.raw).where(
            m.posting_snapshots.c.id.in_(snapshot_ids))).mappings()} if snapshot_ids else {}

    # Validate lineage and hashes per candidate. Malformed historical JSON is
    # treated as unknown rather than escaping into the API error boundary.
    valid_candidate_payloads = {}
    candidate_id_by_pair = {}
    for pair in verified_candidates:
        receipt = verified_candidates.get(pair)
        if not isinstance(receipt, dict):
            continue
        candidate_id = receipt.get("candidate_id")
        if not isinstance(candidate_id, str) or not candidate_id:
            continue
        candidate = candidates.get(candidate_id)
        if candidate is None or candidate["posting_company_id"] != requests[pair[0]]["company_id"]:
            continue
        source = sources.get(candidate["company_source_id"])
        if source is None or source["company_id"] != candidate["posting_company_id"]:
            continue
        persisted_normalized = candidate["normalized"]
        normalized = (dict(persisted_normalized, application_url=candidate["application_url"])
            if isinstance(persisted_normalized, dict) else None)
        attributes = normalized.get("attributes") if isinstance(normalized, dict) else None
        if not isinstance(attributes, dict):
            continue
        provider, tenant = attributes.get("provider"), attributes.get("tenant")
        if not isinstance(provider, str) or not isinstance(tenant, str):
            continue
        label = _DISCOVERED_FROM_LABELS.get(provider)
        requisition, native_id = normalized.get("requisition"), attributes.get("native_job_id")
        source_id, source_endpoint = attributes.get("source_id"), attributes.get("source_endpoint")
        if (label is None or source["provider"] != provider or source["tenant"] != tenant
                or tenant != "default" or not isinstance(source_id, str) or not source_id
                or not isinstance(source_endpoint, str) or not source_endpoint
                or not isinstance(requisition, str) or not _PUBLIC_JOB_ID.fullmatch(requisition)
                or type(native_id) not in (str, int) or str(native_id) != requisition
                or candidate["posting_source"] != candidate["source_url"]):
            continue
        source_snapshot = dict(company_id=source["company_id"], provider=provider, tenant=tenant,
            endpoint=source_endpoint, collector_source_id=source_id)
        raw = snapshots.get(candidate["posting_snapshot_id"])
        try:
            # Validate the complete persisted object as finite JSON too; the
            # canonical projection intentionally omits extra provider fields.
            canonical_digest(normalized)
            hashes_match = (all(isinstance(receipt.get(key), str) and _SHA256_HEX.fullmatch(receipt[key])
                    for key in ("source_snapshot_sha256", "source_policy_sha256", "raw_sha256",
                                "normalized_sha256", "receipt_sha256"))
                and canonical_digest(source_snapshot) == receipt["source_snapshot_sha256"]
                and canonical_digest(normalized_projection(normalized)) == receipt["normalized_sha256"]
                and raw is not None and canonical_digest(raw) == receipt["raw_sha256"])
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            hashes_match = False
        if not hashes_match:
            continue
        valid_candidate_payloads[pair] = {"origin_label": label, "job_id": requisition}
        candidate_id_by_pair[pair] = candidate_id

    # Reviewed enrollments have no verifier receipt to hash. Their exact
    # request/operation/revision binding is the proof; the candidate must still
    # belong to the triggering source and expose the same allowlisted public
    # identity. Anything absent or malformed stays unknown.
    for pair, candidate_id in reviewed_candidates.items():
        request = requests.get(pair[0])
        candidate = candidates.get(candidate_id)
        if request is None or candidate is None:
            continue
        if candidate["posting_company_id"] != request["company_id"]:
            continue
        if candidate["company_source_id"] != request["company_source_id"]:
            continue
        source = sources.get(candidate["company_source_id"])
        if source is None or source["company_id"] != candidate["posting_company_id"]:
            continue
        persisted_normalized = candidate["normalized"]
        if not isinstance(persisted_normalized, dict):
            continue
        normalized = dict(persisted_normalized, application_url=candidate["application_url"])
        attributes = normalized.get("attributes")
        if not isinstance(attributes, dict):
            continue
        provider, tenant = attributes.get("provider"), attributes.get("tenant")
        if not isinstance(provider, str) or not isinstance(tenant, str):
            continue
        label = _REVIEWED_ORIGIN_LABELS.get(provider)
        requisition, native_id = normalized.get("requisition"), attributes.get("native_job_id")
        source_id, source_endpoint = attributes.get("source_id"), attributes.get("source_endpoint")
        if (label is None or source["provider"] != provider or source["tenant"] != tenant
                or tenant != "default" or not isinstance(source_id, str) or not source_id
                or not isinstance(source_endpoint, str) or not source_endpoint
                or not isinstance(requisition, str) or not _PUBLIC_JOB_ID.fullmatch(requisition)
                or type(native_id) not in (str, int) or str(native_id) != requisition
                or candidate["posting_source"] != candidate["source_url"]):
            continue
        raw = snapshots.get(candidate["posting_snapshot_id"])
        if raw is None:
            continue
        try:
            canonical_digest(normalized)
            canonical_digest(raw)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
        valid_candidate_payloads[pair] = {"origin_label": label, "job_id": requisition}
        candidate_id_by_pair[pair] = candidate_id

    collector_ids = set()
    for pair, candidate_id in candidate_id_by_pair.items():
        candidate = candidates.get(candidate_id)
        normalized = candidate.get("normalized") if candidate is not None else None
        attributes = normalized.get("attributes") if isinstance(normalized, dict) else None
        source_id = attributes.get("source_id") if isinstance(attributes, dict) else None
        if isinstance(source_id, str) and source_id:
            collector_ids.add(source_id)
    collectors = {row["id"]: row for row in connection.execute(select(m.job_sources).where(
        m.job_sources.c.id.in_(collector_ids))).mappings()} if collector_ids else {}
    valid = {}
    for event, _source_row, pair in valid_contexts:
        if pair_context_counts[pair] != 1:
            continue
        result = valid_candidate_payloads.get(pair)
        if result is None:
            continue
        candidate_id = candidate_id_by_pair.get(pair)
        if not isinstance(candidate_id, str) or not candidate_id:
            continue
        candidate = candidates.get(candidate_id)
        if candidate is None:
            continue
        normalized = candidate.get("normalized")
        attributes = normalized.get("attributes") if isinstance(normalized, dict) else None
        source_id = attributes.get("source_id") if isinstance(attributes, dict) else None
        if not isinstance(source_id, str) or not source_id:
            continue
        collector = collectors.get(source_id)
        source = sources.get(candidate["company_source_id"])
        if (source is not None and collector is not None
                and collector["provider"] == source["provider"]
                and collector["tenant"] == source["tenant"]):
            valid[event["id"]] = result
    return valid


def list_company_source_view(store, profile_id=None, *, company_id=None, connection=None, at=None):
    """Project persisted evidence without fabricating official identity or scheduling."""
    return _list_company_source_view_impl(
        store, profile_id, company_id=company_id, connection=connection, at=at,
    )["company_sources"]


def list_company_source_view_page(store, profile_id=None, *, company_id=None, connection=None, at=None,
                                  limit=40, offset=0):
    """Project a bounded page of company sources with exact total_count."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("COMPANY_SOURCE_PAGE_LIMIT_INVALID")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("COMPANY_SOURCE_PAGE_OFFSET_INVALID")
    return _list_company_source_view_impl(
        store, profile_id, company_id=company_id, connection=connection, at=at,
        limit=limit, offset=offset,
    )


def _company_source_history_page_query(ids, source_entity_ids):
    """Latest-20 history page query using the composite audit action/entity index."""
    source_key = m.audit.c.payload["company_source_id"].as_string()
    action_values = union_all(*[
        select(literal(action, String(64)).label("action"))
        for action in _COMPANY_SOURCE_HISTORY_ACTIONS
    ]).subquery("company_source_history_actions")
    ranked = select(m.audit, source_key.label("source_id"), func.row_number().over(
        partition_by=source_key, order_by=(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).label("rank"))
    # Equality against the small action-values relation lets SQLite plan the
    # existing (action, entity_id, timestamp) index for the page's entity ids.
    ranked = ranked.join(
        action_values, m.audit.c.action == action_values.c.action
    ).where(
        m.audit.c.entity_id.in_(source_entity_ids),
        source_key.in_(ids),
    ).subquery()
    return select(ranked).where(ranked.c.rank <= 20).order_by(
        ranked.c.source_id, ranked.c.rank).limit(len(ids) * 20)


def _list_company_source_view_impl(store, profile_id=None, *, company_id=None, connection=None, at=None,
                                   limit=None, offset=0):
    from services.company_discovery.quality import company_source_quality
    profile = store.profile(profile_id, connection=connection) if profile_id is not None else None
    with store.engine.connect() if connection is None else nullcontext(connection) as c:
        rows_query = select(m.company_sources, m.companies.c.name.label("company_name")) \
            .join(m.companies, m.company_sources.c.company_id == m.companies.c.id)
        if company_id is not None:
            rows_query = rows_query.where(m.company_sources.c.company_id == company_id)
        total_count = None
        if limit is not None:
            count_base = select(func.count()).select_from(
                m.company_sources.join(m.companies, m.company_sources.c.company_id == m.companies.c.id)
            )
            if company_id is not None:
                count_base = count_base.where(m.company_sources.c.company_id == company_id)
            total_count = int(c.execute(count_base).scalar_one())
            ordered_query = rows_query.order_by(m.companies.c.name, m.company_sources.c.id).limit(limit).offset(offset)
        else:
            ordered_query = rows_query.order_by(m.companies.c.name, m.company_sources.c.id)
        rows = list(c.execute(ordered_query).mappings())
        if not rows:
            return {"company_sources": [], "total_count": 0 if total_count is None else total_count}
        ids = [row["id"] for row in rows]
        profile_priorities = {}
        if profile_id is not None:
            profile_priorities = dict(c.execute(select(
                m.company_source_profile_priorities.c.company_source_id,
                m.company_source_profile_priorities.c.priority,
            ).where(
                m.company_source_profile_priorities.c.profile_id == profile_id,
                m.company_source_profile_priorities.c.company_source_id.in_(ids),
            )).all())
        rows_by_id = {row["id"]: row for row in rows}
        company_ids = {row["company_id"] for row in rows}
        profile_company_ids = None
        if profile_id is not None:
            profile_company_ids = set(c.execute(select(
                m.audit.c.payload["company_id"].as_string()).where(
                    m.audit.c.entity_id == profile_id,
                    m.audit.c.action.in_(("COMPANY_DISCOVERED", "COMPANY_SOURCE_ENROLLED")),
                    m.audit.c.payload["company_id"].as_string().in_(company_ids),
                ).distinct()).scalars())
        domains = {}
        for domain in c.execute(select(m.company_domains).where(
                m.company_domains.c.company_id.in_(company_ids), m.company_domains.c.verified.is_(True))
                .order_by(m.company_domains.c.confidence.desc(), m.company_domains.c.domain)).mappings():
            domains.setdefault(domain["company_id"], []).append(dict(domain))
        posting_sources = m.postings.outerjoin(m.posting_value_candidates,
            m.posting_value_candidates.c.posting_id == m.postings.c.id)
        linked = m.company_sources.join(posting_sources, or_(
            m.postings.c.source == ("company-feed:" + m.company_sources.c.id),
            m.posting_value_candidates.c.company_source_id == m.company_sources.c.id)).join(m.jobs,
            (m.jobs.c.id == m.postings.c.job_id) & (m.jobs.c.company_id == m.company_sources.c.company_id))
        count_query = select(m.company_sources.c.id, func.count(func.distinct(m.jobs.c.id))).select_from(linked) \
            .where(m.company_sources.c.id.in_(ids)).group_by(m.company_sources.c.id)
        if company_id is not None:
            count_query = count_query.where(m.company_sources.c.company_id == company_id)
        found = dict(c.execute(count_query).all())
        applications_query = select(
            m.jobs.c.company_id,
            func.count(func.distinct(m.applications.c.id)),
        ).select_from(m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)) \
            .where(m.jobs.c.company_id.in_(company_ids))
        if profile_id is not None:
            applications_query = applications_query.where(m.applications.c.profile_id == profile_id)
        applications = dict(c.execute(applications_query.group_by(m.jobs.c.company_id)).all())
        relevant = {}
        if profile:
            matched = linked.join(m.matches, (m.matches.c.job_id == m.jobs.c.id)
                & (m.matches.c.profile_id == profile_id) & (m.matches.c.profile_version == profile["version"]))
            matched_query = select(m.company_sources.c.id, func.count(func.distinct(m.jobs.c.id))) \
                .select_from(matched).where(
                    m.company_sources.c.id.in_(ids),
                    m.matches.c.score >= _RELEVANT_MATCH_MINIMUM_SCORE,
                ) \
                .group_by(m.company_sources.c.id)
            if company_id is not None:
                matched_query = matched_query.where(m.company_sources.c.company_id == company_id)
            relevant = dict(c.execute(matched_query).all())
        # History actions store either the company id (discovery/feed import)
        # or the source id (monitoring/refresh/migration) as entity_id. Bounding
        # this lookup to the page's companies and sources keeps the audit scan
        # proportional to the page instead of the stored source history.
        source_entity_ids = sorted(set(ids) | company_ids)
        events = {}
        projected_event_rows = []
        origin_contexts = []
        for event in c.execute(_company_source_history_page_query(
                ids, source_entity_ids)).mappings():
            projected = _view_event(event)
            source_row = rows_by_id.get(event["source_id"])
            if source_row is not None:
                associated = bool(profile) and profile_company_ids is not None \
                    and source_row["company_id"] in profile_company_ids
                origin_contexts.append((event, source_row, associated))
            projected_event_rows.append((event["source_id"], event["id"], projected, event))
        origin_by_event = _project_discovered_origins(c, origin_contexts, profile_id)
        for source_id, event_id, projected, event in projected_event_rows:
            source_row = rows_by_id.get(source_id)
            if (event is not None and source_row is not None and profile
                    and source_row["company_id"] in profile_company_ids
                    and event["action"] == "COMPANY_SOURCE_DISCOVERED"
                    and event["entity_id"] == source_row["company_id"]
                    and isinstance(event["payload"], dict)
                    and event["payload"].get("company_source_id") == source_row["id"]):
                search_origin = _view_web_search_origin(event["payload"].get("web_search_origin"))
                if search_origin is not None:
                    projected["details"]["web_search_origin"] = search_origin
            if event_id in origin_by_event:
                projected["details"]["discovered_from"] = origin_by_event[event_id]
            events.setdefault(source_id, []).append(projected)
        tenants = {row["id"]: dict(row) for row in c.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.company_id.in_(company_ids))).mappings()}
        qualities = {row['id']: company_source_quality(c, row, at=at) for row in rows}
        current_availability = m.source_quality_observations.join(
            m.company_sources,
            (m.source_quality_observations.c.company_source_id == m.company_sources.c.id)
            & (m.source_quality_observations.c.source_endpoint == m.company_sources.c.endpoint),
        )
        availability_ranked = select(
            m.source_quality_observations.c.company_source_id,
            m.source_quality_observations.c.available,
            func.row_number().over(
                partition_by=m.source_quality_observations.c.company_source_id,
                order_by=(m.source_quality_observations.c.observed_at.desc(),
                          m.source_quality_observations.c.id.desc()),
            ).label("rank"),
        ).select_from(current_availability).where(
            m.company_sources.c.id.in_(ids),
            m.source_quality_observations.c.available.is_not(None),
        ).subquery()
        latest_availability = dict(c.execute(select(
            availability_ranked.c.company_source_id,
            availability_ranked.c.available,
        ).where(availability_ranked.c.rank == 1).limit(len(ids))).all())
        from services.company_discovery.monitoring import _validate, _profiles, source_version, supported_source
        from services.company_discovery.public_client import PublicFetchError
        monitors = {row['source_id']: dict(row) for row in c.execute(select(m.company_source_monitoring).where(
            m.company_source_monitoring.c.source_id.in_(ids))).mappings()}
        operation_ids = {monitor[key] for monitor in monitors.values()
                         for key in ('operation_id', 'rediscovery_operation_id') if monitor.get(key)}
        operation_states = dict(c.execute(select(m.operations.c.id, m.operations.c.state).where(
            m.operations.c.id.in_(operation_ids))).all()) if operation_ids else {}
        for monitor in monitors.values():
            monitor['operation_state'] = operation_states.get(monitor.get('operation_id'))
            monitor['rediscovery_operation_state'] = operation_states.get(monitor.get('rediscovery_operation_id'))
            monitor['operation_active'] = monitor['operation_state'] in {'QUEUED', 'RUNNING'}
            monitor['rediscovery_active'] = monitor['rediscovery_operation_state'] in {'QUEUED', 'RUNNING'}
        from services.company_discovery.source_learning import source_schedule_learning
        scheduled_profiles = _profiles(c)
        # Shared scheduling may incorporate more than one career profile.
        # Expose the explanation only to its sole contributing profile.
        learning = {}
        if profile and scheduled_profiles == [profile_id]:
            learning = source_schedule_learning(
                c, {key: monitor['poll_interval'] for key, monitor in monitors.items()
                    if monitor['enabled'] and monitor['status'] in {'IDLE', 'HEALTHY'}},
                [profile_id], at=at,
            )
        from services.company_discovery.ats_enrollment import collector_view
        collectors = {row['id']: collector_view(store, c, row) for row in rows}
        collector_ids = {row['collector_source_id'] for row in rows if row['collector_source_id']}
        collector_sources = {row['id']: dict(row) for row in c.execute(select(m.job_sources).where(
            m.job_sources.c.id.in_(collector_ids))).mappings()} if collector_ids else {}
        def valid_count(value):
            return value if type(value) is int and value >= 0 else None

        for source in rows:
            monitor = monitors.get(source['id'])
            if monitor:
                has_completed = (
                    isinstance(monitor.get('completed_operation_id'), str)
                    and bool(monitor['completed_operation_id'])
                )
                monitor['duration_ms'] = (
                    valid_duration_ms(monitor.get('last_collection_duration_ms'))
                    if has_completed else None
                )
                monitor['new_postings'] = (
                    valid_count(monitor.get('last_collection_new_postings'))
                    if has_completed else None
                )
                monitor['duplicates'] = (
                    valid_count(monitor.get('last_collection_duplicates'))
                    if has_completed else None
                )
                try:
                    _validate(c, source, monitor)
                except (ValueError, PublicFetchError) as failure:
                    monitor.update(status='BLOCKED', last_error=str(failure), next_due=None)
                if monitor['status'] == 'SCHEDULED' and monitor['operation_id']:
                    monitor['status'] = monitor['operation_state'] or monitor['status']
                if not scheduled_profiles or monitor['status'] in {'BLOCKED','REDISCOVERY_REQUIRED','QUEUED','RUNNING'}:
                    monitor['next_due'] = None
                elif source['id'] in learning:
                    monitor['schedule_learning'] = learning[source['id']]
    result = []
    for row in rows:
        verified = domains.get(row["company_id"], [])
        # Equal-confidence distinct verified domains remain visible as ambiguity.
        domain = verified[0] if verified and (len(verified) == 1 or verified[0]["confidence"] > verified[1]["confidence"]) else None
        tenant = tenants.get(row["ats_tenant_id"], {})
        ats_provider = _recorded_ats_provider(row, tenant)
        confidence = row["confidence"]
        valid_confidence = type(confidence) in (int, float) and math.isfinite(confidence) and 0 <= confidence <= 1
        quality = qualities[row['id']]
        review = (not valid_confidence or confidence < 0.75
                  or latest_availability.get(row['id']) is False)
        result.append({
            "id": row["id"], "company_id": row["company_id"], "company_name": row["company_name"],
            "profile_id": profile_id,
            "profile_company_associated": profile_company_ids is None or row["company_id"] in profile_company_ids,
            "official_domain": domain["domain"] if domain else None,
            "career_url": _view_url(row["career_url"]), "provider": row["provider"], "tenant": row["tenant"],
            "ats_provider": ats_provider,
            "collection_strategy": row["collection_strategy"], "confidence": confidence if valid_confidence else None,
            "capabilities": company_source_capabilities(
                row, collector_sources.get(row['collector_source_id'])).as_dict(),
            "priority": (
                profile_priorities.get(row["id"], "NORMAL")
                if profile_id is not None and row["discovered_automatically"]
                and row["priority"] != "USER_PINNED" else row["priority"]
            ), "enabled": row["enabled"], "origin": row["origin"],
            "discovered_automatically": row["discovered_automatically"],
            "status": "COMPANY_SOURCE_REVIEW_REQUIRED" if review else ("ENABLED" if row["enabled"] else "DISABLED"),
            "jobs_found": found.get(row["id"], 0), "relevant_jobs": relevant.get(row["id"], 0),
            "applications": applications.get(row["company_id"], 0),
            "last_checked": row["last_validation"], "last_success": row["last_success"],
            "next_check": monitors.get(row['id'], {}).get('next_due'),
            "collector": collectors[row['id']],
            "source_version": source_version(row), "monitoring_supported": supported_source(row),
            "monitoring": {key: value for key, value in monitors.get(row['id'], {}).items()
                if key in {'request_timeout','rate_limit','concurrency','jitter_seconds','revision','enabled','poll_interval','status','failure_count','last_attempt','next_due','last_error',
                           'operation_id','rediscovery_operation_id','operation_state','rediscovery_operation_state',
                           'operation_active','rediscovery_active','authorization','schedule_learning','duration_ms',
                           'new_postings','duplicates'}} or None,
            "quality": quality,
            "provenance": {
                "domain_method": domain["verification_method"] if domain else None,
                "domain_candidates_ambiguous": len(verified) > 1 and domain is None,
                "tenant_evidence": [item[:500] for item in tenant.get("evidence", [])[:20] if isinstance(item, str)],
                "events": events.get(row["id"], []),
                "source_linked_history_available": bool(events.get(row["id"])),
            },
        })
    return {
        "company_sources": result,
        "total_count": len(result) if total_count is None else total_count,
    }
