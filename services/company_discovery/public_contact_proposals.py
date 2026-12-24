"""Bounded public-source contact proposals for MJ-REF-046.

This path reads only explicitly enabled employer public pages, through the
same fail-closed HTTPS client policy used by company discovery. It extracts
only schema.org Person name/jobTitle strings that are present in the fetched
page, records the source URL, observation time, role evidence and uncertainty,
and never invents contact details, retries blocked reads, or sends messages.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from services.company_discovery.contact_proposals import (
    ContactProposalConflict,
    _request_id,
    _timestamp,
    _encode,
    build_contact_proposals,
    existing_contact_proposal_rows,
    list_contact_proposals,
    persist_contact_proposals,
    validate_contact_scope,
)
from services.company_discovery.domains import is_aggregator_domain, is_shared_ats_domain
from services.company_discovery.fetch_policy import bounded_get
from services.company_discovery.public_client import (
    PublicCompanyClient,
    PublicFetchError,
)
from packages.persistence.store import now


MAX_PUBLIC_SOURCES = 5
MAX_FETCH_REQUESTS = 3
MAX_OBSERVATIONS_PER_PAGE = 5
MAX_PUBLIC_OBSERVATIONS = 20
MAX_PAGE_BYTES = 512 * 1024
MAX_NAME_LENGTH = 200
MAX_ROLE_LENGTH = 200
MAX_JSON_LD_BLOCKS = 20
MAX_JSON_NODES = 500
MAX_JSON_DEPTH = 64
MAX_URL_LENGTH = 2000

ALLOWED_PUBLIC_SOURCE_TYPES = frozenset({
    "EMPLOYER_TEAM_PAGE",
    "EMPLOYER_PUBLIC_PAGE",
})
BLOCKED_PUBLIC_SOURCE_HOSTS = frozenset({
    "wellfound.com", "facebook.com", "x.com", "twitter.com", "instagram.com",
    "tiktok.com", "reddit.com", "threads.net", "threads.com", "bsky.app",
    "youtube.com", "pinterest.com", "snapchat.com", "discord.com",
})
_SOURCE_FIELDS = frozenset({"source_id", "source_type", "url", "enabled"})
_EXPLICIT_ROLE_PATTERN = re.compile(
    r"\b(?:recruiter|recruiting|recruitment|talent|hiring\s+manager|"
    r"head\s+of\s+talent|people\s+operations|people\s+partner|staffing)\b",
    re.IGNORECASE,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_BLOCKED_FETCH_CODES = frozenset({
    "URL_NOT_ALLOWED", "ROBOTS_DENIED", "ROBOTS_UNAVAILABLE", "HTTP_STATUS_BLOCKED",
    "REDIRECT_BLOCKED", "REDIRECT_LIMIT", "REDIRECT_LOOP", "REDIRECT_LOCATION_MISSING",
    "CLIENT_CLOSED", "CONTENT_ENCODING_UNSUPPORTED",
})
_BOUNDED_VALUE_ERROR_CODES = {
    "COMPANY_DISCOVERY_URL_BLOCKED": "SOURCE_URL_BLOCKED",
    "COMPANY_DISCOVERY_REDIRECT_BLOCKED": "SOURCE_REDIRECT_BLOCKED",
    "COMPANY_DISCOVERY_CLIENT_UNSAFE": "SOURCE_CLIENT_UNSAFE",
}


@dataclass(frozen=True)
class PublicSourceReadPolicy:
    """Conservative read limits for one explicitly enabled public page."""

    request_timeout: int = 10
    rate_limit: int = 15
    concurrency: int = 1

    def __post_init__(self):
        for key, low, high in (("request_timeout", 2, 10), ("rate_limit", 15, 60),
                               ("concurrency", 1, 2)):
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise ValueError("PUBLIC_SOURCE_POLICY_INVALID")


def default_public_source_client(url):
    """Create the bounded HTTPS client used by the mounted API path."""
    return PublicCompanyClient(url, total_timeout=30, policy=PublicSourceReadPolicy())


def _source_text(value, code, *, maximum):
    if (not isinstance(value, str) or not value or len(value) > maximum
            or value != value.strip() or _CONTROL.search(value)):
        raise ValueError(code)
    return value


def _parse_source_url(value):
    if (not isinstance(value, str) or not value or len(value) > MAX_URL_LENGTH
            or any(ord(char) < 32 or ord(char) == 127 or char.isspace()
                   for char in value)):
        return None, "SOURCE_URL_INVALID"
    try:
        parsed = urlsplit(value)
        if (parsed.username is not None or parsed.password is not None
                or "\\" in parsed.netloc or parsed.fragment):
            return None, "SOURCE_URL_INVALID"
        port = parsed.port
    except ValueError:
        return None, "SOURCE_URL_INVALID"
    if parsed.scheme.casefold() != "https":
        return None, "SOURCE_URL_NOT_HTTPS"
    if not parsed.hostname or port not in (None, 443):
        return None, "SOURCE_URL_INVALID"
    try:
        host = parsed.hostname.encode("idna").decode("ascii").casefold().rstrip(".")
    except UnicodeError:
        return None, "SOURCE_URL_INVALID"
    if (not host or "." not in host or host == "localhost"
            or host.endswith((".local", ".localhost", ".internal"))):
        return None, "SOURCE_HOST_BLOCKED"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not address.is_global or address.is_multicast:
            return None, "SOURCE_HOST_BLOCKED"
        return None, "SOURCE_URL_INVALID"
    return host, None


def _is_blocked_host(host):
    if is_aggregator_domain(host) or is_shared_ats_domain(host):
        return True
    if host.startswith("www."):
        host = host[4:]
    return any(host == blocked or host.endswith("." + blocked)
               for blocked in BLOCKED_PUBLIC_SOURCE_HOSTS)


def validate_public_sources(sources):
    """Validate the request shape for a bounded public-source proposal read.

    Policy blocks (disabled sources, blocked host/type, unsafe URL) are
    returned per-source by the discovery path instead of aborting the whole
    request; malformed request shapes still raise ValueError.
    """
    if not isinstance(sources, (list, tuple)):
        raise ValueError("PUBLIC_SOURCE_INVALID")
    if not sources:
        raise ValueError("PUBLIC_SOURCE_REQUIRED")
    if len(sources) > MAX_PUBLIC_SOURCES:
        raise ValueError("PUBLIC_SOURCE_LIMIT")
    normalized = []
    seen_ids, seen_urls = set(), set()
    for item in sources:
        if not isinstance(item, dict):
            raise ValueError("PUBLIC_SOURCE_INVALID")
        if set(item) - _SOURCE_FIELDS:
            raise ValueError("PUBLIC_SOURCE_UNSUPPORTED_FIELD")
        if not {"source_id", "source_type", "url"} <= set(item):
            raise ValueError("PUBLIC_SOURCE_INVALID")
        source_id = _source_text(item["source_id"], "PUBLIC_SOURCE_ID_INVALID", maximum=128)
        raw_type = item["source_type"]
        if (not isinstance(raw_type, str) or not raw_type.strip()
                or len(raw_type) > 80 or _CONTROL.search(raw_type)):
            raise ValueError("PUBLIC_SOURCE_TYPE_INVALID")
        source_type = raw_type.strip().upper()
        url = item["url"]
        if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
            raise ValueError("PUBLIC_SOURCE_URL_INVALID")
        enabled = item.get("enabled", False)
        if type(enabled) is not bool:
            raise ValueError("PUBLIC_SOURCE_ENABLED_INVALID")
        if source_id in seen_ids or url in seen_urls:
            raise ValueError("PUBLIC_SOURCE_DUPLICATE")
        seen_ids.add(source_id)
        seen_urls.add(url)
        normalized.append({
            "source_id": source_id,
            "source_type": source_type,
            "url": url,
            "enabled": enabled,
        })
    return normalized


def _safe_display_url(value):
    if isinstance(value, str) and len(value) <= MAX_URL_LENGTH and not _CONTROL.search(value):
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        if parsed.username is None and parsed.password is None:
            return value
    return None


def _evaluate_source(source):
    """Return a per-source policy decision without performing any I/O."""
    base = {
        "source_id": source["source_id"],
        "source_type": source["source_type"],
        "url": _safe_display_url(source["url"]),
    }
    if not source["enabled"]:
        return {**base, "status": "DISABLED", "reason": "SOURCE_NOT_ENABLED",
                "host": None, "pending": False}
    if source["source_type"] not in ALLOWED_PUBLIC_SOURCE_TYPES:
        return {**base, "status": "BLOCKED", "reason": "SOURCE_TYPE_BLOCKED",
                "host": None, "pending": False}
    host, error = _parse_source_url(source["url"])
    if error is not None:
        return {**base, "status": "BLOCKED", "reason": error,
                "host": None, "pending": False}
    if _is_blocked_host(host):
        return {**base, "status": "BLOCKED", "reason": "SOURCE_HOST_BLOCKED",
                "host": None, "pending": False}
    return {**base, "status": "PENDING", "reason": None, "host": host, "pending": True}


def _bounded_excerpt(raw, maximum, issues, code):
    if raw is None:
        return None
    if isinstance(raw, list):
        if len(raw) != 1:
            issues.append(f"{code}_AMBIGUOUS")
            return None
        raw = raw[0]
    if not isinstance(raw, str):
        issues.append(f"{code}_INVALID")
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value) > maximum:
        issues.append(f"{code}_TOO_LONG")
        return None
    if _CONTROL.search(value):
        issues.append(f"{code}_INVALID")
        return None
    return value


def _collect_person_nodes(document):
    found = []
    queue = [document]
    visited = 0
    while queue and visited < MAX_JSON_NODES:
        node = queue.pop(0)
        visited += 1
        if isinstance(node, dict):
            raw_types = node.get("@type")
            types = [raw_types] if isinstance(raw_types, str) else raw_types
            if isinstance(types, list) and any(
                    isinstance(item, str)
                    and item.rsplit("/", 1)[-1].rsplit("#", 1)[-1].casefold()
                    in {"person", "employee"}
                    for item in types):
                found.append(node)
            for key, value in node.items():
                if key != "@type" and isinstance(value, (dict, list)):
                    queue.append(value)
        elif isinstance(node, list):
            queue.extend(value for value in node if isinstance(value, (dict, list)))
    return found, bool(queue)


def _json_nesting_exceeds(raw, maximum):
    """Lexically bound JSON nesting before a parser can recurse differently."""
    depth = 0
    in_string = False
    escaped = False
    for char in raw:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > maximum:
                return True
        elif char in "]}":
            depth -= 1
            if depth < 0:
                return False
    return False


def extract_public_person_evidence(content):
    """Extract exact JSON-LD Person name/jobTitle values from one page.

    Malformed JSON-LD is ignored instead of guessed. Missing names or roles
    remain explicit None values so the proposal layer holds them for review.
    """
    if not isinstance(content, (bytes, bytearray)):
        return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_RESPONSE_INVALID",
                "observations": []}
    if len(content) > MAX_PAGE_BYTES:
        return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_PAGE_TOO_LARGE",
                "observations": []}
    soup = BeautifulSoup(bytes(content), "html.parser")
    nodes = []
    blocks = 0
    for script in soup.find_all("script"):
        raw_type = script.get("type")
        if not isinstance(raw_type, str):
            continue
        if raw_type.split(";", 1)[0].strip().casefold() != "application/ld+json":
            continue
        blocks += 1
        if blocks > MAX_JSON_LD_BLOCKS:
            return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_EVIDENCE_LIMIT",
                    "observations": []}
        raw = script.string
        if not isinstance(raw, str) or not raw.strip():
            continue
        if _json_nesting_exceeds(raw, MAX_JSON_DEPTH):
            return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_JSON_DEPTH_LIMIT",
                    "observations": []}
        try:
            document = json.loads(raw)
        except RecursionError:
            return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_JSON_DEPTH_LIMIT",
                    "observations": []}
        except (TypeError, ValueError):
            continue
        found, truncated = _collect_person_nodes(document)
        if truncated:
            return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_EVIDENCE_LIMIT",
                    "observations": []}
        nodes.extend(found)
    observations = []
    seen = set()
    for node in nodes:
        issues = []
        name = _bounded_excerpt(node.get("name"), MAX_NAME_LENGTH, issues, "IDENTITY_EXCERPT")
        role = _bounded_excerpt(node.get("jobTitle"), MAX_ROLE_LENGTH, issues, "ROLE_EXCERPT")
        if name is None and role is None and not issues:
            continue
        key = (name, role, tuple(issues))
        if key in seen:
            continue
        seen.add(key)
        observations.append({"attributed_name": name, "role_excerpt": role,
                             "issues": issues})
        if len(observations) > MAX_OBSERVATIONS_PER_PAGE:
            return {"status": "REJECTED", "reason": "PUBLIC_SOURCE_OBSERVATION_LIMIT",
                    "observations": []}
    if not observations:
        return {"status": "EMPTY", "reason": "NO_PUBLIC_PERSON_EVIDENCE", "observations": []}
    return {"status": "FETCHED", "reason": None, "observations": observations}


def _close_client(client):
    close = getattr(client, "close", None)
    if callable(close):
        close()


def _fetch_public_source(source, host, client_factory, clients, observed_at):
    result = {
        "source_id": source["source_id"],
        "source_type": source["source_type"],
        "url": _safe_display_url(source["url"]),
        "status": None,
        "reason": None,
        "observations": 0,
    }
    client = None
    try:
        # Sources on the same origin share one client so the bounded client's
        # rate gate, robots cache and request budget hold across all of them.
        origin = ("https", host, 443)
        client = clients.get(origin)
        if client is None:
            client = client_factory(source["url"])
            clients[origin] = client
        response = bounded_get(client, source["url"])
    except PublicFetchError as exc:
        code = exc.code
        status = "BLOCKED" if code in _BLOCKED_FETCH_CODES else "FETCH_FAILED"
        result.update(status=status, reason=code)
        return result, []
    except ValueError as exc:
        mapped = _BOUNDED_VALUE_ERROR_CODES.get(str(exc))
        if mapped is None:
            raise
        result.update(status="BLOCKED", reason=mapped)
        return result, []
    except OSError:
        result.update(status="FETCH_FAILED", reason="PUBLIC_SOURCE_FETCH_FAILED")
        return result, []

    status_code = getattr(response, "status_code", None)
    if status_code in {401, 403, 429}:
        result.update(status="BLOCKED", reason="HTTP_STATUS_BLOCKED")
        return result, []
    if status_code != 200:
        result.update(status="FETCH_FAILED", reason="HTTP_STATUS_ERROR")
        return result, []
    content = getattr(response, "content", None)
    if not isinstance(content, (bytes, bytearray)):
        result.update(status="FETCH_FAILED", reason="PUBLIC_SOURCE_RESPONSE_INVALID")
        return result, []
    if len(content) > MAX_PAGE_BYTES:
        result.update(status="REJECTED", reason="PUBLIC_SOURCE_PAGE_TOO_LARGE")
        return result, []
    final_url = str(getattr(response, "url", None) or source["url"])
    final_host, error = _parse_source_url(final_url)
    if error is not None or final_host != host:
        result.update(status="BLOCKED", reason="SOURCE_REDIRECT_BLOCKED")
        return result, []
    extraction = extract_public_person_evidence(content)
    if extraction["status"] != "FETCHED":
        result.update(status=extraction["status"], reason=extraction["reason"])
        return result, []
    observations = [
        {
            "source_reference": final_url,
            "observed_at": observed_at,
            "attributed_name": item["attributed_name"],
            "role_excerpt": item["role_excerpt"],
            "issues": item["issues"],
            "source_id": source["source_id"],
            "source_type": source["source_type"],
            "requested_url": _safe_display_url(source["url"]),
        }
        for item in extraction["observations"]
    ]
    result.update(status="FETCHED", reason=None, observations=len(observations))
    return result, observations


def _collect_public_evidence(scope, request_sources, client_factory, observed_at):
    factory = client_factory or default_public_source_client
    results, evidence, metadata = [], [], []
    clients = {}
    requests = 0
    try:
        for source in request_sources:
            evaluated = _evaluate_source(source)
            if not evaluated["pending"]:
                results.append({
                    "source_id": evaluated["source_id"],
                    "source_type": evaluated["source_type"],
                    "url": evaluated["url"],
                    "status": evaluated["status"],
                    "reason": evaluated["reason"],
                    "observations": 0,
                })
                continue
            if requests >= MAX_FETCH_REQUESTS:
                results.append({
                    "source_id": source["source_id"],
                    "source_type": source["source_type"],
                    "url": _safe_display_url(source["url"]),
                    "status": "REQUEST_LIMIT",
                    "reason": "PUBLIC_SOURCE_REQUEST_LIMIT",
                    "observations": 0,
                })
                continue
            requests += 1
            result, observations = _fetch_public_source(
                source, evaluated["host"], factory, clients, observed_at)
            if observations and len(evidence) + len(observations) > MAX_PUBLIC_OBSERVATIONS:
                result.update(status="REJECTED", reason="PUBLIC_SOURCE_OBSERVATION_LIMIT",
                              observations=0)
                observations = []
            results.append(result)
            for item in observations:
                evidence.append({
                    **scope,
                    "source_reference": item["source_reference"],
                    "observed_at": item["observed_at"],
                    "attributed_name": item["attributed_name"],
                    "role_excerpt": item["role_excerpt"],
                })
                metadata.append({
                    "source_id": item["source_id"],
                    "source_type": item["source_type"],
                    "requested_url": item["requested_url"],
                    "issues": list(item["issues"]),
                })
    finally:
        for client in clients.values():
            _close_client(client)
    return results, evidence, metadata


def _uncertainty(proposal, extraction_issues):
    reasons = []
    level = "LOW"
    for issue in extraction_issues:
        if issue not in reasons:
            reasons.append(issue)
            level = "HIGH"
    for review_reason, code in (
            ("FOREIGN_SCOPE", "FOREIGN_SCOPE"),
            ("MISSING_PROVENANCE", "PROVENANCE_INCOMPLETE"),
            ("MISSING_ATTRIBUTED_NAME", "IDENTITY_MISSING"),
            ("MISSING_ROLE_EXCERPT", "ROLE_EVIDENCE_MISSING"),
            ("CONFLICTING_IDENTITIES", "IDENTITY_CONFLICT")):
        if review_reason in proposal.get("review_reasons", []):
            if code not in reasons:
                reasons.append(code)
            level = "HIGH"
    if level != "HIGH":
        role_excerpt = proposal.get("role_excerpt")
        if not role_excerpt or not _EXPLICIT_ROLE_PATTERN.search(role_excerpt):
            reasons.append("ROLE_EVIDENCE_INDIRECT")
            level = "MEDIUM"
    return {"level": level, "reasons": reasons}


def _build_public_proposals(scope, evidence, metadata, other_request_names=()):
    built = build_contact_proposals(**scope, evidence=evidence,
                                    other_request_names=other_request_names)
    for index, proposal in enumerate(built["proposals"]):
        meta = metadata[index]
        proposal["origin"] = {
            "kind": "PUBLIC_SOURCE",
            "source_id": meta["source_id"],
            "source_type": meta["source_type"],
            "requested_url": meta["requested_url"],
            "source_url": proposal["source_reference"],
        }
        proposal["uncertainty"] = _uncertainty(proposal, meta["issues"])
    return built


def discover_public_source_proposals(*, profile_id, company_id, company_purpose, job_id, job_role,
                                     sources, client_factory=None, observed_at=None,
                                     other_request_names=()):
    """Pure bounded-discovery helper returning proposals without persistence."""
    scope = validate_contact_scope(profile_id, company_id, company_purpose, job_id, job_role)
    request_sources = validate_public_sources(sources)
    observation_time = _timestamp(observed_at) if observed_at is not None else now()
    results, evidence, metadata = _collect_public_evidence(
        scope, request_sources, client_factory, observation_time)
    built = _build_public_proposals(scope, evidence, metadata, other_request_names)
    return {
        "scope": scope,
        "observed_at": observation_time,
        "sources": results,
        "evidence_count": len(evidence),
        "proposals": built["proposals"],
        "outbound_action": "NONE",
    }


def _public_record(value):
    try:
        record = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("request"), dict):
        return None
    return record


def _record_matches(value, request_record):
    record = _public_record(value)
    return record is not None and record.get("request") == request_record


def _storable_public_sources(sources):
    """Request sources safe to persist and compare without echoing credentials."""
    return [{**source, "url": _safe_display_url(source["url"])} for source in sources]


def _public_response(store, profile_id, request_id, scope, source_results):
    listed = list_contact_proposals(store, profile_id,
                                    company_id=scope["company_id"],
                                    job_id=scope["job_id"], request_id=request_id)
    return {
        "profile_id": profile_id,
        "request_id": request_id,
        "sources": source_results,
        "proposals": listed["proposals"],
        "outbound_action": "NONE",
    }


def create_public_source_contact_proposals(store, profile_id, value, *, client_factory=None):
    """Fetch bounded public pages, persist proposals, and return profile readback."""
    if not isinstance(value, dict):
        raise ValueError("CONTACT_PROPOSAL_REQUEST_INVALID")
    allowed = {"company_id", "company_purpose", "job_id", "job_role", "sources", "request_id"}
    if set(value) - allowed:
        raise ValueError("CONTACT_PROPOSAL_REQUEST_INVALID")
    request_id = _request_id(value.get("request_id"))
    store.profile(profile_id)
    scope = validate_contact_scope(
        profile_id, value.get("company_id"), value.get("company_purpose"),
        value.get("job_id"), value.get("job_role"))
    request_sources = validate_public_sources(value.get("sources"))
    request_record = {
        "company_id": scope["company_id"],
        "company_purpose": scope["company_purpose"],
        "job_id": scope["job_id"],
        "job_role": scope["job_role"],
        "sources": _storable_public_sources(request_sources),
    }
    existing = existing_contact_proposal_rows(store, profile_id, request_id)
    if existing:
        if not all(_record_matches(row["evidence_json"], request_record) for row in existing):
            raise ContactProposalConflict(
                "Contact proposal request ID was reused for different evidence")
        stored = _public_record(existing[0]["evidence_json"]) or {}
        return _public_response(store, profile_id, request_id, scope,
                                stored.get("sources", []))

    observed_at = now()
    source_results, evidence, metadata = _collect_public_evidence(
        scope, request_sources, client_factory, observed_at)
    evidence_record = _encode({
        "request": request_record,
        "observed_at": observed_at,
        "sources": source_results,
        "evidence": evidence,
        "issues": [meta["issues"] for meta in metadata],
    })

    def build(other_request_names):
        return _build_public_proposals(scope, evidence, metadata, other_request_names)

    persist_contact_proposals(
        store, profile_id, scope=scope, request_id=request_id,
        evidence_record=evidence_record, build_proposals=build,
        existing_matches=lambda row: _record_matches(row["evidence_json"], request_record))
    return _public_response(store, profile_id, request_id, scope, source_results)
