"""Bounded company-career discovery and immediate first-party enrollment."""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.company_discovery.career_pages import (
    common_career_routes, internal_career_links, parse_sitemap, sitemap_locations,
)
from services.company_discovery.domains import (
    normalize_domain, record_company_domain, resolve_verified_company_domain,
)
from services.company_discovery.endpoints import (
    _external_documentation_url_reason,
    documented_feed_admission, machine_readable_job_endpoints, parse_public_job_feed,
    parse_structured_html_jobs, structured_employer_observations,
)
from services.company_discovery.fetch_policy import bounded_get
from services.company_discovery.quality import record_known_feed_failure
from services.company_discovery.resolution import resolve_company
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.public_client import (
    PublicCompanyClient, PublicFetchError, HTTPStatusError as PublicHTTPStatusError,
)
from services.discovery.sources.strategy_decision import (
    configured_browser_fallback,
    decide_source_collection,
    default_strategy_precedence_order,
    feed_strategy_candidate,
    reconcile_source_collection,
    saved_decision_from_source_metadata,
)
from services.company_discovery.ats_provider_contracts import public_ats_provider_contract
from services.company_discovery.search import search_company_careers
from services.company_discovery.sources import register_ats_tenant, upsert_company_job_source
from services.ats_detection.detector import detect_ats
from services.ats_detection.observations import (
    ROLE_DISCOVERY_JOB_FEED, endpoint_url_provider,
    produce_endpoint_observation, validate_endpoint_observation,
)


_LEGAL_NAME_WORDS = {"inc", "incorporated", "corp", "corporation", "llc", "ltd", "limited", "company", "co"}
_MAX_SITEMAP_FETCHES = 5
_MAX_CHILD_SITEMAPS = 3
_MAX_SITEMAP_CAREER_PAGES = 10
_MAX_LINKED_CAREER_PAGES = 5
# machine_readable_job_endpoints exposes at most one reviewed external
# documentation URL per page; verify it at most once per discovery operation.
_MAX_FEED_DOCUMENTATION_FETCHES = 1
_MAX_APPROVED_REPLACEMENT_LINKS = 256
_MAX_APPROVED_REPLACEMENT_VISITS = 1024
_DISCOVERY_ENDPOINT_BINDING_ACTION = "COMPANY_SOURCE_ENDPOINT_BOUND"
_MONITORED_FEED_TYPES = {
    "RSS": {"application/rss+xml", "application/atom+xml"},
    "PUBLIC_JSON": {"application/feed+json", "application/json"},
}


@dataclass(frozen=True)
class MonitoredOperationContext:
    """Explicit worker-supplied context for an authorized monitored rediscovery."""

    operation_id: str
    monitoring_revision: int
_JOB_CONTEXT = re.compile(r"\b(?:careers?|jobs?|openings?|vacancies|employment)\b", re.IGNORECASE)


def _same_origin(left, right):
    """Return whether two HTTP URLs share an origin, including default-port normalization."""
    try:
        def origin(value):
            parsed = urlsplit(str(value or ""))
            if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None):
                return None
            scheme = parsed.scheme.casefold()
            port = parsed.port or (443 if scheme == "https" else 80)
            return scheme, parsed.hostname.casefold().rstrip("."), port
        return origin(left) is not None and origin(left) == origin(right)
    except ValueError:
        return False


def _html_page_response(page):
    media_type = (getattr(page, "headers", {}).get("content-type") or "")
    media_type = media_type.split(";", 1)[0].strip().casefold()
    return media_type in {"text/html", "application/xhtml+xml"}


def _origin(value):
    """Return a canonical HTTP(S) origin, omitting default ports."""
    try:
        parsed = urlsplit(str(value or ""))
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        scheme = parsed.scheme.casefold()
        host = parsed.hostname.casefold().rstrip(".")
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
        netloc = host if port in (None, 80 if scheme == "http" else 443) else f"{host}:{port}"
        return urlunsplit((scheme, netloc, "", "", ""))
    except ValueError:
        return None


def _web_search_origin(search_context, fetched_url):
    """Keep only the selected public site's origin after same-origin corroboration."""
    if search_context is None or not _same_origin(getattr(search_context, "url", None), fetched_url):
        return None
    try:
        selected = urlsplit(str(search_context.url))
        fetched = urlsplit(str(fetched_url))
        if (selected.scheme.casefold() != "https" or fetched.scheme.casefold() != "https"
                or selected.port not in (None, 443) or fetched.port not in (None, 443)
                or not selected.hostname or not fetched.hostname):
            return None
        host = selected.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
        fetched_host = fetched.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
        if host != fetched_host or not normalize_domain(host):
            return None
        return {"kind": "WEB_SEARCH", "site": f"https://{host}"}
    except (UnicodeError, ValueError):
        return None


def _sitemap_career_candidates(homepage, client, check):
    """Read a bounded same-origin sitemap chain and return career URL candidates."""
    homepage_url = str(homepage.url)
    sitemap_queue = []
    for location in sitemap_locations(homepage_url, homepage.text)[:_MAX_SITEMAP_FETCHES]:
        if _same_origin(homepage_url, location) and location not in sitemap_queue:
            sitemap_queue.append(location)
    # Many employers do not advertise their sitemap in page markup. Probe the
    # conventional root location after any explicit same-origin hints; the
    # normal bounded fetch policy still enforces robots, origin, and size rules.
    conventional = urljoin(homepage_url, "/sitemap.xml")
    if _same_origin(homepage_url, conventional) and conventional not in sitemap_queue:
        sitemap_queue.append(conventional)
    candidates = []
    child_count = 0
    fetched = 0
    while sitemap_queue and fetched < _MAX_SITEMAP_FETCHES:
        sitemap_url = sitemap_queue.pop(0)
        if not _same_origin(homepage_url, sitemap_url):
            continue
        check()
        try:
            response = bounded_get(client, sitemap_url, homepage_url)
            fetched += 1
            parsed = parse_sitemap(str(response.url), response.text)
        except (httpx.HTTPError, ValueError, PublicFetchError):
            # A missing, malformed, denied, or stale sitemap should leave the existing
            # career-link and common-route discovery paths available.
            fetched += 1
            continue
        if not isinstance(parsed, dict):
            continue
        for career_url in parsed.get("career_pages", ()):
            if _same_origin(homepage_url, career_url) and career_url not in candidates:
                candidates.append(career_url)
                if len(candidates) >= _MAX_SITEMAP_CAREER_PAGES:
                    break
        for child_url in parsed.get("child_sitemaps", ()):
            if (child_count >= _MAX_CHILD_SITEMAPS or fetched + len(sitemap_queue) >= _MAX_SITEMAP_FETCHES):
                break
            if _same_origin(homepage_url, child_url) and child_url not in sitemap_queue:
                sitemap_queue.append(child_url)
                child_count += 1
    return candidates


def _career_feed_candidates(page, homepage_url=None, *, require_explicit_job_feed=False):
    """Homepage and unsupported-ATS feeds need corroborating job context."""
    feeds = machine_readable_job_endpoints(str(page.url), page.text, include_provenance=True)
    if not feeds:
        return []
    if (not require_explicit_job_feed and (homepage_url is None
            or not _same_origin(homepage_url, str(page.url))
            or urlsplit(str(page.url)).path.rstrip('/') != urlsplit(str(homepage_url)).path.rstrip('/'))):
        return feeds
    soup = BeautifulSoup(str(page.text or "")[:2_000_000], "html.parser")
    labelled = {urljoin(str(page.url), link["href"]) for link in soup.find_all("link", href=True)
                if _JOB_CONTEXT.search(str(link.get("title") or ""))}
    explicit = [feed for feed in feeds if feed["url"] in labelled
                or _JOB_CONTEXT.search(urlsplit(feed["url"]).path.replace("_", " "))]
    if explicit:
        # Do not let a preferred-format blog/news feed outrank an explicitly
        # identified jobs feed advertised on the same page.
        return explicit
    if require_explicit_job_feed:
        return []
    context = " ".join(node.get_text(" ", strip=True) for node in soup.find_all(["title", "h1"]))
    if (_JOB_CONTEXT.search(urlsplit(str(page.url)).path.replace("_", " "))
            or _JOB_CONTEXT.search(context)):
        return feeds
    return []


def _fetch_external_feed_documentation(documentation_url, check):
    """Fetch one explicitly linked external feed document under public GET policy."""
    docs_client = PublicCompanyClient(documentation_url, check=check, total_timeout=10)
    try:
        return bounded_get(docs_client, documentation_url, documentation_url)
    finally:
        docs_client.close()


def _detect_career_page_ats(page):
    return detect_ats(
        str(page.url), page.text,
        redirect_chain=[str(response.url) for response in getattr(page, "history", ())],
    )


def _career_page_is_corroborated(page, fixture, *, homepage_url=None, native_apply_proof=None,
                                 company_name=None, detected=None):
    html = page.text
    fixture_ats = BeautifulSoup(html, "html.parser").find(
        "a", attrs={"data-provider": True, "data-tenant": True}
    )
    if detected is None:
        detected = _detect_career_page_ats(page)
    # Ambiguous but structurally supported ATS evidence still establishes that
    # this is a career page. Preserve it for the explicit review outcome below;
    # otherwise an earlier thin/culture link can mask the ambiguous careers page.
    native_job_page = bool(native_apply_proof and
        native_apply_proof.get("employer_url") == str(page.url))
    if (native_job_page or (fixture and fixture_ats is not None)
            or detected.status in {"MATCH", "AMBIGUOUS"}
            or _career_feed_candidates(page, homepage_url)):
        return True
    if not company_name:
        return False
    context = " ".join(node.get_text(" ", strip=True) for node in
                       BeautifulSoup(str(html or "")[:2_000_000], "html.parser").find_all(["title", "h1"]))
    career_context = (_JOB_CONTEXT.search(urlsplit(str(page.url)).path.replace("_", " "))
                      or _JOB_CONTEXT.search(context))
    if not career_context or not _html_page_response(page):
        return False
    try:
        return bool(parse_structured_html_jobs(html, str(page.url), company_name))
    except (TypeError, ValueError):
        return False


def _public_ats_api_preferred(detected, native_apply_proof=None):
    """Prefer only an authoritative tenant-bound ATS with a registered collector."""
    return (native_apply_proof is not None
            or (detected.status == "MATCH" and detected.authoritative_enrollment
                and public_ats_provider_contract(detected.provider) is not None))


def _company_name_appears(company_name, html):
    expected = {word for word in re.findall(r"[a-z0-9]+", str(company_name or "").casefold())
                if len(word) > 1 and word not in _LEGAL_NAME_WORDS}
    if not expected:
        return False
    visible = BeautifulSoup(str(html or "")[:2_000_000], "html.parser").get_text(" ", strip=True).casefold()
    observed = set(re.findall(r"[a-z0-9]+", visible))
    return expected.issubset(observed)


