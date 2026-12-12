"""Opt-in, read-only JSON-LD collection through an isolated browser context.

The source tenant is an opaque server-configured key. Its origin must be present
in ``MJOBS_BROWSER_COLLECTION_ORIGINS``; callers never provide a URL or selector.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.structured_text import structured_text


_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z", re.ASCII)
_MAX_CONFIG_BYTES = 8192
_MAX_PAGES = 100
_MAX_PAGE_HTML_CHARS = 2_000_000
_MAX_JSON_LD_CHARS = 512_000
_MAX_ITEMS_PER_PAGE = 100
_MAX_TOTAL_ITEMS = 10_000


def _origin(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise SourceError("BROWSER_ORIGIN_INVALID")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise SourceError("BROWSER_ORIGIN_INVALID") from None
    if (parsed.scheme not in {"http", "https"} or not host
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise SourceError("BROWSER_ORIGIN_INVALID")
    host = host.rstrip(".").lower()
    if parsed.scheme == "http":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if not loopback:
            raise SourceError("BROWSER_ORIGIN_INVALID")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and not (
            (parsed.scheme == "http" and port == 80)
            or (parsed.scheme == "https" and port == 443)):
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


def _configured_origin(tenant: str) -> str:
    raw = os.environ.get("MJOBS_BROWSER_COLLECTION_ORIGINS", "")
    if not raw:
        raise SourceError("BROWSER_COLLECTION_DISABLED")
    if len(raw.encode("utf-8", errors="replace")) > _MAX_CONFIG_BYTES:
        raise SourceError("BROWSER_CONFIGURATION_INVALID")
    try:
        configured = json.loads(raw)
    except (TypeError, ValueError):
        raise SourceError("BROWSER_CONFIGURATION_INVALID") from None
    if (not isinstance(configured, dict) or len(configured) > 20
            or any(not isinstance(key, str) or not _TENANT.fullmatch(key)
                   for key in configured)):
        raise SourceError("BROWSER_CONFIGURATION_INVALID")
    if tenant not in configured:
        raise SourceError("BROWSER_COLLECTION_DISABLED")
    return _origin(configured[tenant])


def _plain(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return BeautifulSoup(value[:limit * 4], "html.parser").get_text(" ", strip=True)[:limit]


def _job_postings(value: object, *, depth: int = 0):
    if depth > 8:
        return
    if isinstance(value, list):
        for entry in value:
            yield from _job_postings(entry, depth=depth + 1)
    elif isinstance(value, dict):
        types = value.get("@type", ())
        if isinstance(types, str):
            types = (types,)
        if isinstance(types, (list, tuple)) and "JobPosting" in types:
            yield value
        graph = value.get("@graph")
        if graph is not None:
            yield from _job_postings(graph, depth=depth + 1)


def _field_text(value: object, *keys: str) -> str:
    if isinstance(value, str):
        return value[:4096]
    if isinstance(value, dict):
        for key in keys:
            child = value.get(key)
            if isinstance(child, str):
                return child[:4096]
        if isinstance(value.get("address"), dict):
            return _field_text(value["address"], *keys)
    if isinstance(value, list):
        for child in value:
            result = _field_text(child, *keys)
            if result:
                return result
    return ""


class BrowserCollection:
    """Configured JSON-LD browser source; no caller-controlled browser surface."""

    def __init__(self, tenant: str, *, check=None, trusted_origin: str | None = None,
                 request_timeout: int = 10):
        if not isinstance(tenant, str) or not _TENANT.fullmatch(tenant):
            raise SourceError("SOURCE_INVALID_TENANT")
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise SourceError("SOURCE_INVALID_REQUEST_TIMEOUT")
        self.tenant = tenant.casefold()
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.origin = _origin(trusted_origin) if trusted_origin is not None else _configured_origin(tenant)
        self.status = "NOT_CHECKED"

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.BROWSER,
                                  frozenset({SourceCapability.DISCOVERY}))

    def health(self):
        return self.status

    def search(self) -> SearchBatch:
        if not callable(getattr(self.check, "consume_page", None)):
            raise SourceError("PAGE_BUDGET_REQUIRED")
        remaining = getattr(self.check, "remaining_seconds", None)
        if not callable(remaining):
            raise SourceError("TIME_BUDGET_REQUIRED")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.status = "BROWSER_RUNTIME_UNAVAILABLE"
            raise SourceError(self.status) from None

        items: list[SourceItem] = []
        page_url = self.origin + "/"
        seen_urls: set[str] = set()
        blocked_routes: list[bool] = []
        first_company: SourceCompany | None = None
        complete_inventory = False
        try:
            with sync_playwright() as playwright:
                launch_timeout = max(1, min(
                    self.request_timeout * 1000, int(remaining() * 1000),
                ))
                browser = playwright.chromium.launch(headless=True,
                                                     timeout=launch_timeout)
                try:
                    context = browser.new_context(service_workers="block")

                    def route_guard(route):
                        request = route.request
                        request_url = request.url
                        method = getattr(request, "method", "GET")
                        if (_origin_from_url(request_url) != self.origin
                                or method != "GET"):
                            blocked_routes.append(True)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", route_guard)
                    route_web_socket = getattr(context, "route_web_socket", None)
                    if not callable(route_web_socket):
                        raise SourceError("BROWSER_RUNTIME_UNAVAILABLE")

                    def block_web_socket(web_socket):
                        blocked_routes.append(True)
                        web_socket.close(code=1008, reason="read-only collection")

                    route_web_socket("**/*", block_web_socket)
                    page = context.new_page()
                    try:
                        for _ in range(_MAX_PAGES):
                            self.check()
                            self.check.consume_page()
                            timeout_ms = max(1, min(
                                self.request_timeout * 1000,
                                int(remaining() * 1000),
                            ))
                            page.set_default_timeout(timeout_ms)
                            page.set_default_navigation_timeout(timeout_ms)
                            response = page.goto(page_url, wait_until="domcontentloaded",
                                                 timeout=timeout_ms)
                            self.check()
                            if blocked_routes:
                                raise SourceError("SOURCE_REDIRECT_BLOCKED")
                            if response is None or response.status >= 400:
                                raise SourceError("BROWSER_PAGE_UNAVAILABLE")
                            timeout_ms = max(1, min(
                                self.request_timeout * 1000,
                                int(remaining() * 1000),
                            ))
                            page.set_default_timeout(timeout_ms)
                            page.set_default_navigation_timeout(timeout_ms)
                            content = page.content()
                            if not isinstance(content, str) or len(content) > _MAX_PAGE_HTML_CHARS:
                                raise SourceError("BROWSER_PAGE_TOO_LARGE")
                            script_values = page.locator(
                                'script[type="application/ld+json"]'
                            ).all_text_contents()
                            page_postings = []
                            total_json_chars = 0
                            for script in script_values[:64]:
                                if not isinstance(script, str):
                                    continue
                                total_json_chars += len(script)
                                if total_json_chars > _MAX_JSON_LD_CHARS:
                                    raise SourceError("BROWSER_ARTIFACT_TOO_LARGE")
                                try:
                                    page_postings.extend(_job_postings(json.loads(script)))
                                except (TypeError, ValueError):
                                    continue
                            if len(page_postings) > _MAX_ITEMS_PER_PAGE:
                                raise SourceError("BROWSER_ITEM_LIMIT")
                            for posting in page_postings:
                                company = _plain(_field_text(
                                    posting.get("hiringOrganization"), "name"), 200)
                                title = _plain(posting.get("title"), 500)
                                description = posting.get("description")
                                location = _plain(_field_text(
                                    posting.get("jobLocation"), "name", "addressLocality"), 1000)
                                identifier = posting.get("identifier")
                                if isinstance(identifier, dict):
                                    identifier = identifier.get("value")
                                job_url = posting.get("url")
                                if not isinstance(job_url, str) or _origin_from_url(job_url) != self.origin:
                                    job_url = page_url
                                if not isinstance(identifier, (str, int)) or not str(identifier).strip():
                                    identifier = job_url
                                if not company or not title or not isinstance(description, str):
                                    continue
                                company_record = SourceCompany(
                                    identity_parts=(self.tenant, re.sub(
                                        r"[^a-z0-9]+", "-", company.casefold()).strip("-")[:80]),
                                    name=company, domain=self.origin,
                                )
                                first_company = first_company or company_record
                                raw = {
                                    "id": str(identifier)[:256], "position": title,
                                    "company": company, "description": description[:50_000],
                                    "location": location or "Unknown",
                                    "url": job_url,
                                    "date": posting.get("datePosted"),
                                }
                                items.append(SourceItem(raw, company_record))
                                if len(items) > _MAX_TOTAL_ITEMS:
                                    raise SourceError("BROWSER_ITEM_LIMIT")
                            next_href = page.locator('a[rel="next"]').get_attribute("href")
                            if not next_href:
                                complete_inventory = True
                                break
                            next_url = _join_url(page.url, next_href)
                            if _origin_from_url(next_url) != self.origin or next_url in seen_urls:
                                raise SourceError("SOURCE_CHANGED")
                            seen_urls.add(next_url)
                            page_url = next_url
                        else:
                            raise SourceError("PAGE_BUDGET_EXHAUSTED")
                    finally:
                        context.close()
                finally:
                    browser.close()
            if blocked_routes:
                raise SourceError("SOURCE_REDIRECT_BLOCKED")
            self.status = "HEALTHY"
            return SearchBatch(endpoint=self.origin + "/", items=tuple(items),
                               source_company=first_company,
                               complete_inventory=complete_inventory)
        except SourceError as failure:
            self.status = failure.code
            raise
        except Exception as failure:
            if blocked_routes:
                self.status = "SOURCE_REDIRECT_BLOCKED"
                raise SourceError(self.status) from None
            from services.agents.registry import AgentToolError
            from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut
            if isinstance(failure, AgentToolError):
                self.status = failure.code
                raise
            if isinstance(failure, (OperationCancelled, OperationControlUnavailable, OperationTimedOut)):
                self.status = getattr(failure, "code", "OPERATION_INTERRUPTED")
                raise
            self.status = "BROWSER_COLLECTION_FAILED"
            raise SourceError(self.status) from None

    def normalize(self, raw: dict) -> dict:
        title = _plain(raw.get("position"), 500)
        company = _plain(raw.get("company"), 200)
        description = structured_text(raw.get("description"))[:50_000]
        location = _plain(raw.get("location"), 1000) or "Unknown"
        source_id = raw.get("id")
        if not title or not company or not description or not isinstance(source_id, str):
            raise SourceError("SOURCE_INVALID_JOB")
        candidate_url = raw.get("url")
        if not isinstance(candidate_url, str) or _origin_from_url(candidate_url) != self.origin:
            candidate_url = self.origin + "/"
        from services.discovery.search_semantics import normalize_title
        title_info = normalize_title(title)
        return {
            "requisition": source_id,
            "title": title,
            "description": description,
            "skills": [],
            "location": location,
            "remote_type": "UNKNOWN",
            "application_url": candidate_url,
            "attributes": {
                "provider": "browser",
                "tenant": self.tenant,
                "company_name": company,
                "native_posting_id": source_id,
                "native_job_id": source_id,
                "lifecycle_claim": "ACTIVE",
                "normalized_title": title_info["normalized_title"],
                "title_family": title_info["title_family"],
            },
        }


def _origin_from_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return None
        port = parsed.port
        host = parsed.hostname.rstrip(".").lower()
    except ValueError:
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None and not (
            (parsed.scheme == "http" and port == 80)
            or (parsed.scheme == "https" and port == 443)):
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}" if parsed.scheme in {"http", "https"} else None


def _join_url(current: str, href: str) -> str:
    from urllib.parse import urljoin
    return urljoin(current, href)
