"""Bounded, read-only resolution of aggregator routes to verified destinations."""
from __future__ import annotations

import ipaddress
import re
import time
import urllib.robotparser
from urllib.parse import unquote, urlsplit, urlunsplit

from services.company_discovery.public_client import (
    PublicCompanyClient,
    PublicFetchError,
    USER_AGENT,
    _origin,
    _parse_url,
)


ROUTE_CHECK_TIMEOUT_SECONDS = 8

# Only these exact public ATS hosts are recognized. Provider labels alone never
# authorize a destination; an exact verified tenant must also appear in its URL.
ATS_HOSTS = {
    "greenhouse": {"boards.greenhouse.io", "job-boards.greenhouse.io"},
    "lever": {"jobs.lever.co", "jobs.eu.lever.co"},
    "ashby": {"jobs.ashbyhq.com"},
    "workable": {"apply.workable.com"},
    "recruitee": {"*.recruitee.com"},
    "smartrecruiters": {"jobs.smartrecruiters.com"},
    "jobvite": {"jobs.jobvite.com"},
    "icims": {"jobs.icims.com"},
    "workday": {"*.myworkdayjobs.com"},
}


def _domain(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 253:
        return None
    host = value.strip().casefold().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    if (not host or host.startswith(".") or host.endswith(".")
            or any(not label or len(label) > 63 for label in host.split("."))
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                   for label in host.split("."))
            or host in {"localhost", "localhost.localdomain"}
            or host.endswith((".localhost", ".local", ".internal"))):
        return None
    return host


def _tenant_identifiers(row):
    if not isinstance(row, dict):
        return set()
    confidence = row.get("confidence", 0)
    evidence = row.get("evidence")
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        return set()
    if not 0.75 <= confidence <= 1.0 or not isinstance(evidence, list) or not any(
            isinstance(item, str) and item.strip() for item in evidence):
        return set()
    return {
        str(row.get(key) or "").strip().casefold()
        for key in ("tenant_identifier", "organization_identifier", "board_identifier")
        if str(row.get(key) or "").strip()
    }


def _ats_tenant_for_url(host, path, tenants):
    # Reject paths whose normalization can move a different tenant into the
    # first segment. Metadata and job titles are never employer authority.
    try:
        path_parts = [unquote(part, errors="strict") for part in path.split("/")]
    except UnicodeError:
        return None
    if (not path.startswith("/") or path.startswith("//")
            or any(part in {".", ".."} or any(char in part for char in ("/", "\\", "%"))
                   or any(ord(char) < 32 or ord(char) == 127 for char in part)
                   for part in path_parts)):
        return None
    for row in tenants:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "").casefold()
        hosts = ATS_HOSTS.get(provider, set())
        host_matches = host in hosts or any(
            pattern.startswith("*.") and host.endswith(pattern[1:])
            for pattern in hosts
        )
        identifiers = _tenant_identifiers(row)
        if provider == 'greenhouse':
            # Tenant/org/board metadata elsewhere in a URL is not its board
            # identity. Accept only the provider's structural public URL forms;
            # encoded separators and dot segments must not change that slot.
            match = re.fullmatch(r'/([A-Za-z0-9][A-Za-z0-9_-]{0,79})(?:/jobs/[0-9]+)?/?', path)
            tenant = str(row.get('tenant_identifier') or '')
            if (host_matches and identifiers and match
                    and match[1].casefold() == tenant.casefold()):
                return {'provider': provider, 'tenant': tenant}
            continue
        if provider == 'lever':
            from services.discovery.sources.lever import listing_url
            tenant = str(row.get('tenant_identifier') or '')
            try:
                matches = host_matches and identifiers and listing_url(tenant, f'https://{host}{path}')
            except ValueError:
                matches = False
            if matches:
                return {'provider': provider, 'tenant': tenant}
            continue
        if provider == 'recruitee':
            from services.discovery.sources.recruitee import listing_url, tenant_identity
            tenant = str(row.get('tenant_identifier') or '')
            try:
                canonical = tenant_identity(tenant)
                matches = listing_url(canonical, f'https://{host}{path}')
            except ValueError:
                matches = None
            if host_matches and identifiers and matches is not None:
                return {'provider': provider, 'tenant': canonical}
            continue
        if provider == 'workable':
            from services.discovery.sources.workable import listing_url, tenant_identifier
            tenant = str(row.get('tenant_identifier') or '')
            try:
                canonical = tenant_identifier(tenant)
                matches = listing_url(canonical, f'https://{host}{path}')
            except ValueError:
                matches = None
            if host_matches and identifiers and matches is not None:
                return {'provider': provider, 'tenant': canonical}
            continue
        tenant = str(row.get("tenant_identifier") or "")
        if not host_matches or not identifiers or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", tenant):
            continue
        if provider in {"ashby", "smartrecruiters", "jobvite"}:
            if len(path_parts) > 1 and path_parts[1].casefold() == tenant.casefold():
                return {"provider": provider, "tenant": tenant}
        elif provider == "workday":
            match = re.fullmatch(r"([a-z0-9][a-z0-9-]*)(?:\.wd[0-9]+)?\.myworkdayjobs\.com", host)
            if match and match[1] == tenant.casefold():
                return {"provider": provider, "tenant": tenant}
        # Shared-host providers without an implemented structural identity
        # stay unqualified. A tenant token elsewhere in a URL cannot suffice.
    return None