def _record_structured_employer_observations(connection, *, store, resolved, source,
                                             profile_id, profile_version, page_url,
                                             verified_origin, snapshot_bytes, postings,
                                             operation_context, enrollment_guard, check):
    """Append only under the import transaction's current operation/source guard."""
    if (not profile_id or not profile_version or not isinstance(snapshot_bytes, bytes)
            or not isinstance(resolved, dict)
            or "VERIFIED_DOMAIN_MATCH" not in resolved.get("evidence", ())
            or operation_context is None or not operation_context.operation_id
            or not callable(enrollment_guard)):
        return 0
    page_origin = _origin(page_url)
    if not page_origin or page_origin != _origin(verified_origin):
        return 0
    authorization = enrollment_guard(connection)
    operation = connection.execute(select(m.operations).where(
        m.operations.c.id == operation_context.operation_id).with_for_update()).mappings().one_or_none()
    if operation is None:
        return 0
    params = operation["params"] if isinstance(operation["params"], dict) else {}
    if (operation["kind"] != "COMPANY_DISCOVER" or operation["entity_id"] != resolved["company_id"]
            or operation["state"] != "RUNNING" or operation["cancel_requested"]
            or not operation["lease_expires_at"] or operation["lease_expires_at"] <= now()
            or params.get("fetch_mode") != "PUBLIC_HTTPS" or params.get("discovery_request_id")
            or params.get("monitoring_source_id") != source["id"]
            or params.get("monitoring_revision") != operation_context.monitoring_revision
            or params.get("profile_id") != profile_id
            or (authorization and authorization.get("company_id") != resolved["company_id"])):
        return 0
    check()
    profile = connection.execute(select(m.profiles).where(
        m.profiles.c.id == profile_id).with_for_update()).mappings().one_or_none()
    if profile is None or profile["version"] != profile_version:
        return 0
    company = connection.execute(select(m.companies).where(
        m.companies.c.id == resolved["company_id"]).with_for_update()).mappings().one_or_none()
    if company is None or company["name"] != resolved.get("name"):
        return 0
    current_source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == source["id"]).with_for_update()).mappings().one_or_none()
    source_fields = ("id", "company_id", "provider", "tenant", "endpoint", "career_url",
                     "search_url", "feed_url", "public_api_url", "collection_strategy", "confidence",
                     "enabled", "priority", "discovered_automatically", "origin", "ats_tenant_id",
                     "collector_source_id", "identity_authorization")
    if (current_source is None or any(current_source[key] != source.get(key) for key in source_fields)
            or current_source["company_id"] != resolved["company_id"]):
        return 0
    snapshot_digest = hashlib.sha256(snapshot_bytes).hexdigest()
    projected = structured_employer_observations(postings, page_url, resolved.get("name"))
    appended = 0
    for item in projected:
        existing = connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == resolved["company_id"],
            m.audit.c.action == "COMPANY_STRUCTURED_JOB_OBSERVED",
            m.audit.c.payload["operation_id"].as_string() == operation_context.operation_id,
            m.audit.c.payload["company_source_id"].as_string() == source["id"],
            m.audit.c.payload["source_snapshot_sha256"].as_string() == snapshot_digest,
            m.audit.c.payload["profile_id"].as_string() == profile_id,
            m.audit.c.payload["posting_id"].as_string() == item["posting_id"],
        ).limit(1)).scalar_one_or_none()
        if existing:
            continue
        store._audit(connection, resolved["company_id"], "COMPANY_STRUCTURED_JOB_OBSERVED", {
            "kind": "STRUCTURED_HIRING_ORGANIZATION",
            "operation_id": operation_context.operation_id,
            "operation_attempt": operation["attempt_count"],
            "company_source_id": source["id"],
            "profile_id": profile_id,
            "profile_version": profile_version,
            "source_snapshot_sha256": snapshot_digest,
            "origin": page_origin,
            **item,
        })
        appended += 1
    return appended


def _search_provenance(candidate, provider, selected, rejected, attempted=False):
    company_name = str(candidate.get("company_name") or "").strip()
    query = f"{' '.join(company_name.split())[:200]} careers jobs" if company_name else ""
    return {
        "discovery_method": "WEB_SEARCH" if attempted else "PROVIDED_COMPANY_WEBSITE",
        "search_provider": (selected.provider if selected else str(getattr(provider, "provider_id", "disabled")))
        if attempted else None,
        "search_query": (selected.query if selected else query) if attempted else None,
        "search_result_url": selected.url if selected else None,
        "search_rejected_candidates": list(rejected),
    }