def _sanitized_candidate_url(url):
    parsed = urlsplit(str(url))
    return urlunsplit(("https", parsed.netloc, parsed.path or "/", "", ""))


_MAX_HINT_LOCATION_LENGTH = 2000
_GREENHOUSE_BOARD_PATH_RE = re.compile(
    r"/([A-Za-z0-9][A-Za-z0-9_-]{0,79})(?:/jobs/[0-9]+)?/?"
)
_LEVER_HOSTS = {"jobs.lever.co": "global", "jobs.eu.lever.co": "eu"}
_LEVER_SITE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_LEVER_POSTING_RE = re.compile(
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I
)
_SHARED_TENANT_PATH_HOSTS = {
    "jobs.ashbyhq.com": "ashby",
    "apply.workable.com": "workable",
    "jobs.smartrecruiters.com": "smartrecruiters",
    "jobs.jobvite.com": "jobvite",
}
_SHARED_TENANT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_WORKDAY_TENANT_HOST_RE = re.compile(
    r"([a-z0-9][a-z0-9-]{0,79})(?:\.wd[0-9]+)?\.myworkdayjobs\.com"
)
_WORKDAY_NON_TENANT_PREFIXES = frozenset({"www", "api", "jobs"})
_WORKDAY_REGION_LABEL_RE = re.compile(r"wd[0-9]+")