def _recover_saved_strategy_decision(
    store, *, previous_decision, operation_id, preserve_source_id,
    monitored_operation, profile_id=None, profile_version=None,
):
    """Recover a prior source selection from existing persisted metadata."""
    if previous_decision is not None:
        return previous_decision
    lookup_operation_id = operation_id
    if (lookup_operation_id is None
            and isinstance(monitored_operation, MonitoredOperationContext)):
        lookup_operation_id = monitored_operation.operation_id
    if (lookup_operation_id is None and preserve_source_id is None
            and monitored_operation is None):
        return None
    with store.engine.connect() as connection:
        params = {}
        operation_entity_id = None
        if isinstance(lookup_operation_id, str) and lookup_operation_id:
            operation_row = connection.execute(select(
                m.operations.c.entity_id, m.operations.c.params,
            ).where(
                m.operations.c.id == lookup_operation_id)).mappings().one_or_none()
            if operation_row is not None:
                operation_entity_id = operation_row["entity_id"]
                if isinstance(operation_row["params"], dict):
                    params = operation_row["params"]
        identity_fields = (
            "company_id", "provider", "tenant", "endpoint", "career_url",
            "collection_strategy", "collector_source_id",
        )

        def metadata_matches(metadata, source):
            if not isinstance(metadata, dict) or not isinstance(source, dict):
                return False
            if "company_id" not in metadata or "company_id" not in source:
                return False
            return all(
                key not in metadata or key not in source
                or metadata[key] == source[key]
                for key in identity_fields
            )

        def load_source(source_id):
            if not isinstance(source_id, str) or not source_id:
                return None
            row = connection.execute(select(
                m.company_sources.c.id,
                m.company_sources.c.company_id,
                m.company_sources.c.provider,
                m.company_sources.c.tenant,
                m.company_sources.c.endpoint,
                m.company_sources.c.career_url,
                m.company_sources.c.collection_strategy,
                m.company_sources.c.collector_source_id,
                m.company_sources.c.enabled,
            ).where(m.company_sources.c.id == source_id)).mappings().one_or_none()
            return dict(row) if row is not None else None

        def terminal_route_supported(source):
            provider = source.get("provider")
            provider = (
                provider.strip().casefold()
                if isinstance(provider, str) else None
            )
            strategy = source.get("collection_strategy")
            strategy = strategy.strip().upper() if isinstance(strategy, str) else None
            if strategy in {"API", "PUBLIC_API"}:
                contract = public_ats_provider_contract(provider)
                if contract is None:
                    return False
                collector_id = source.get("collector_source_id")
                if collector_id:
                    collector = connection.execute(select(
                        m.job_sources.c.enabled,
                        m.job_sources.c.provider,
                        m.job_sources.c.tenant,
                        m.job_sources.c.strategy,
                    ).where(
                        m.job_sources.c.id == collector_id,
                    )).mappings().one_or_none()
                    if (collector is None or not collector["enabled"]
                            or collector["provider"] != provider
                            or collector["tenant"] != source.get("tenant")
                            or collector["strategy"] != "API"):
                        return False
                try:
                    from services.discovery.sources.registry import (
                        DEFAULT_SOURCE_ADAPTER_REGISTRY,
                    )
                    endpoint = contract.build_endpoint(
                        source.get("tenant"), DEFAULT_SOURCE_ADAPTER_REGISTRY,
                    )
                except (ValueError, TypeError, KeyError):
                    return False
                return source.get("endpoint") == endpoint
            if strategy == "BROWSER":
                return provider == "browser"
            if strategy == "ACCESSIBILITY":
                return provider == "accessibility"
            if strategy in {
                "FEED", "RSS", "PUBLIC_JSON", "STRUCTURED_JSON",
                "PUBLIC_HTML", "HTML", "SEARCH_PAGE",
            }:
                if source.get("collector_source_id"):
                    return False
                if source.get("tenant") != source.get("company_id"):
                    return False
                if provider == "rss" and strategy in {"RSS", "FEED"}:
                    return True
                if provider == "json_feed" and strategy in {
                    "PUBLIC_JSON", "STRUCTURED_JSON", "FEED",
                }:
                    return True
                if provider == "structured_html" and strategy in {
                    "PUBLIC_HTML", "HTML", "SEARCH_PAGE",
                }:
                    return source.get("endpoint") == source.get("career_url")
            return False

        def approval_rows(source_id):
            return connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_APPROVED",
            ).order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
            )).mappings().all()

        def approval_scope_allows(payload):
            approval_profile = payload.get("profile_id")
            approval_version = payload.get("profile_version")
            if approval_profile is None and approval_version is None:
                return True
            if not isinstance(approval_profile, str) or not approval_profile:
                return False
            if scope_profile_id is None or approval_profile != scope_profile_id:
                return False
            if (scope_profile_version is not None
                    and approval_version is not None
                    and approval_version != scope_profile_version):
                return False
            if approval_version is not None and not isinstance(
                approval_version, str,
            ):
                return False
            return True

        def approved_successor(source_id, company_id):
            initial_rows = approval_rows(source_id)
            if not initial_rows:
                return None, "none"
            queue = [(source_id, 0)]
            visited = {source_id}
            terminals = []
            root_applicable = False
            visits = 0
            position = 0
            while position < len(queue):
                current_id, depth = queue[position]
                position += 1
                visits += 1
                if visits > _MAX_APPROVED_REPLACEMENT_VISITS:
                    return None, "invalid"
                rows = approval_rows(current_id)
                current = load_source(current_id)
                applicable = False
                children = []
                for row in rows:
                    payload = row["payload"]
                    if not isinstance(payload, dict):
                        applicable = True
                        continue
                    if payload.get("company_source_id") not in (None, current_id):
                        applicable = True
                        continue
                    if not approval_scope_allows(payload):
                        continue
                    replacement_id = payload.get("replacement_source_id")
                    if (not isinstance(replacement_id, str)
                            or not replacement_id):
                        applicable = True
                        continue
                    if replacement_id in visited:
                        applicable = True
                        continue
                    candidate = load_source(replacement_id)
                    if (candidate is not None
                            and candidate["company_id"] != company_id):
                        continue
                    applicable = True
                    children.append(replacement_id)
                if current_id == source_id and applicable:
                    root_applicable = True
                if not rows or not applicable:
                    if (current_id != source_id and current is not None
                            and current["enabled"]
                            and current["company_id"] == company_id):
                        terminals.append(current)
                    continue
                if depth >= _MAX_APPROVED_REPLACEMENT_LINKS:
                    continue
                for replacement_id in children:
                    if replacement_id in visited:
                        continue
                    visited.add(replacement_id)
                    queue.append((replacement_id, depth + 1))
            if not terminals:
                if not root_applicable:
                    return None, "none"
                return None, "invalid"
            ranked = []
            for terminal in terminals:
                if not terminal_route_supported(terminal):
                    continue
                try:
                    decision = saved_decision_from_source_metadata(
                        terminal, confirmed_source=terminal,
                    )
                except ValueError:
                    continue
                if decision is None:
                    continue
                selected = decision.get("selected") or {}
                order = selected.get("precedence_order")
                ranked.append((
                    order if isinstance(order, int) else 99,
                    terminal["id"], terminal,
                ))
            if not ranked:
                return None, "invalid"
            ranked.sort(key=lambda item: (item[0], item[1]))
            return ranked[0][2], "approved"

        contexts = []

        def consider(kind, source_id, metadata, request_company_id=None):
            if not isinstance(source_id, str) or not source_id:
                return
            source = load_source(source_id)
            if source is not None:
                if (operation_entity_id is not None
                        and source["company_id"] != operation_entity_id):
                    return
                if (request_company_id is not None
                        and source["company_id"] != request_company_id):
                    return
            elif (operation_entity_id is not None and request_company_id is not None
                    and operation_entity_id != request_company_id):
                return
            if metadata is not None:
                if not isinstance(metadata, dict):
                    return
                metadata_company = metadata.get("company_id")
                if not isinstance(metadata_company, str) or not metadata_company:
                    return
                if (operation_entity_id is not None
                        and metadata_company != operation_entity_id):
                    return
                if (request_company_id is not None
                        and metadata_company != request_company_id):
                    return
                if source is not None and metadata_company != source["company_id"]:
                    return
            expected_company = (
                source["company_id"] if source is not None else
                (request_company_id if isinstance(request_company_id, str)
                 and request_company_id else operation_entity_id)
            )
            if not isinstance(expected_company, str) or not expected_company:
                return
            if source is not None and metadata is not None:
                if metadata_matches(metadata, source):
                    successor, approval = approved_successor(source_id, expected_company)
                    if approval == "invalid":
                        return
                    if successor is not None:
                        decision = saved_decision_from_source_metadata(
                            successor, confirmed_source=successor,
                        )
                        if decision is not None:
                            contexts.append(dict(
                                kind=kind, approved=True, decision=decision,
                                source=successor,
                            ))
                        return
                    if not source["enabled"]:
                        return
                    decision = saved_decision_from_source_metadata(
                        metadata, confirmed_source=source,
                    )
                    if decision is not None:
                        contexts.append(dict(
                            kind=kind, approved=False, decision=decision,
                            source=source,
                        ))
                    return
                successor, approval = approved_successor(source_id, expected_company)
                if approval == "invalid":
                    return
                if (successor is not None
                        and metadata_matches(metadata, successor)):
                    decision = saved_decision_from_source_metadata(
                        metadata, confirmed_source=successor,
                    )
                    if decision is not None:
                        contexts.append(dict(
                            kind=kind, approved=True, decision=decision,
                            source=successor,
                        ))
                return
            if source is not None:
                successor, approval = approved_successor(source_id, expected_company)
                if approval == "invalid":
                    return
                if successor is not None:
                    decision = saved_decision_from_source_metadata(
                        successor, confirmed_source=successor,
                    )
                    if decision is not None:
                        contexts.append(dict(
                            kind=kind, approved=True, decision=decision,
                            source=successor,
                        ))
                    return
                if not source["enabled"]:
                    return
                decision = saved_decision_from_source_metadata(
                    source, confirmed_source=source,
                )
                if decision is not None:
                    contexts.append(dict(
                        kind=kind, approved=False, decision=decision,
                        source=source,
                    ))
                return
            successor, approval = approved_successor(source_id, expected_company)
            if approval == "invalid":
                return
            if successor is not None:
                decision = saved_decision_from_source_metadata(
                    successor, confirmed_source=successor,
                )
                if decision is not None:
                    contexts.append(dict(
                        kind=kind, approved=True, decision=decision,
                        source=successor,
                    ))

        monitoring_id = params.get("monitoring_source_id")
        monitoring_id = monitoring_id if isinstance(monitoring_id, str) and monitoring_id else None
        broken_id = params.get("source_broken_id")
        broken_id = broken_id if isinstance(broken_id, str) and broken_id else None
        preserve_id = (
            preserve_source_id
            if isinstance(preserve_source_id, str) and preserve_source_id else None
        )
        monitoring_snapshot = params.get("monitoring_snapshot")
        monitoring_snapshot = monitoring_snapshot if isinstance(monitoring_snapshot, dict) else None
        if monitoring_snapshot is None and monitoring_id:
            stored_snapshot = connection.execute(select(
                m.company_source_monitoring.c.source_snapshot,
            ).where(
                m.company_source_monitoring.c.source_id == monitoring_id,
            )).scalar_one_or_none()
            if isinstance(stored_snapshot, dict):
                monitoring_snapshot = stored_snapshot

        request_id = params.get("discovery_request_id")
        scope_profile_id = (
            profile_id if isinstance(profile_id, str) and profile_id else None
        )
        if scope_profile_id is None:
            candidate_profile_id = params.get("profile_id")
            if isinstance(candidate_profile_id, str) and candidate_profile_id:
                scope_profile_id = candidate_profile_id
        scope_profile_version = (
            profile_version
            if isinstance(profile_version, str) and profile_version else None
        )
        if scope_profile_version is None:
            candidate_profile_version = params.get("profile_version")
            if (isinstance(candidate_profile_version, str)
                    and candidate_profile_version):
                scope_profile_version = candidate_profile_version
        if isinstance(request_id, str) and request_id:
            request = connection.execute(select(
                m.company_discovery_requests.c.company_id,
                m.company_discovery_requests.c.company_source_id,
                m.company_discovery_requests.c.source_snapshot,
                m.company_discovery_requests.c.profile_id,
                m.company_discovery_requests.c.profile_version,
            ).where(
                m.company_discovery_requests.c.id == request_id,
            )).mappings().one_or_none()
            if request is not None:
                request_company_id = request["company_id"]
                request_company_id = (
                    request_company_id if isinstance(request_company_id, str)
                    and request_company_id else None
                )
                profile_allowed = (
                    request["profile_id"] == scope_profile_id
                    and (
                        scope_profile_version is None
                        or request["profile_version"] == scope_profile_version
                    )
                )
                if profile_allowed:
                    consider(
                        "request", request["company_source_id"],
                        request["source_snapshot"],
                        request_company_id=request_company_id,
                    )

        if monitoring_id:
            consider("monitoring", monitoring_id, monitoring_snapshot)
        elif preserve_id:
            consider("preserve", preserve_id, monitoring_snapshot)
        elif broken_id:
            consider("source_broken", broken_id, monitoring_snapshot)
        elif monitoring_snapshot is not None and operation_entity_id is not None:
            candidates = connection.execute(select(
                m.company_sources.c.id,
                m.company_sources.c.company_id,
                m.company_sources.c.provider,
                m.company_sources.c.tenant,
                m.company_sources.c.endpoint,
                m.company_sources.c.career_url,
                m.company_sources.c.collection_strategy,
                m.company_sources.c.collector_source_id,
                m.company_sources.c.enabled,
            ).where(
                m.company_sources.c.company_id == operation_entity_id,
                m.company_sources.c.enabled.is_(True),
            )).mappings().all()
            matches = [
                dict(row) for row in candidates
                if metadata_matches(monitoring_snapshot, dict(row))
            ]
            if len(matches) == 1:
                consider("monitoring", matches[0]["id"], monitoring_snapshot)
        if preserve_id and preserve_id != monitoring_id:
            consider("preserve", preserve_id, None)
        if broken_id and broken_id not in {monitoring_id, preserve_id}:
            consider("source_broken", broken_id, None)

    if not contexts:
        return None

    def context_rank(context):
        decision = context["decision"]
        selected = decision.get("selected") or {}
        strategy = selected.get("strategy")
        browser = strategy in {"BROWSER", "ACCESSIBILITY"}
        order = selected.get("precedence_order")
        kind_rank = {
            "request": 0, "monitoring": 1, "preserve": 2, "source_broken": 3,
        }.get(context["kind"], 4)
        return (
            0 if context["approved"] else 1,
            1 if browser else 0,
            kind_rank,
            order if isinstance(order, int) else 99,
            context["source"].get("id") or "",
        )

    return min(contexts, key=context_rank)["decision"]


def discover_company_source(store, candidate, client, check=None, search_provider=None,
                            profile_id=None, profile_version=None, preserve_source_id=None, enrollment_guard=None,
                            monitored_operation: MonitoredOperationContext | None = None,
                            operation_id=None, previous_decision=None):
    """Resolve one employer, prove its careers/ATS source, enroll, and enumerate immediately.

    When ``previous_decision`` is supplied, selection is advanced through
    ``reconcile_source_collection`` and the reconciliation is attached to the
    result as ``strategy_reconciliation``.
    """
    check = check or (lambda: None)
    if operation_id:
        from services.company_discovery.requests import authorize_source_less_discovery

        with store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one_or_none()
        operation = dict(operation) if operation is not None else None
        if operation is not None and isinstance(operation.get('params'), dict) \
                and 'source_binding' in operation['params']:
            previous_check = check

            def check_source_less_trigger():
                previous_check()
                with store.engine.connect() as current_connection:
                    current_operation = current_connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one_or_none()
                if current_operation is None:
                    raise PublicFetchError('DISCOVERY_TRIGGER_INVALID')
                return authorize_source_less_discovery(store, dict(current_operation))

            check = check_source_less_trigger
            if enrollment_guard is None:
                def enrollment_guard(current_connection):
                    current_operation = current_connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one_or_none()
                    if current_operation is None:
                        raise ValueError('DISCOVERY_TRIGGER_INVALID')
                    return authorize_source_less_discovery(
                        store, dict(current_operation), connection=current_connection,
                    )
    observation_profile_version = profile_version
    if monitored_operation is not None and profile_id and not observation_profile_version:
        profile_snapshot = store.profile(profile_id)
        observation_profile_version = profile_snapshot.get("version") if profile_snapshot else None
    fixture = bool(getattr(client, "fixture_only", False))
    saved_previous_decision = _recover_saved_strategy_decision(
        store, previous_decision=previous_decision, operation_id=operation_id,
        preserve_source_id=preserve_source_id,
        monitored_operation=monitored_operation,
        profile_id=profile_id, profile_version=profile_version,
    )
    initial_authorization = check()
    acquired_page = None
    native_apply_proof = None
    if not fixture and initial_authorization and initial_authorization.get('authorization') == 'ATS_JOB_LINK_CANDIDATE':
        from services.company_discovery.domain_acquisition import acquire_official_domain_with_native_proof
        acquired_page, native_apply_proof = acquire_official_domain_with_native_proof(
            store, initial_authorization, client, check, enrollment_guard)
        initial_authorization = check()
        if (not initial_authorization or initial_authorization.get('authorization') != 'ATS_JOB_LINK_VERIFIED'
                or native_apply_proof.get('request_id') != initial_authorization.get('request_id')
                or native_apply_proof.get('company_id') != initial_authorization.get('company_id')
                or native_apply_proof.get('profile_id') != (initial_authorization.get('native_job_link') or {}).get('profile_id')
                or native_apply_proof.get('profile_version') != (initial_authorization.get('native_job_link') or {}).get('profile_version')):
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
        bound_link = initial_authorization.get('native_job_link') or {}
        if any(native_apply_proof.get(field) != bound_link.get(field) for field in (
                'source_id', 'collector_source_id', 'candidate_id', 'snapshot_id',
                'snapshot_sha256', 'quality_observation_id', 'provider', 'tenant',
                'native_job_id', 'title')):
            raise PublicFetchError('DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED')
    identity_confirmation = (initial_authorization if initial_authorization and
        initial_authorization.get('authorization') == 'USER_CONFIRMED_DOMAIN' else None)
    verified_domain_authorization = None
    website = str(candidate.get("company_website") or candidate.get("website_url") or "").strip()
    resolved_without_website = None
    if not website:
        resolved_without_website = resolve_company(store, candidate)
        if not resolved_without_website["is_new"]:
            known_domain = resolve_verified_company_domain(
                store, resolved_without_website["company_id"],
            )
            if known_domain["status"] == "VERIFIED":
                website = f"https://{known_domain['domain']}"
                candidate = {**candidate, "company_website": website}
    if identity_confirmation:
        with store.engine.connect() as connection:
            company = connection.execute(select(m.companies).where(
                m.companies.c.id == identity_confirmation['company_id'])).mappings().one_or_none()
        if company is None:
            raise PublicFetchError('COMPANY_IDENTITY_CHANGED')
        resolved = dict(company_id=company['id'], name=company['name'], domain=company['domain'],
                        evidence=['USER_CONFIRMED_DOMAIN'])
    else:
        resolved = (resolve_company(store, candidate) if fixture else
                    resolve_public_company(store, candidate) if website else
                    resolved_without_website)
    search_context = None
    rejected_search_candidates = []
    homepage = acquired_page
    search_attempted = False

    def record_blocked_redirect_detection(error, visible_url):
        if (not isinstance(error, PublicFetchError)
                or error.code != "REDIRECT_BLOCKED"):
            return None
        from services.company_discovery.redirect_detection import (
            blocked_redirect_detection,
        )
        payload = blocked_redirect_detection(client, str(visible_url))
        if payload is None:
            return None
        payload.update(_search_provenance(
            candidate, search_provider, search_context, rejected_search_candidates,
            attempted=search_attempted))
        if isinstance(preserve_source_id, str) and preserve_source_id:
            payload["company_source_id"] = preserve_source_id
        with store.engine.begin() as connection:
            store._audit(connection, resolved["company_id"],
                         "COMPANY_ATS_DETECTION_REVIEW", payload)
        return payload

    def career_get(url, expected_origin=None):
        try:
            return bounded_get(client, url, expected_origin)
        except PublicFetchError as error:
            record_blocked_redirect_detection(error, str(url))
            raise

    if not website:
        search_attempted = True
        search_candidates = search_company_careers(candidate.get("company_name"), search_provider)
        if not search_candidates:
            provenance = _search_provenance(candidate, search_provider, None, (), attempted=True)
            with store.engine.begin() as connection:
                store._audit(connection, resolved["company_id"], "COMPANY_SEARCH_REVIEW", {
                    "status": "NO_SEARCH_CANDIDATES",
                    "candidate_count": 0,
                    **provenance,
                })
            raise ValueError("COMPANY_OFFICIAL_WEBSITE_REQUIRED")
        for search_candidate in search_candidates:
            check()
            try:
                candidate_page = career_get(search_candidate.url)
            except (httpx.HTTPStatusError, PublicHTTPStatusError) as error:
                if isinstance(error, PublicHTTPStatusError) and error.status_code in {401, 403, 429}:
                    raise
                rejected_search_candidates.append({"url": search_candidate.url, "reason": "HTTP_STATUS"})
                continue
            except ValueError as error:
                if str(error) in {"COMPANY_DISCOVERY_URL_BLOCKED", "COMPANY_DISCOVERY_REDIRECT_BLOCKED"}:
                    rejected_search_candidates.append({"url": search_candidate.url, "reason": "FETCH_POLICY"})
                    continue
                raise
            fixture_ats = BeautifulSoup(candidate_page.text, "html.parser").find(
                "a", attrs={"data-provider": True, "data-tenant": True}
            )
            candidate_detection = detect_ats(
                str(candidate_page.url), candidate_page.text,
                redirect_chain=[str(response.url) for response in getattr(candidate_page, "history", ())],
            )
            if not (internal_career_links(str(candidate_page.url), candidate_page.text)
                    or (fixture and fixture_ats is not None) or candidate_detection.status == "MATCH"
                    or _career_page_is_corroborated(candidate_page, fixture,
                        homepage_url=candidate_page.url, company_name=candidate.get("company_name"))):
                rejected_search_candidates.append({"url": search_candidate.url,
                                                   "reason": "CAREER_OR_ATS_EVIDENCE_MISSING"})
                continue
            if not _company_name_appears(candidate.get("company_name"), candidate_page.text):
                rejected_search_candidates.append({"url": search_candidate.url,
                                                   "reason": "COMPANY_NAME_NOT_FOUND"})
                continue
            website = search_candidate.url
            homepage = candidate_page
            search_context = search_candidate
            break
        if not website:
            provenance = _search_provenance(candidate, search_provider, None, rejected_search_candidates,
                                            attempted=search_attempted)
            with store.engine.begin() as connection:
                store._audit(connection, resolved["company_id"], "COMPANY_SEARCH_REVIEW", {
                    "status": "NO_RELEVANT_COMPANY_SITE",
                    "candidate_count": len(search_candidates),
                    **provenance,
                })
            raise ValueError("COMPANY_OFFICIAL_WEBSITE_NOT_FOUND")
        candidate = {**candidate, "company_website": website}
        if not fixture:
            resolved = resolve_public_company(store, candidate)
    check()
    if homepage is None:
        homepage = career_get(website)
    careers_links = internal_career_links(str(homepage.url), homepage.text)
    # A supplied/search-selected URL may already be the recruiting page. Do
    # not discard its proven ATS/feed evidence or replace it with a guessed URL.
    # Structured HTML is the last-resort source format. Keep it as a fallback
    # while inspecting the bounded linked career pages for an advertised feed or
    # supported ATS, which have stronger source authority.
    homepage_ats = _detect_career_page_ats(homepage)
    careers = homepage if _career_page_is_corroborated(
        homepage, fixture, homepage_url=homepage.url, native_apply_proof=native_apply_proof,
        detected=homepage_ats) else None
    careers_url = str(homepage.url) if careers is not None else ""
    # A feed on one page must not hide a qualified board on another explicitly
    # linked page. Keep the first feed page as a fallback during initial discovery.
    prefer_linked_ats = (
        not fixture and not preserve_source_id and monitored_operation is None
        and "VERIFIED_DOMAIN_MATCH" in resolved.get("evidence", ())
        and (not initial_authorization or initial_authorization.get("authorization") == "VERIFIED_DOMAIN")
    )
    navigation_links = (set(internal_career_links(str(homepage.url), homepage.text, navigation_only=True))
                        if prefer_linked_ats and careers_links else set())
    feed_fallback = None
    if prefer_linked_ats and careers is not None and homepage_ats.status == "NO_MATCH":
        feed_fallback = (careers_url, careers)
        careers_url, careers = "", None
    structured_fallback = None
    thin_fallback = None
    inspected_career_urls = {str(homepage.url)}
    if careers is None:
        if _career_page_is_corroborated(homepage, fixture, homepage_url=homepage.url,
                                        company_name=resolved.get("name")):
            structured_fallback = (str(homepage.url), homepage)
        else:
            thin_fallback = (str(homepage.url), homepage)
    for linked_url in careers_links[:_MAX_LINKED_CAREER_PAGES]:
        if careers is not None:
            break
        if feed_fallback is not None and (
                linked_url not in navigation_links or str(linked_url) in inspected_career_urls):
            continue
        check()
        inspected_career_urls.add(str(linked_url))
        try:
            linked_page = career_get(linked_url, str(homepage.url))
        except (httpx.HTTPStatusError, PublicHTTPStatusError) as error:
            status = error.status_code if isinstance(error, PublicHTTPStatusError) else error.response.status_code
            if status not in {404, 410}:
                raise
            continue
        inspected_career_urls.update((str(linked_url), str(linked_page.url)))
        linked_ats = _detect_career_page_ats(linked_page)
        if feed_fallback is not None:
            if _public_ats_api_preferred(linked_ats) or linked_ats.status == "AMBIGUOUS":
                careers_url, careers = linked_url, linked_page
                break
            continue
        if _career_page_is_corroborated(
                linked_page, fixture, homepage_url=homepage.url,
                native_apply_proof=native_apply_proof, detected=linked_ats):
            if prefer_linked_ats and linked_ats.status == "NO_MATCH":
                feed_fallback = (linked_url, linked_page)
                continue
            careers_url, careers = linked_url, linked_page
            break
        if _career_page_is_corroborated(linked_page, fixture, homepage_url=homepage.url,
                                        company_name=resolved.get("name")):
            if structured_fallback is None:
                structured_fallback = (linked_url, linked_page)
        elif thin_fallback is None:
            # Preserve a fetched thin page for the existing review outcome if no
            # stronger source or structured fallback is found.
            thin_fallback = (linked_url, linked_page)
    if careers is None and feed_fallback is not None:
        careers_url, careers = feed_fallback
    # A linked careers page remains authoritative when its content exposes an ATS or
    # supported public feed. Preserve any structured HTML result as a fallback
    # while the ordinary bounded sitemap and common-route probes look for a
    # stronger supported endpoint.
    if careers is None:
        sitemap_candidates = _sitemap_career_candidates(homepage, client, check)
        for sitemap_candidate in sitemap_candidates:
            if sitemap_candidate in inspected_career_urls:
                continue
            check()
            inspected_career_urls.add(str(sitemap_candidate))
            try:
                candidate_page = career_get(sitemap_candidate, str(homepage.url))
            except (httpx.HTTPError, ValueError, PublicFetchError):
                continue
            inspected_career_urls.update((str(sitemap_candidate), str(candidate_page.url)))
            if _career_page_is_corroborated(candidate_page, fixture, homepage_url=homepage.url):
                careers_url, careers = str(candidate_page.url), candidate_page
                break
            if _career_page_is_corroborated(candidate_page, fixture, homepage_url=homepage.url,
                                            company_name=resolved.get("name")):
                if structured_fallback is None:
                    structured_fallback = (str(candidate_page.url), candidate_page)
            elif thin_fallback is None:
                thin_fallback = (str(candidate_page.url), candidate_page)
    if careers is None:
        # Guesses are low-confidence probes only. A guessed route is accepted only
        # after its fetched content exposes a supported ATS/feed or as the retained
        # structured HTML fallback after every bounded candidate has been checked.
        for guessed_url in common_career_routes(str(homepage.url)):
            if guessed_url in inspected_career_urls:
                continue
            check()
            inspected_career_urls.add(str(guessed_url))
            try:
                guessed_page = career_get(guessed_url, str(homepage.url))
            except (httpx.HTTPStatusError, PublicHTTPStatusError) as error:
                status = error.status_code if isinstance(error, PublicHTTPStatusError) else error.response.status_code
                if status == 404:
                    continue
                raise
            inspected_career_urls.update((str(guessed_url), str(guessed_page.url)))
            if _career_page_is_corroborated(guessed_page, fixture, homepage_url=homepage.url):
                careers_url, careers = str(guessed_page.url), guessed_page
                break
            if _career_page_is_corroborated(guessed_page, fixture, homepage_url=homepage.url,
                                            company_name=resolved.get("name")):
                if structured_fallback is None:
                    structured_fallback = (str(guessed_page.url), guessed_page)
            elif thin_fallback is None:
                thin_fallback = (str(guessed_page.url), guessed_page)
    if careers is None:
        fallback = structured_fallback or thin_fallback
        if fallback is not None:
            careers_url, careers = fallback
    if careers is None:
        provenance = _search_provenance(candidate, search_provider, search_context, rejected_search_candidates,
                                        attempted=search_attempted)
        with store.engine.begin() as connection:
            store._audit(connection, resolved["company_id"], "COMPANY_CAREERS_DISCOVERY_REVIEW", {
                "status": "CAREERS_LINK_UNPROVEN",
                "homepage_url": str(homepage.url),
                **provenance,
            })
        raise (ValueError if fixture else PublicFetchError)("COMPANY_CAREERS_LINK_UNPROVEN")
    check()
    ats_link = BeautifulSoup(careers.text, "html.parser").find("a", attrs={"data-provider": True, "data-tenant": True})
    if not fixture and ats_link is not None and str(ats_link.get("data-provider", "")).strip().casefold() == "mock-ats":
        raise PublicFetchError("FIXTURE_SOURCE_BLOCKED")
    if fixture and ats_link is not None and ats_link.get("href") and str(ats_link.get("data-provider", "")).strip().casefold() == "mock-ats":
        provider = "mock-ats"
        tenant = str(ats_link["data-tenant"]).strip().casefold()
        endpoint = urljoin(str(careers.url), ats_link["href"])
    else:
        detected = _detect_career_page_ats(careers)
        with store.engine.begin() as connection:
            store._audit(connection, resolved["company_id"], "COMPANY_ATS_DETECTION_REVIEW", {
                "status": detected.status,
                "provider": detected.provider,
                "confidence": detected.confidence,
                "evidence": list(detected.evidence),
                "candidates": [
                    {"provider": item.provider, "confidence": item.confidence,
                     "evidence": list(item.evidence)} for item in detected.candidates
                ],
                "visible_careers_url": str(careers.url),
                "application_supported": detected.application_supported,
                **_search_provenance(candidate, search_provider, search_context,
                                     rejected_search_candidates, attempted=search_attempted),
            })
        typed_route_authorization = (initial_authorization if initial_authorization
            and initial_authorization.get("authorization") == "VERIFIED_ROUTE_TENANT" else None)
        if typed_route_authorization:
            # A reviewed route intent authorizes one exact ATS tenant. Keep it
            # out of the generic public-feed enrollment branch, even when the
            # same page advertises a feed or a different board.
            if (detected.status != "MATCH"
                    or public_ats_provider_contract(detected.provider) is None):
                raise PublicFetchError("VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED")
            from services.company_discovery.ats_enrollment import enroll_public_ats
            return enroll_public_ats(store, candidate, resolved, str(careers.url), careers.text,
                profile_id=profile_id, profile_version=profile_version, check=check,
                enrollment_guard=enrollment_guard, preserve_source_id=preserve_source_id,
                provider=detected.provider,
                web_search_origin=_web_search_origin(search_context, homepage.url))
        # Supported official APIs keep priority. An unsupported ATS does not
        # invalidate an independently advertised same-origin job feed, while
        # conflicting ATS identities still require explicit review.
        supported_api = _public_ats_api_preferred(detected, native_apply_proof)
        feeds = (_career_feed_candidates(careers, homepage.url,
                 require_explicit_job_feed=detected.status == "MATCH")
                 if not supported_api and detected.status != "AMBIGUOUS" else [])

        def structured_html_fallback(*, after_advertised_feed=False):
            # The new gone-feed case is initial-enrollment only; preserve the
            # existing no-advertised-feed path semantics for source rediscovery.
            if (fixture or identity_confirmation or supported_api or detected.status != "NO_MATCH"
                    or (after_advertised_feed and (preserve_source_id or monitored_operation is not None))
                    or "VERIFIED_DOMAIN_MATCH" not in resolved.get("evidence", ())
                    or not _html_page_response(careers)
                    or not _same_origin(website, str(careers.url))):
                return None
            try:
                html_jobs = parse_structured_html_jobs(
                    careers.text, str(careers.url), resolved.get("name"))
            except (TypeError, ValueError):
                return None
            if not html_jobs:
                return None
            return {"url": str(careers.url), "strategy": "PUBLIC_HTML",
                    "_inline": True, "_items": html_jobs}

        advertised_feed_count = len(feeds)
        if not feeds:
            fallback = structured_html_fallback()
            if fallback is not None:
                feeds = [fallback]
        first_feed_result = None
        first_feed_rank = None
        feed_failures = []

        def admitted_feeds():
            gone_feed_count = 0
            gone_feed_fallback_added = False
            documentation_cache = {}
            documentation_fetches = 0
            feed_succeeded = False
            for feed_index, feed in enumerate(feeds, start=1):
                check()
                feed_rank = default_strategy_precedence_order(feed["strategy"])
                try:
                    if feed.get("_inline"):
                        feed_response = careers
                        feed_jobs = feed["_items"]
                    else:
                        feed_response = bounded_get(client, feed["url"], str(careers.url))
                        feed_jobs = parse_public_job_feed(feed_response.text, feed["strategy"])
                        if "declaration" in feed:
                            headers = getattr(feed_response, "headers", None)
                            response_media_type = None
                            try:
                                if headers is not None:
                                    response_media_type = headers.get("content-type")
                                    if response_media_type is None:
                                        for key, value in headers.items():
                                            if str(key).casefold() == "content-type":
                                                response_media_type = value
                                                break
                            except (AttributeError, TypeError):
                                response_media_type = None
                            external_documentation_body = None
                            external_documentation_url = None
                            external_documentation_redirect_chain = None
                            declared_documentation_url = feed["declaration"].get(
                                "external_documentation_url")
                            if (isinstance(declared_documentation_url, str)
                                    and _external_documentation_url_reason(
                                        declared_documentation_url) is None):
                                if declared_documentation_url not in documentation_cache:
                                    if documentation_fetches < _MAX_FEED_DOCUMENTATION_FETCHES:
                                        documentation_fetches += 1
                                        try:
                                            documentation_response = (
                                                _fetch_external_feed_documentation(
                                                    declared_documentation_url, check,
                                                )
                                            )
                                            cached_body = documentation_response.text
                                            cached_url = str(
                                                getattr(documentation_response, "url", "") or "",
                                            ) or None
                                            cached_chain = [
                                                str(getattr(hop, "url", "") or "")
                                                for hop in getattr(
                                                    documentation_response, "history", (),
                                                )
                                            ]
                                            documentation_cache[declared_documentation_url] = (
                                                cached_body, cached_url, cached_chain,
                                            )
                                        except (httpx.HTTPError, ValueError, PublicFetchError):
                                            documentation_cache[declared_documentation_url] = (
                                                None, None, None,
                                            )
                                    else:
                                        documentation_cache[declared_documentation_url] = (
                                            None, None, None,
                                        )
                                (external_documentation_body,
                                 external_documentation_url,
                                 external_documentation_redirect_chain
                                 ) = documentation_cache[
                                    declared_documentation_url
                                ]
                            admission = documented_feed_admission(
                                feed,
                                body=feed_response.text,
                                response_media_type=response_media_type,
                                final_url=str(getattr(feed_response, "url", "") or "") or None,
                                external_documentation_body=external_documentation_body,
                                external_documentation_url=external_documentation_url,
                                external_documentation_redirect_chain=(
                                    external_documentation_redirect_chain),
                            )
                            feed = admission["feed"]
                            feed_rank = feed_strategy_candidate(
                                feed, admission["precedence_order"],
                            )["precedence_order"]
                except (httpx.HTTPError, ValueError, PublicFetchError) as failure:
                    if not feed.get("_inline"):
                        record_known_feed_failure(store, company_id=resolved['company_id'],
                            career_url=str(careers.url), endpoint=feed['url'], strategy=feed['strategy'],
                            available=False, error_code='SOURCE_UNAVAILABLE')
                    status = failure.status_code if isinstance(failure, PublicHTTPStatusError) else None
                    exact_gone_response = False
                    if (not feed.get("_inline") and isinstance(failure, PublicHTTPStatusError)
                            and status in {404, 410} and failure.final_url
                            and failure.redirect_count == 0):
                        exact_gone_response = str(failure.final_url) == str(feed["url"])
                    if exact_gone_response:
                        gone_feed_count += 1
                    recoverable_after_success = (feed_succeeded
                        and (not isinstance(failure, PublicFetchError)
                             or isinstance(failure, PublicHTTPStatusError) and 500 <= status < 600))
                    if isinstance(failure, PublicFetchError) and not (
                            isinstance(failure, PublicHTTPStatusError) and status in {404, 410}
                            or recoverable_after_success):
                        raise
                    failure_code = (failure.code if isinstance(failure, PublicFetchError) else
                                    'SOURCE_HTTP_ERROR' if isinstance(failure, httpx.HTTPError) else
                                    'SOURCE_UNAVAILABLE')
                    feed_failures.append({"feed_index": feed_index, "strategy": feed['strategy'],
                                          "error_code": failure_code})
                    # Only after every advertised feed endpoint has returned a direct,
                    # same-URL 404/410 may the already-fetched HTML inventory be used.
                    # The list is iterated live so this single bounded fallback follows
                    # those higher-precedence attempts in the existing import path.
                    if (advertised_feed_count > 0 and feed_index == advertised_feed_count
                            and gone_feed_count == advertised_feed_count and not feed_succeeded
                            and not gone_feed_fallback_added):
                        fallback = structured_html_fallback(after_advertised_feed=True)
                        if fallback is not None:
                            gone_feed_fallback_added = True
                            feeds.append(fallback)
                    continue
                feed_succeeded = True
                yield feed_rank, feed, feed_response, feed_jobs
                # Official ATS APIs are handled above. A verified documented
                # feed has the best remaining rank, and ties keep the first candidate.
                if (preserve_source_id
                        and feed.get("declaration", {}).get("endpoint_documentation_verified")):
                    return

        candidates = admitted_feeds()
        browser_fallback = configured_browser_fallback(_origin(str(careers.url)))
        selected_decision = None
        selected_reconciliation = None
        if preserve_source_id:
            # Resolve documented precedence before comparing against the retained
            # source. Only the winning candidate can propose a migration.
            collected = list(candidates)
            feed_candidates = tuple(
                feed_strategy_candidate(item[1], item[0]) for item in collected
            )
            if saved_previous_decision is not None:
                reconciled = reconcile_source_collection(
                    saved_previous_decision, feed_candidates,
                    browser_fallback=browser_fallback,
                )
                selected_decision = reconciled["decision"]
                selected_reconciliation = reconciled["reconciliation"]
            else:
                selected_decision = decide_source_collection(
                    feed_candidates, browser_fallback=browser_fallback,
                )
            if (collected
                    and selected_decision["selected_index"] is not None):
                candidates = (collected[selected_decision["selected_index"]],)
            else:
                candidates = ()

        successful_results = []
        for feed_rank, feed, feed_response, feed_jobs in candidates:
            company_domain = normalize_domain(str(homepage.url)) or ""
            source_provider = ("rss" if feed["strategy"] == "RSS" else
                               "json_feed" if feed["strategy"] == "PUBLIC_JSON" else "structured_html")
            source_tenant = resolved["company_id"]
            if preserve_source_id:
                check()
                from services.company_discovery.sources import _url
                normalized_endpoint = _url(feed['url'], 'ENDPOINT')
                normalized_careers_url = _url(str(careers.url), 'CAREER_URL')
                with store.engine.begin() as connection:
                    if not fixture:
                        if connection.dialect.name == "sqlite":
                            connection.exec_driver_sql("BEGIN IMMEDIATE")
                        if enrollment_guard:
                            enrollment_guard(connection)
                        if not identity_confirmation:
                            fresh = resolve_public_company(store, candidate, connection=connection, lock_verified=True)
                            if fresh["company_id"] != resolved["company_id"]:
                                raise PublicFetchError("COMPANY_IDENTITY_CHANGED")
                            resolved = fresh
                            source_tenant = resolved["company_id"]
                    previous = connection.execute(select(m.company_sources).where(
                        m.company_sources.c.id == preserve_source_id)).mappings().one()
                    verified_monitored_op = None
                    if monitored_operation is not None:
                        if (not isinstance(monitored_operation, MonitoredOperationContext)
                                or enrollment_guard is None
                                or type(monitored_operation.monitoring_revision) is not int):
                            raise PublicFetchError("MONITOR_OPERATION_SUPERSEDED")
                        monitor_row = connection.execute(select(m.company_source_monitoring).where(
                            m.company_source_monitoring.c.source_id == preserve_source_id)).mappings().one_or_none()
                        op_row = connection.execute(select(m.operations).where(
                            m.operations.c.id == monitored_operation.operation_id)).mappings().one_or_none()
                        if (monitor_row is None
                                or monitor_row["rediscovery_operation_id"] != monitored_operation.operation_id
                                or monitor_row["revision"] != monitored_operation.monitoring_revision
                                or op_row is None
                                or op_row["state"] != "RUNNING"
                                or op_row["entity_id"] != previous["company_id"]):
                            raise PublicFetchError("MONITOR_OPERATION_SUPERSEDED")
                        verified_monitored_op = monitored_operation
                    changed = (previous['company_id'] != resolved['company_id'] or previous['provider'] != source_provider
                        or previous['tenant'] != source_tenant or previous['endpoint'] != normalized_endpoint
                        or previous['career_url'] != normalized_careers_url)
                    if changed:
                        resolution_evidence = list(resolved.get('evidence') or ())
                        verified_domain_match = 'VERIFIED_DOMAIN_MATCH' in resolution_evidence
                        identity_authorization = (
                            identity_confirmation.get('authorization') if identity_confirmation
                            else 'VERIFIED_DOMAIN_MATCH' if verified_domain_match else None
                        )
                        review_payload = dict(
                            company_source_id=previous['id'],
                            provider=source_provider,
                            tenant=source_tenant,
                            endpoint=normalized_endpoint,
                            careers_url=normalized_careers_url,
                            previous_company_id=previous['company_id'],
                            previous_provider=previous['provider'],
                            previous_tenant=previous['tenant'],
                            previous_collection_strategy=previous['collection_strategy'],
                            previous_career_url=previous['career_url'],
                            previous_endpoint=previous['endpoint'],
                            proposed_company_id=resolved['company_id'],
                            proposed_collection_strategy=feed['strategy'],
                            resolution_evidence=resolution_evidence,
                            resolution_domain=resolved.get('domain') or '',
                            verified_domain_match=verified_domain_match,
                            identity_authorization=identity_authorization,
                        )
                        if verified_monitored_op is not None:
                            review_payload['monitoring_operation_id'] = verified_monitored_op.operation_id
                            review_payload['monitoring_revision'] = verified_monitored_op.monitoring_revision
                            # The audit remains a proposal only. Bind consent-ready
                            # alternatives to the exact monitored source and validated
                            # response without retaining response contents.
                            media_type = (feed_response.headers.get('content-type') or '').split(';', 1)[0].strip().casefold()
                            final_url = str(feed_response.url)
                            response_bytes = feed_response.content
                            from services.company_discovery.monitoring import (
                                _json_migration_transition_allowed, source_version,
                            )
                            same_verified_source = (
                                previous['company_id'] == resolved['company_id']
                                and previous['tenant'] == previous['company_id']
                                and source_tenant == resolved['company_id']
                                and _json_migration_transition_allowed(
                                    previous['provider'], previous['collection_strategy'],
                                    source_provider, feed['strategy'])
                                and _same_origin(previous['career_url'], normalized_careers_url)
                                and _same_origin(previous['career_url'], previous['endpoint'])
                                and _same_origin(normalized_careers_url, normalized_endpoint)
                                and _same_origin(normalized_endpoint, final_url)
                                and _url(final_url, 'ENDPOINT') == normalized_endpoint
                                and media_type in _MONITORED_FEED_TYPES.get(feed['strategy'], set())
                                and isinstance(response_bytes, bytes)
                                and verified_domain_match
                                and identity_authorization == 'VERIFIED_DOMAIN_MATCH'
                            )
                            if same_verified_source:
                                review_payload.update(
                                    consent_ready=True,
                                    proposal_version=1,
                                    proposal_state='PENDING',
                                    source_version=source_version(dict(previous)),
                                    monitoring_operation_attempt=op_row['attempt_count'],
                                    verified_company_id=resolved['company_id'],
                                    verified_tenant=source_tenant,
                                    verified_origin=_origin(normalized_careers_url),
                                    validated_feed_final_url=_url(final_url, 'ENDPOINT'),
                                    validated_feed_content_type=media_type,
                                    validated_feed_sha256=hashlib.sha256(response_bytes).hexdigest(),
                                )
                        if identity_confirmation and identity_confirmation.get('request_id'):
                            review_payload['discovery_request_id'] = identity_confirmation['request_id']
                        store._audit(connection, previous['id'], 'COMPANY_SOURCE_MIGRATION_REVIEW', review_payload)
                if changed:
                    raise PublicFetchError('COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED')
            timestamp = now()
            tenant_record = None
            if fixture:
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": resolved["company_id"], "name": resolved["name"], "domain": "",
                    }, replace=True)
                if feed["strategy"] != "PUBLIC_HTML":
                    tenant_record = register_ats_tenant(
                        store, resolved["company_id"], provider=source_provider,
                        tenant_identifier=source_tenant, confidence=0.88,
                        evidence=["same-origin alternate machine-readable job feed"],
                    )
            check()
            with store.engine.begin() as connection:
                if not fixture:
                    if connection.dialect.name == "sqlite":
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                    if enrollment_guard:
                        authorization = enrollment_guard(connection)
                    else:
                        authorization = None
                    if authorization and authorization.get('authorization') == 'USER_CONFIRMED_DOMAIN':
                        identity_confirmation = authorization
                        company = connection.execute(select(m.companies).where(
                            m.companies.c.id == authorization['company_id'])).mappings().one_or_none()
                        if company is None:
                            raise PublicFetchError("COMPANY_IDENTITY_CHANGED")
                        fresh = dict(company_id=company['id'], name=company['name'], domain=company['domain'],
                                     evidence=['USER_CONFIRMED_DOMAIN'])
                    else:
                        identity_confirmation = None
                        fresh = resolve_public_company(store, candidate, connection=connection, lock_verified=True)
                        if fresh["company_id"] != resolved["company_id"]:
                            raise PublicFetchError("COMPANY_IDENTITY_CHANGED")
                        if authorization and authorization.get('authorization') == 'VERIFIED_DOMAIN':
                            request_id = authorization.get('request_id')
                            operation_id = authorization.get('operation_id')
                            if (authorization.get('company_id') != fresh['company_id']
                                    or not isinstance(request_id, str) or not request_id
                                    or not isinstance(operation_id, str) or not operation_id):
                                raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
                            verified_domain_authorization = authorization
                    resolved = fresh
                    source_tenant = resolved["company_id"]
                    if not identity_confirmation:
                        upsert(connection, m.companies, {
                            "id": resolved["company_id"], "name": resolved["name"], "domain": "",
                        }, replace=True)
                verified_origin = "VERIFIED_DOMAIN_MATCH" in resolved["evidence"]
                source_confidence = 0.88 if fixture or verified_origin else 0.45
                source_values = dict(company_id=resolved["company_id"], provider=source_provider,
                    tenant_identifier=source_tenant, career_url=str(careers.url),
                    feed_url=feed["url"] if feed["strategy"] == "RSS" else None,
                    public_api_url=feed["url"] if feed["strategy"] == "PUBLIC_JSON" else None,
                    collection_strategy=feed["strategy"], confidence=source_confidence,
                    enabled=fixture or verified_origin, priority="NORMAL", discovered_automatically=True,
                    ats_tenant_id=tenant_record["id"] if tenant_record else None, last_validation=timestamp,
                    profile_id=profile_id)
                if identity_confirmation:
                    from services.company_discovery.sources import _url
                    existing = connection.execute(select(m.company_sources).where(
                        m.company_sources.c.company_id == resolved["company_id"],
                        m.company_sources.c.provider == source_provider,
                        m.company_sources.c.tenant == source_tenant,
                        m.company_sources.c.career_url == _url(str(careers.url), 'CAREER_URL'),
                    )).mappings().one_or_none()
                    endpoint = feed["url"]
                    if existing:
                        if existing['endpoint'] != _url(endpoint, 'ENDPOINT'):
                            raise PublicFetchError('COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED')
                        # A reviewed one-time discovery must not change an existing
                        # employer source's enablement or evidence while importing.
                        source_record = dict(existing)
                    else:
                        source_values['enabled'] = False
                        source_values['confidence'] = 0.45
                        source_record = upsert_company_job_source(connection, **source_values)
                else:
                    source_record = upsert_company_job_source(connection, **source_values)
                if preserve_source_id and source_record['id'] != preserve_source_id:
                    raise PublicFetchError('COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED')
            endpoint_observation = None
            observation_operation_id = None
            observation_revision = None
            if not feed.get("_inline") and detected.status == "MATCH" and isinstance(source_record, dict):
                from services.company_discovery.monitoring import source_version
                observation_operation_id = (monitored_operation.operation_id
                    if monitored_operation is not None else operation_id)
                observation_revision = (monitored_operation.monitoring_revision
                    if monitored_operation is not None else None)
                candidate_observation = produce_endpoint_observation(
                    role=ROLE_DISCOVERY_JOB_FEED,
                    page_detection=detected,
                    response=feed_response,
                    authorized_url=feed["url"],
                    source_id=source_record["id"],
                    company_id=resolved["company_id"],
                    profile_id=profile_id,
                    operation_id=observation_operation_id,
                    source_version=source_version(source_record),
                    monitoring_revision=observation_revision,
                )
                if (candidate_observation is not None and validate_endpoint_observation(
                        candidate_observation,
                        expected_role=ROLE_DISCOVERY_JOB_FEED,
                        source_id=source_record["id"],
                        company_id=resolved["company_id"],
                        profile_id=profile_id,
                        operation_id=observation_operation_id,
                        source_version=source_version(source_record),
                        monitoring_revision=observation_revision)):
                    endpoint_observation = candidate_observation
            from services.discovery.company_feed import import_company_feed_jobs
            from services.company_discovery.application_links import sample_feed_links
            try:
                link_reports = None if fixture or feed["strategy"] == "PUBLIC_HTML" else sample_feed_links(
                    feed_jobs, feed["strategy"], feed["url"], client, check=check)
            except (ValueError, TypeError) as failure:
                # A malformed fetched feed is a failed import, not missing history.
                # Operational cancellation is deliberately not caught here.
                from services.company_discovery.quality import record_observation
                with store.engine.begin() as connection:
                    record_observation(connection, company_source_id=source_record['id'],
                        source_endpoint=feed['url'], succeeded=False, available=True,
                        enumerated=len(feed_jobs), error_code=type(failure).__name__)
                raise
            import_guard_for_feed = enrollment_guard
            if (feed["strategy"] == "PUBLIC_HTML" and monitored_operation is not None
                    and callable(enrollment_guard)):
                def import_guard_for_feed(connection):
                    return _record_structured_employer_observations(
                        connection, store=store, resolved=resolved, source=source_record,
                        profile_id=profile_id, profile_version=observation_profile_version,
                        page_url=str(careers.url), verified_origin=website,
                        snapshot_bytes=getattr(careers, "content", None), postings=feed_jobs,
                        operation_context=monitored_operation,
                        enrollment_guard=enrollment_guard, check=check,
                    )
            jobs_imported = import_company_feed_jobs(
                store, company_id=resolved["company_id"],
                source_id=source_record["id"], provider=source_provider, tenant=source_tenant,
                endpoint=feed["url"], strategy=feed["strategy"], items=feed_jobs,
                profile_id=profile_id, profile_version=profile_version, check=check,
                fetch_available=True, link_reports=link_reports,
                import_guard=import_guard_for_feed,
            )
            if company_domain and not identity_confirmation:
                record_company_domain(
                    store, resolved["company_id"], company_domain,
                    "CANDIDATE_DOMAIN_UNVERIFIED",
                    ["homepage supplied for bounded career discovery"],
                )
            source_audit = {
                "company_source_id": source_record["id"],
                "discovery_method": ("SAME_ORIGIN_STRUCTURED_HTML" if feed["strategy"] == "PUBLIC_HTML"
                                     else "SAME_ORIGIN_MACHINE_READABLE_FEED"),
                "careers_url": str(careers.url), "endpoint": feed["url"],
                "collection_strategy": feed["strategy"], "jobs_enumerated": len(feed_jobs),
                "jobs_imported": jobs_imported,
            }
            if "declaration" in feed:
                source_audit["feed_declaration"] = feed["declaration"]
            if endpoint_observation is not None:
                source_audit["operation_id"] = observation_operation_id
                source_audit["ats_endpoint_observation"] = endpoint_observation
            search_origin = _web_search_origin(search_context, homepage.url)
            if search_origin is not None:
                source_audit["web_search_origin"] = search_origin
            with store.engine.begin() as connection:
                if (verified_domain_authorization and connection.dialect.name == 'sqlite'
                        and not connection.connection.driver_connection.in_transaction):
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                existing_enrollment = []
                if verified_domain_authorization:
                    current_authorization = enrollment_guard(connection) if callable(enrollment_guard) else None
                    if (not current_authorization
                            or current_authorization.get('authorization') != 'VERIFIED_DOMAIN'
                            or current_authorization.get('company_id') != resolved['company_id']
                            or current_authorization.get('request_id') != verified_domain_authorization['request_id']
                            or current_authorization.get('operation_id') != verified_domain_authorization['operation_id']):
                        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
                    from services.company_discovery.ats_enrollment import (
                        _locked_verified_domain_attempt, _validate_persisted_attempt_receipt,
                    )
                    operation_attempt = _locked_verified_domain_attempt(connection, current_authorization, check)
                    current_request = connection.execute(select(m.company_discovery_requests).where(
                        m.company_discovery_requests.c.id == current_authorization['request_id']
                    ).with_for_update()).mappings().one_or_none()
                    current_operation = connection.execute(select(m.operations).where(
                        m.operations.c.id == current_authorization['operation_id']
                    ).with_for_update()).mappings().one_or_none()
                    current_params = (current_operation['params']
                        if current_operation is not None and isinstance(current_operation['params'], dict) else {})
                    if (current_request is None
                            or current_request['authorization'] != 'VERIFIED_DOMAIN'
                            or current_request['state'] != 'QUEUED'
                            or current_request['company_id'] != resolved['company_id']
                            or current_request['operation_id'] != current_authorization['operation_id']
                            or current_request['profile_id'] != profile_id
                            or current_request['profile_version'] != profile_version
                            or not isinstance(profile_id, str) or not profile_id
                            or not isinstance(profile_version, str) or not profile_version
                            or current_operation is None
                            or current_operation['kind'] != 'COMPANY_DISCOVER'
                            or current_operation['entity_id'] != current_request['company_id']
                            or current_operation['state'] != 'RUNNING'
                            or current_operation['attempt_count'] != operation_attempt
                            or current_params.get('discovery_request_id') != current_request['id']
                            or current_params.get('discovery_request_revision') != current_request['revision']
                            or current_params.get('profile_id') != current_request['profile_id']
                            or current_params.get('profile_version') != current_request['profile_version']
                            or not isinstance(current_params.get('candidate'), dict)
                            or current_params.get('candidate', {}).get('company_website')
                                != current_request['selected_website']):
                        raise PublicFetchError('DISCOVERY_AUTHORIZATION_CHANGED')
                    current_profile_version = connection.execute(select(m.profiles.c.version).where(
                        m.profiles.c.id == current_request['profile_id']).with_for_update(
                            read=True, skip_locked=True)).scalar_one_or_none()
                    if current_profile_version != current_request['profile_version']:
                        raise PublicFetchError('DISCOVERY_PROFILE_CHANGED')
                    source_audit.update(
                        discovery_request_id=current_authorization['request_id'],
                        discovery_operation_id=current_authorization['operation_id'],
                        discovery_authorization='VERIFIED_DOMAIN',
                        operation_attempt=operation_attempt,
                    )
                    current_source = connection.execute(select(m.company_sources).where(
                        m.company_sources.c.id == source_record['id']).with_for_update()).mappings().one_or_none()
                    if (current_source is None or current_source['company_id'] != resolved['company_id']
                            or current_source['provider'] != source_record['provider']
                            or current_source['tenant'] != source_record['tenant']
                            or current_source['career_url'] != source_record['career_url']
                            or current_source['endpoint'] != source_record['endpoint']):
                        raise PublicFetchError('DISCOVERY_SOURCE_CHANGED')
                    existing_enrollment = connection.execute(select(m.audit).where(
                        m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
                        m.audit.c.payload['discovery_request_id'].as_string()
                            == source_audit['discovery_request_id'],
                        m.audit.c.payload['discovery_operation_id'].as_string()
                            == source_audit['discovery_operation_id'],
                    ).limit(2)).mappings().all()
                    if existing_enrollment:
                        existing_payload = (existing_enrollment[0]['payload']
                            if isinstance(existing_enrollment[0]['payload'], dict) else {})
                        ignored = {'operation_attempt', 'jobs_enumerated', 'jobs_imported'}
                        expected_stable = {key: value for key, value in source_audit.items() if key not in ignored}
                        existing_stable = {key: value for key, value in existing_payload.items() if key not in ignored}
                        if (len(existing_enrollment) > 1
                                or existing_enrollment[0]['entity_id'] != resolved['company_id']
                                or existing_stable != expected_stable):
                            raise PublicFetchError('DISCOVERY_ENROLLMENT_RECEIPT_CHANGED')
                        _validate_persisted_attempt_receipt(
                            connection, existing_enrollment[0], source_audit['discovery_operation_id'])
                if not existing_enrollment:
                    if verified_domain_authorization:
                        check()
                    store._audit(connection, resolved["company_id"], "COMPANY_SOURCE_DISCOVERED", source_audit)
                    if endpoint_observation is not None:
                        _record_discovery_endpoint_binding(
                            connection, observation_operation_id, source_audit,
                            resolved["company_id"])
            result = {
                "company": resolved, "company_source_id": source_record["id"],
                "provider": source_provider, "tenant": source_tenant,
                "careers_url": str(careers.url), "endpoint": feed["url"],
                "jobs": feed_jobs, "jobs_enumerated": len(feed_jobs), "jobs_imported": jobs_imported,
                "company_domain": company_domain,
            }
            if feed_failures:
                result["feed_errors"] = list(feed_failures)
            if first_feed_result is None or feed_rank < first_feed_rank:
                first_feed_result = result
                first_feed_rank = feed_rank
            successful_results.append((feed_rank, feed, result))
        if first_feed_result is not None:
            if preserve_source_id and selected_decision is not None:
                decision = selected_decision
                winner_reconciliation = selected_reconciliation
                winner = first_feed_result
            else:
                feed_candidates = tuple(
                    feed_strategy_candidate(feed, rank)
                    for rank, feed, _result in successful_results
                )
                if saved_previous_decision is not None:
                    reconciled = reconcile_source_collection(
                        saved_previous_decision, feed_candidates,
                        browser_fallback=browser_fallback,
                    )
                    decision = reconciled["decision"]
                    winner_reconciliation = reconciled["reconciliation"]
                else:
                    decision = decide_source_collection(
                        feed_candidates, browser_fallback=browser_fallback,
                    )
                    winner_reconciliation = None
                selected_index = decision["selected_index"]
                winner = (successful_results[selected_index][2]
                          if selected_index is not None else first_feed_result)
            winner["strategy_decision"] = decision
            if winner_reconciliation is not None:
                winner["strategy_reconciliation"] = winner_reconciliation
            if feed_failures:
                winner["feed_errors"] = list(feed_failures)
            return winner
        native_provider = None
        if native_apply_proof:
            from services.ats_detection.board_links import greenhouse_board_tenants, lever_board_tenants
            try:
                page_tenants = greenhouse_board_tenants(str(careers.url), careers.text)
                conflicting_lever = lever_board_tenants(str(careers.url), careers.text)
            except ValueError:
                raise PublicFetchError("COMPANY_ATS_TENANT_REVIEW_REQUIRED") from None
            if (detected.status == "AMBIGUOUS" or conflicting_lever
                    or (page_tenants and page_tenants != {native_apply_proof['tenant']})
                    or (detected.authoritative_enrollment
                        and detected.provider != "greenhouse")):
                raise PublicFetchError("COMPANY_ATS_TENANT_REVIEW_REQUIRED")
            native_provider = "greenhouse"
        if (detected.status != "MATCH" or not detected.provider) and not native_provider:
            if detected.status == "NO_MATCH" and not detected.provider:
                fallback_decision = decide_source_collection(
                    (), browser_fallback=browser_fallback,
                )
                if fallback_decision["browser_fallback"]["selected"]:
                    raise (ValueError if fixture else PublicFetchError)(
                        "COMPANY_BROWSER_FALLBACK_REQUIRED")
            raise (ValueError if fixture else PublicFetchError)("COMPANY_ATS_REVIEW_REQUIRED")
        enrollment_provider = native_provider or detected.provider
        api_decision = None
        api_reconciliation = None
        if saved_previous_decision is not None and supported_api:
            reconciled = reconcile_source_collection(
                saved_previous_decision,
                ({"strategy": "API", "documented": True},),
                browser_fallback=browser_fallback,
            )
            api_decision = reconciled["decision"]
            api_reconciliation = reconciled["reconciliation"]
        if not fixture and public_ats_provider_contract(enrollment_provider) is not None:
            from services.company_discovery.ats_enrollment import enroll_public_ats
            result = enroll_public_ats(store, candidate, resolved, str(careers.url), careers.text,
                profile_id=profile_id, profile_version=profile_version, check=check,
                enrollment_guard=enrollment_guard, preserve_source_id=preserve_source_id,
                identity_confirmation=identity_confirmation, provider=enrollment_provider,
                native_apply_proof=native_apply_proof,
                native_apply_authorization=initial_authorization if native_apply_proof else None,
                web_search_origin=_web_search_origin(search_context, homepage.url))
            if api_decision is not None and isinstance(result, dict):
                result["strategy_decision"] = api_decision
                result["strategy_reconciliation"] = api_reconciliation
            return result
        raise (ValueError if fixture else PublicFetchError)("COMPANY_ATS_ENUMERATION_UNSUPPORTED")
    check()
    payload = bounded_get(client, endpoint, str(careers.url)).json()
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        raise ValueError("COMPANY_JOB_ENUMERATION_INVALID")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": resolved["company_id"],
            "name": resolved["name"],
            # Keep observations out of the legacy field that has no verification semantics.
            "domain": "",
        }, replace=True)
    timestamp = now()
    tenant_record = register_ats_tenant(
        store, resolved["company_id"], provider=provider, tenant_identifier=tenant,
        confidence=0.95, evidence=["fixture ATS tenant metadata"],
    )
    source_record = upsert_company_job_source(
        store, company_id=resolved["company_id"], provider=provider, tenant_identifier=tenant,
        career_url=careers_url or str(careers.url), public_api_url=endpoint,
        collection_strategy="FIXTURE", confidence=0.95, enabled=True, priority="NORMAL",
        discovered_automatically=True, ats_tenant_id=tenant_record["id"],
        last_validation=timestamp, last_success=timestamp, profile_id=profile_id,
    )
    source_id = source_record["id"]
    with store.engine.begin() as connection:
        store._audit(connection, resolved["company_id"], "COMPANY_SOURCE_DISCOVERED", {
            "company_source_id": source_id,
            "trigger_evidence": candidate.get("trigger_evidence", []),
            "resolution_confidence": resolved["confidence"],
            "resolution_evidence": resolved["evidence"],
            "careers_url": careers_url,
            "provider": provider,
            "tenant": tenant,
            "endpoint": endpoint,
            "jobs_enumerated": len(jobs),
            **_search_provenance(candidate, search_provider, search_context, rejected_search_candidates,
                                 attempted=search_attempted),
        })
    homepage_domain = normalize_domain(str(homepage.url))
    if homepage_domain:
        record_company_domain(store, resolved["company_id"], homepage_domain,
                              "CANDIDATE_DOMAIN_UNVERIFIED",
                              ["homepage supplied for bounded career discovery"])
    return {
        "company": resolved,
        "company_source_id": source_id,
        "provider": provider,
        "tenant": tenant,
        "careers_url": careers_url,
        "endpoint": endpoint,
        "jobs": jobs,
        "jobs_enumerated": len(jobs),
    }