def _has_control(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _safe_blocked_path(path):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return None
    if "%" in path or "\\" in path:
        return None
    try:
        parts = [unquote(part, errors="strict") for part in path.split("/")]
    except UnicodeError:
        return None
    if any(part in {".", ".."}
           or any(char in part for char in ("/", "\\", "%"))
           or any(ord(char) < 32 or ord(char) == 127 for char in part)
           for part in parts):
        return None
    if any(part == "" for part in parts[1:-1]):
        return None
    return parts


def _canonical_blocked_ats_hint(host, path):
    """Return the canonical unverified hint for one exact host/path, or None."""
    safe_parts = _safe_blocked_path(path)
    if safe_parts is None:
        return None
    if host in ATS_HOSTS["greenhouse"]:
        match = _GREENHOUSE_BOARD_PATH_RE.fullmatch(path)
        if not match:
            return None
        tenant = match[1].casefold()
        if tenant == "embed":
            return None
        provider = "greenhouse"
        candidate = urlunsplit(("https", host, path, "", ""))
    elif host in _LEVER_HOSTS:
        parts = safe_parts
        if (len(parts) not in (3, 4) or parts[0] != ""
                or not _LEVER_SITE_RE.fullmatch(parts[1])
                or not _LEVER_POSTING_RE.fullmatch(parts[2])
                or (len(parts) == 4 and parts[3] != "apply")):
            return None
        provider = "lever"
        site = parts[1].casefold()
        tenant = f"{_LEVER_HOSTS[host]}:{site}"
        candidate = f"https://{host}/{site}/{parts[2].casefold()}"
    elif host in _SHARED_TENANT_PATH_HOSTS:
        parts = safe_parts
        if len(parts) < 2 or not _SHARED_TENANT_RE.fullmatch(parts[1]):
            return None
        provider = _SHARED_TENANT_PATH_HOSTS[host]
        if provider == "workable":
            from services.discovery.sources.workable import listing_url, tenant_from_url
            full_url = f"https://{host}{path}"
            tenant = tenant_from_url(full_url)
            if tenant is None or listing_url(tenant, full_url) is None:
                return None
        else:
            tenant = parts[1].casefold()
        candidate = urlunsplit(("https", host, path, "", ""))
    elif host.endswith(".recruitee.com"):
        from services.discovery.sources.recruitee import listing_url
        label = host[:-len(".recruitee.com")]
        try:
            candidate = listing_url(label, f"https://{host}{path}")
        except ValueError:
            candidate = None
        if candidate is None:
            return None
        provider = "recruitee"
        tenant = label
    else:
        match = _WORKDAY_TENANT_HOST_RE.fullmatch(host)
        if match is None:
            return None
        provider = "workday"
        tenant = match[1]
        if tenant in _WORKDAY_NON_TENANT_PREFIXES or _WORKDAY_REGION_LABEL_RE.fullmatch(tenant):
            return None
        candidate = urlunsplit(("https", host, path, "", ""))
    return {
        "provider": provider,
        "tenant": tenant,
        "host": host,
        "candidate_url": candidate,
        "verified": False,
    }


def blocked_ats_hint_from_url(candidate_url):
    """Strictly validate a persisted candidate URL as one canonical hint.

    Canonical candidate hints are rebuilt without an explicit :443 port or
    query string, so the stricter netloc equality here matches persisted data.
    """
    if not isinstance(candidate_url, str) or not candidate_url:
        return None
    parsed = _parse_url(candidate_url)
    if parsed is None:
        return None
    value, host, port = parsed
    if value.scheme.casefold() != "https" or port != 443:
        return None
    if value.netloc != host or value.query or value.fragment:
        return None
    hint = _canonical_blocked_ats_hint(host, value.path)
    if hint is None or hint["candidate_url"] != candidate_url:
        return None
    return hint


def _blocked_ats_hint(location, target):
    """Extract an unverified structured ATS tenant hint from a denied Location.

    Returns None for any malformed, oversized, non-HTTPS, non-443, credentialed,
    fragmented, backslash/alias, or non-canonical URL. Only public ATS hostnames
    with a structurally tenant-qualified path are recognized. Incidental query
    strings are stripped locally and never returned.
    """
    if not isinstance(location, str) or not isinstance(target, str):
        return None
    if (not location or not target
            or len(location) > _MAX_HINT_LOCATION_LENGTH
            or len(target) > _MAX_HINT_LOCATION_LENGTH):
        return None
    if (_has_control(location) or _has_control(target)
            or any(char.isspace() for char in location)
            or any(char.isspace() for char in target)):
        return None
    if "#" in location or "#" in target or "\\" in location or "\\" in target:
        return None
    try:
        raw_parsed = urlsplit(location)
    except ValueError:
        return None
    if raw_parsed.scheme and raw_parsed.scheme.casefold() != "https":
        return None
    if (raw_parsed.username is not None or raw_parsed.password is not None
            or "@" in raw_parsed.netloc or raw_parsed.fragment):
        return None
    parsed = _parse_url(target)
    if parsed is None:
        return None
    value, host, port = parsed
    if value.scheme.casefold() != "https" or port != 443:
        return None
    if not value.hostname or value.hostname.casefold() != host:
        return None
    if value.netloc.casefold() not in {host, f"{host}:443"}:
        return None
    return _canonical_blocked_ats_hint(host, value.path)


def blocked_ats_hint_from_redirect(location, target):
    """Return a canonical unverified ATS hint for one denied Location/target pair."""
    return _blocked_ats_hint(location, target)


def qualified_ats_tenant(url, tenants):
    """Bind current tenant evidence to the complete public destination URL."""
    parsed = _parse_url(url)
    if parsed is None:
        return None
    value, host, _ = parsed
    tenant = _ats_tenant_for_url(host, value.path, tenants)
    if tenant and tenant['provider'] == 'lever':
        from services.discovery.sources.lever import listing_url
        if not listing_url(tenant['tenant'], url):
            return None
    return tenant


class RouteRedirectProbeClient(PublicCompanyClient):
    """Reuse the pinned-public-IP transport with a narrow redirect destination policy."""

    def __init__(self, website, *, verified_domains, ats_tenants, check=None,
                 total_timeout=ROUTE_CHECK_TIMEOUT_SECONDS, include_ats_hint=False):
        super().__init__(website, check=check, total_timeout=total_timeout)
        self._verified_domains = tuple(
            domain for domain in (_domain(value) for value in verified_domains) if domain
        )
        self._ats_tenants = [row for row in ats_tenants if isinstance(row, dict)]
        self._redirect_robots = {}
        self._include_ats_hint = bool(include_ats_hint)
        self._blocked_ats_hint = None

    def _record_blocked_redirect(self, current, location, *, target=None, duplicate_location=False):
        if not self._include_ats_hint:
            return
        self._blocked_ats_hint = None
        if duplicate_location:
            return
        self._blocked_ats_hint = blocked_ats_hint_from_redirect(location, target)

    def allowed(self, url):
        parsed = _parse_url(url)
        if parsed is None:
            return False
        value, host, port = parsed
        if _origin(value, host, port) == self._origin:
            return True
        if any(host == domain or host.endswith("." + domain) for domain in self._verified_domains):
            return True
        return qualified_ats_tenant(url, self._ats_tenants) is not None

    def _robots_for(self, url, deadline):
        parsed = _parse_url(url)
        if parsed is None:
            raise PublicFetchError("URL_NOT_ALLOWED")
        value, host, port = parsed
        origin = _origin(value, host, port)
        if origin == self._origin:
            return super()._robots_for(url, deadline)
        if origin in self._redirect_robots:
            allowed, parser = self._redirect_robots[origin]
            if not allowed:
                raise PublicFetchError("ROBOTS_DENIED")
            return parser

        robots_host = f"[{host}]" if ":" in host else host
        robots_url = urlunsplit(("https", robots_host, "/robots.txt", "", ""))
        try:
            response = self._request_once(robots_url, deadline)
        except PublicFetchError:
            raise PublicFetchError("ROBOTS_UNAVAILABLE") from None
        if response.status_code == 404:
            self._redirect_robots[origin] = (True, None)
            return None
        if response.status_code in {401, 403, 429} or not 200 <= response.status_code < 300:
            self._redirect_robots[origin] = (False, None)
            raise PublicFetchError("ROBOTS_DENIED")
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.content.decode("utf-8", errors="replace").splitlines())
        self._robots_delay = max(
            self._robots_delay,
            float(parser.crawl_delay(USER_AGENT) or parser.crawl_delay("*") or 0.0),
        )
        rate = parser.request_rate(USER_AGENT) or parser.request_rate("*")
        if rate and rate.requests:
            self._robots_delay = max(self._robots_delay, float(rate.seconds) / max(1, rate.requests))
        self._redirect_robots[origin] = (True, parser)
        return parser