def _endpoint_binding_digest(payload):
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
        allow_nan=False).encode('utf-8')).hexdigest()


def _record_discovery_endpoint_binding(connection, operation_id, source_audit, company_id):
    """Append the operation-owned immutable link to one discovery receipt."""
    observation = source_audit.get("ats_endpoint_observation")
    if not isinstance(observation, dict):
        return
    receipt_sha256 = _endpoint_binding_digest(source_audit)
    source_id = source_audit.get("company_source_id")
    profile_id = observation.get("profile_id")
    link_id = identity(
        "company-source-endpoint-bound-v1", source_id, operation_id, receipt_sha256)
    if connection.execute(select(m.audit.c.id).where(
            m.audit.c.id == link_id)).scalar_one_or_none() is not None:
        return
    connection.execute(m.audit.insert().values(
        id=link_id,
        entity_id=operation_id,
        action=_DISCOVERY_ENDPOINT_BINDING_ACTION,
        payload={
            "version": 1,
            "operation_id": operation_id,
            "company_source_id": source_id,
            "company_id": company_id,
            "profile_id": profile_id,
            "receipt_sha256": receipt_sha256,
        },
        timestamp=now(),
    ))


def read_discovery_endpoint_observation(store, company_source_id):
    """Read and strictly validate one discovery receipt's endpoint observation."""
    def valid_identifier(value, limit=512):
        return (isinstance(value, str) and 0 < len(value) <= limit
                and value == value.strip()
                and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value))

    if not valid_identifier(company_source_id):
        raise ValueError('COMPANY_SOURCE_NOT_FOUND')
    with store.engine.connect() as connection:
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == company_source_id)).mappings().one_or_none()
        if source is None:
            raise ValueError('COMPANY_SOURCE_NOT_FOUND')
        source = dict(source)
        event = connection.execute(select(
            m.audit.c.entity_id, m.audit.c.payload, m.audit.c.timestamp).where(
            m.audit.c.action == 'COMPANY_SOURCE_DISCOVERED',
            m.audit.c.payload['company_source_id'].as_string() == company_source_id,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).mappings().one_or_none()
        if (event is None or event['entity_id'] != source['company_id']
                or not isinstance(event['payload'], dict)):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_RECEIPT_INVALID')
        payload = event['payload']
        if 'ats_endpoint_observation' not in payload:
            if 'operation_id' in payload:
                raise ValueError('COMPANY_SOURCE_DISCOVERY_RECEIPT_INVALID')
            return None
        observation = payload.get('ats_endpoint_observation')
        if not isinstance(observation, dict):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        operation_id = observation.get('operation_id')
        if (not valid_identifier(operation_id)
                or not isinstance(payload.get('operation_id'), str)
                or payload.get('operation_id') != operation_id
                or payload.get('company_source_id') != company_source_id):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one_or_none()
        if operation is None:
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        operation = dict(operation)
        params = operation.get('params')
        if (operation.get('kind') != 'COMPANY_DISCOVER'
                or operation.get('entity_id') != source['company_id']
                or not isinstance(params, dict)
                or params.get('profile_id') != observation.get('profile_id')):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        candidate = params.get('candidate')
        if (not isinstance(candidate, dict)
                or not isinstance(candidate.get('company_name'), str)
                or not candidate.get('company_name').strip()):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        candidate_website = (candidate.get('company_website')
            or candidate.get('website_url') or '')
        if (candidate_website and not _same_origin(candidate_website, source['career_url'])):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        if 'monitoring_source_id' in params:
            if params.get('monitoring_source_id') != source['id']:
                raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
            expected_revision = params.get('monitoring_revision')
        else:
            expected_revision = None
        if 'discovery_request_id' in params:
            request_id = params.get('discovery_request_id')
            if not valid_identifier(request_id, 128):
                raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
            request = connection.execute(select(
                m.company_discovery_requests.c.company_id,
                m.company_discovery_requests.c.operation_id,
                m.company_discovery_requests.c.profile_id,
            ).where(m.company_discovery_requests.c.id == request_id)).mappings().one_or_none()
            if (request is None
                    or request['company_id'] != source['company_id']
                    or request['operation_id'] != operation_id
                    or request['profile_id'] != observation.get('profile_id')):
                raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        receipt_sha256 = _endpoint_binding_digest(payload)
        link_id = identity(
            "company-source-endpoint-bound-v1", source['id'], operation_id, receipt_sha256)
        links = connection.execute(select(m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload).where(
            m.audit.c.id == link_id,
            m.audit.c.entity_id == operation_id,
            m.audit.c.action == _DISCOVERY_ENDPOINT_BINDING_ACTION,
        )).mappings().all()
        link_payload = links[0]['payload'] if len(links) == 1 else None
        if (not isinstance(link_payload, dict)
                or set(link_payload) != {
                    'version', 'operation_id', 'company_source_id',
                    'company_id', 'profile_id', 'receipt_sha256',
                }
                or type(link_payload.get('version')) is not int
                or link_payload.get('version') != 1
                or link_payload.get('operation_id') != operation_id
                or link_payload.get('company_source_id') != source['id']
                or link_payload.get('company_id') != source['company_id']
                or link_payload.get('profile_id') != observation.get('profile_id')
                or link_payload.get('receipt_sha256') != receipt_sha256):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        from services.company_discovery.monitoring import source_version
        if (endpoint_url_provider(source['endpoint']) != observation.get('provider')
                or not validate_endpoint_observation(
                    observation,
                    expected_role=ROLE_DISCOVERY_JOB_FEED,
                    source_id=source['id'],
                    company_id=source['company_id'],
                    profile_id=observation.get('profile_id'),
                    operation_id=operation_id,
                    source_version=source_version(source),
                    monitoring_revision=expected_revision)):
            raise ValueError('COMPANY_SOURCE_DISCOVERY_OBSERVATION_INVALID')
        return dict(observation)


def directly_monitored(store, company_id, *, public=False, connection=None):
    with (nullcontext(connection) if connection is not None else store.engine.connect()) as connection:
        query = select(m.company_sources).where(m.company_sources.c.company_id == company_id)
        if public:
            query = query.where(m.company_sources.c.enabled.is_(True),
                                m.company_sources.c.collection_strategy != "FIXTURE",
                                m.company_sources.c.last_success.is_not(None))
            from services.company_discovery.monitoring import _monitor, _validate, _profiles
            from services.discovery.scheduler import _has_saved_search_scheduler, _scheduler_criteria
            profiles = list(connection.execute(select(m.search_profiles).where(m.search_profiles.c.enabled.is_(True))).mappings())
            # Exhaust the result before an early True return, so SQLite releases
            # its read cursor even when the first matching source is sufficient.
            for source in connection.execute(query).mappings().all():
                if source['collector_source_id']:
                    collector = connection.execute(select(m.job_sources).where(m.job_sources.c.id == source['collector_source_id'])).mappings().one()
                    if public_ats_provider_contract(collector['provider']) is None:
                        continue  # An aggregator is not an employer's directly monitored inventory.
                    from services.company_discovery.ats_enrollment import bound_company_source
                    from services.discovery.sources.errors import SourceError
                    try:
                        if bound_company_source(store, connection, collector) is None:
                            continue
                    except (ValueError, PublicFetchError, SourceError):
                        continue
                    if collector['enabled'] and any(
                            (not row['source_ids'] or collector['id'] in row['source_ids'])
                            and (not _has_saved_search_scheduler(row) or _scheduler_criteria(row) is not None)
                            for row in profiles):
                        return True
                    continue
                monitor = _monitor(connection, source['id'])
                if not monitor or monitor['status'] in {'BLOCKED','REDISCOVERY_REQUIRED'} or not _profiles(connection):
                    continue
                try:
                    _validate(connection, source, monitor)
                    return True
                except (ValueError, PublicFetchError):
                    continue
            return False
        return connection.execute(query.limit(1)).first() is not None