def resolve_aggregator_redirect(url, *, verified_domains, ats_tenants, check=None,
                                include_ats_hint=False):
    """Follow a bounded public redirect chain and return only a verified destination candidate.

    Remote bodies and query strings are never returned or persisted. Failures expose
    stable transport codes only; this function never submits or changes a route.
    When ``include_ats_hint`` is true and a redirect is blocked at a canonical
    structurally tenant-qualified ATS URL, an unverified structured tenant hint
    is attached on ``BLOCKED`` / ``REDIRECT_BLOCKED`` without fetching the
    denied destination.
    """
    try:
        client = RouteRedirectProbeClient(
            url,
            verified_domains=verified_domains,
            ats_tenants=ats_tenants,
            check=check,
            include_ats_hint=include_ats_hint,
        )
    except PublicFetchError as error:
        return {"status": "BLOCKED", "reason": error.code}
    try:
        response = client.get(url)
        final_url = str(response.url)
        parsed = _parse_url(final_url)
        if parsed is None:
            return {"status": "BLOCKED", "reason": "URL_NOT_ALLOWED"}
        final, host, _ = parsed
        if _origin(final, host, parsed[2]) == client._origin:
            return {"status": "UNRESOLVED"}
        employer = any(host == domain or host.endswith("." + domain)
                       for domain in client._verified_domains)
        if employer:
            return {"status": "RESOLVED_EMPLOYER_ROUTE",
                    "candidate_url": _sanitized_candidate_url(final_url)}
        tenant = qualified_ats_tenant(final_url, client._ats_tenants)
        if tenant:
            return {"status": "RESOLVED_ATS_ROUTE",
                    "candidate_url": _sanitized_candidate_url(final_url), **tenant}
        return {"status": "UNRESOLVED"}
    except PublicFetchError as error:
        result = {"status": "BLOCKED", "reason": error.code}
        if (include_ats_hint and error.code == "REDIRECT_BLOCKED"
                and client._blocked_ats_hint is not None):
            result["ats_hint"] = dict(client._blocked_ats_hint)
        return result
    finally:
        client.close()
