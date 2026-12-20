"""Opt-in, read-only JSON-LD collection through an isolated browser context.

The source tenant is an opaque server-configured key. Its origin must be present
in ``MJOBS_BROWSER_COLLECTION_ORIGINS``; callers never provide a URL or selector.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import threading
import time
from urllib.parse import urldefrag, urlsplit

from bs4 import BeautifulSoup

from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.browser_bounds import BrowserBudget
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient
from services.discovery.sources.structured_text import structured_text


_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z", re.ASCII)
_MAX_CONFIG_BYTES = 8192
_MAX_PAGES = 100
MAX_DOCUMENT_BYTES = 2_000_000
_MAX_JSON_LD_CHARS = 512_000
_MAX_ITEMS_PER_PAGE = 100
_MAX_TOTAL_ITEMS = 10_000
MAX_ROUTED_REQUESTS = 128
_STREAM_CHUNK_BYTES = 64 * 1024
_RATE_LIMIT_POLL_SECONDS = .05
# Only an observed Playwright page-crash event maps to this canonical transient
# code. It is already accepted by the bounded read-only worker retry policy; a
# new uncategorized code would be withheld by the collection boundary.
BROWSER_PAGE_CRASH_CODE = "SOURCE_NETWORK_ERROR"


def _is_control_failure(failure):
    if failure is None:
        return False
    from services.agents.registry import AgentToolError
    from workers.operations import (
        OperationCancelled, OperationControlUnavailable, OperationTimedOut,
    )
    return isinstance(failure, (AgentToolError, OperationCancelled,
                                OperationControlUnavailable, OperationTimedOut))


def _close_without_masking_control(close):
    """Let a primary worker control failure survive a cleanup failure.

    Playwright may raise while closing a context or browser that a cancelled or
    deadline-expired operation is already unwinding. Cleanup errors still
    surface unchanged when no primary control failure is in flight.
    """
    primary = sys.exc_info()[1]
    try:
        close()
    except Exception:
        if primary is None:
            raise
        if not (_is_control_failure(primary)
                or (isinstance(primary, SourceError) and primary.code == "SOURCE_TIME_LIMIT")):
            raise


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


def _semantic_job_postings(content: str, page_url: str, origin: str) -> list[dict]:
    """Read only an explicit, unambiguous Schema.org microdata job card.

    This is deliberately narrower than general DOM scraping: each card must
    declare JobPosting microdata, a nested Organization, an explicit identifier,
    and exactly one same-origin ``url`` anchor. Ambiguous cards reject the page.
    """
    soup = BeautifulSoup(content, "html.parser")
    cards = [node for node in soup.select("[itemscope][itemtype]")
             if node.get("itemtype") == "https://schema.org/JobPosting"]
    if not cards:
        return []

    def descendants(scope, prop: str):
        result = []
        for node in scope.select("[itemprop]"):
            if prop not in str(node.get("itemprop", "")).split():
                continue
            parent = node.parent
            nested = False
            while parent is not None and parent is not scope:
                # A property belongs to its nearest itemscope, regardless of
                # entity type. Organization URLs/identifiers must not become
                # job fields or make an otherwise unambiguous job look invalid.
                if parent.has_attr("itemscope"):
                    nested = True
                    break
                parent = parent.parent
            if not nested:
                result.append(node)
        return result

    def value(node):
        if node.name == "meta":
            return node.get("content", "")
        if node.name == "time":
            return node.get("datetime", "") or node.get_text(" ", strip=True)
        if node.name in {"data", "meter"}:
            return node.get("value", "")
        return node.get_text(" ", strip=True)

    postings = []
    identities = set()
    urls = set()
    for card in cards:
        if card.select('[itemscope][itemtype="https://schema.org/JobPosting"]'):
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        title_nodes = descendants(card, "title")
        description_nodes = descendants(card, "description")
        identifier_nodes = descendants(card, "identifier")
        organization_nodes = descendants(card, "hiringOrganization")
        url_nodes = [node for node in descendants(card, "url") if node.name == "a"]
        if (len(title_nodes) != 1 or len(description_nodes) != 1
                or len(identifier_nodes) != 1 or len(organization_nodes) != 1
                or len(url_nodes) != 1):
            raise SourceError("SOURCE_PAYLOAD_INVALID")

        organization = organization_nodes[0]
        if (not organization.has_attr("itemscope")
                or organization.get("itemtype") != "https://schema.org/Organization"):
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        organization_names = descendants(organization, "name")
        if len(organization_names) != 1:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        title = _plain(value(title_nodes[0]), 501)
        company = _plain(value(organization_names[0]), 201)
        description = value(description_nodes[0])
        identifier = _plain(value(identifier_nodes[0]), 257)
        href = url_nodes[0].get("href")
        job_url = _join_url(page_url, href) if isinstance(href, str) else None
        try:
            parsed_url = urlsplit(job_url) if isinstance(job_url, str) else None
        except ValueError:
            raise SourceError("SOURCE_PAYLOAD_INVALID") from None
        if (not title or len(title) > 500 or not company or len(company) > 200
                or not description or len(description) > 50_000
                or not identifier or len(identifier) > 256 or not parsed_url
                or len(job_url) > 2048
                or _origin_from_url(job_url) != origin
                or parsed_url.path in {"", "/"} or parsed_url.fragment):
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        # Optional semantic fields are accepted only when unique and bounded.
        locations = descendants(card, "jobLocation")
        dates = descendants(card, "datePosted")
        if len(locations) > 1 or len(dates) > 1:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        location = _plain(value(locations[0]), 1001) if locations else "Unknown"
        date_posted = _plain(value(dates[0]), 101) if dates else ""
        if len(location) > 1000 or len(date_posted) > 100:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        if identifier in identities or job_url in urls:
            raise SourceError("SOURCE_PAYLOAD_INVALID")
        identities.add(identifier)
        urls.add(job_url)
        postings.append({
            "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "description": description, "identifier": identifier,
            "url": job_url, "jobLocation": location, "datePosted": date_posted,
        })
        if len(postings) > _MAX_ITEMS_PER_PAGE:
            raise SourceError("BROWSER_ITEM_LIMIT")
    return postings


class BrowserCollection:
    """Configured JSON-LD browser source; no caller-controlled browser surface."""

    def __init__(self, tenant: str, *, check=None, trusted_origin: str | None = None,
                 request_timeout: int = 10, rate_limit: int = 60):
        if not isinstance(tenant, str) or not _TENANT.fullmatch(tenant):
            raise SourceError("SOURCE_INVALID_TENANT")
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise SourceError("SOURCE_INVALID_REQUEST_TIMEOUT")
        if type(rate_limit) is not int or not 1 <= rate_limit <= 600:
            raise SourceError("SOURCE_INVALID_RATE_LIMIT")
        self.tenant = tenant.casefold()
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.rate_limit = rate_limit
        self._rate_limit_lock = threading.Lock()
        self._last_request = None
        self.origin = _origin(trusted_origin) if trusted_origin is not None else _configured_origin(tenant)
        self.status = "NOT_CHECKED"

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.BROWSER,
                                  frozenset({SourceCapability.DISCOVERY}))

    def health(self):
        return self.status

    def _wait_for_rate_limit(self):
        """Admit each permitted document request under the configured source cap."""
        interval = 60.0 / self.rate_limit
        while True:
            self.check()
            with self._rate_limit_lock:
                now = time.monotonic()
                wait = (0 if self._last_request is None else
                        self._last_request + interval - now)
                if wait <= 0:
                    self._last_request = now
                    return
            remaining = getattr(self.check, "remaining_seconds", None)
            if callable(remaining):
                budget = remaining()
                if budget <= 0:
                    self.check()
                    raise SourceError("SOURCE_TIME_LIMIT")
                sleep_for = min(wait, _RATE_LIMIT_POLL_SECONDS, budget)
            else:
                sleep_for = min(wait, _RATE_LIMIT_POLL_SECONDS)
            time.sleep(sleep_for)

    def _fetch_document(self, url: str) -> tuple[bytes, str]:
        """Read one already-origin-checked document with byte and time ceilings."""
        if _origin_from_url(url) != self.origin:
            raise SourceError("SOURCE_REDIRECT_BLOCKED")
        remaining = getattr(self.check, "remaining_seconds")
        timeout = min(float(self.request_timeout), remaining())
        deadline = time.monotonic() + timeout

        def bounded_check():
            self.check()
            if time.monotonic() >= deadline:
                raise SourceError("SOURCE_TIME_LIMIT")

        bounded_check()
        def status_error(response):
            return SourceError("SOURCE_SERVER_ERROR" if response.status_code >= 500
                               else "SOURCE_UNAVAILABLE")

        client = SourceHttpClient(
            check=bounded_check,
            request_timeout=self.request_timeout,
            rate_limit=self.rate_limit,
            user_agent="MJobs-Discovery/1.0 read-only",
            accept="text/html,application/xhtml+xml",
            identity_encoding_only=True,
            max_body_bytes=MAX_DOCUMENT_BYTES,
            watcher_name="mjobs-browser-collection-cancellation",
            log_label="browser-collection",
            # Browser route admission is reserved before the request is
            # fulfilled, using the source's cancellation-aware rate gate.
            admit_rate_limit=False,
            policy=RequestPolicy(status_error=status_error),
        )
        try:
            with client:
                content_type = "text/html", "application/xhtml+xml"
                content, media_type = client.get_bytes_with_content_type(
                    url, content_type=content_type,
                    absolute_deadline=deadline,
                    response_chunk_size=_STREAM_CHUNK_BYTES,
                )
                bounded_check()
                return content, media_type
        except SourceError:
            raise

    def search(self) -> SearchBatch:
        if not callable(getattr(self.check, "consume_page", None)):
            raise SourceError("PAGE_BUDGET_REQUIRED")
        remaining = getattr(self.check, "remaining_seconds", None)
        if not callable(remaining):
            raise SourceError("TIME_BUDGET_REQUIRED")
        try:
            import playwright.sync_api  # Preserve the unavailable-runtime classification.
            from services.discovery.sources.browser_runtime import (
                bounded_playwright, CONTENT_SCRIPT, SCRIPTS_SCRIPT,
            )
        except ImportError:
            self.status = "BROWSER_RUNTIME_UNAVAILABLE"
            raise SourceError(self.status) from None

        budget = BrowserBudget(self.check, self.request_timeout)
        items: list[SourceItem] = []
        page_url = self.origin + "/"
        seen_urls = {page_url}
        routed_request_count = 0
        first_route_failure: SourceError | None = None
        fetch_permit_url: str | None = None
        first_company: SourceCompany | None = None
        complete_inventory = False
        # A renderer crash is only replayable when this adapter independently
        # observed Playwright's typed "crash" page event. Closed targets, generic
        # exceptions and message text never qualify, so the existing terminal
        # BROWSER_COLLECTION_FAILED behavior is preserved for those failures.
        # SOURCE_NETWORK_ERROR is the categorized transient code the read-only
        # worker retry policy already accepts; an uncategorized code would be
        # withheld as an unclassified collection boundary failure.
        page_crashed = False

        def record_page_crash(_page=None):
            nonlocal page_crashed
            page_crashed = True

        def refuse_crashed_page():
            if page_crashed and first_route_failure is None:
                self.status = BROWSER_PAGE_CRASH_CODE
                raise SourceError(self.status)

        try:
            with bounded_playwright(budget) as playwright:
                call = budget.call
                launch_timeout = max(1, min(
                    self.request_timeout * 1000, int(remaining() * 1000),
                ))
                browser = call(playwright.chromium, "launch", headless=True,
                                                     timeout=launch_timeout)
                try:
                    context = call(browser, "new_context",
                        # Inline page code may render structured job data, but
                        # every browser request still passes the one-document
                        # route guard below. Service workers and all subresources
                        # remain blocked; JavaScript does not grant network access.
                        service_workers="block", java_script_enabled=True,
                    )

                    def record_route_failure(failure: SourceError):
                        nonlocal first_route_failure
                        if first_route_failure is None:
                            first_route_failure = failure

                    def route_guard(route):
                        nonlocal routed_request_count, fetch_permit_url
                        request = route.request
                        request_url = request.url
                        routed_request_count += 1
                        if routed_request_count > MAX_ROUTED_REQUESTS:
                            record_route_failure(SourceError("SOURCE_BLOCKED"))
                            call(route, "abort", cleanup=True)
                            return
                        method = getattr(request, "method", "GET")
                        if _origin_from_url(request_url) != self.origin:
                            record_route_failure(SourceError("SOURCE_REDIRECT_BLOCKED"))
                            call(route, "abort", cleanup=True)
                            return
                        if method != "GET":
                            record_route_failure(SourceError("SOURCE_BLOCKED"))
                            call(route, "abort", cleanup=True)
                            return
                        if getattr(request, "resource_type", "document") != "document":
                            call(route, "abort", cleanup=True)
                            return
                        is_navigation = getattr(request, "is_navigation_request", None)
                        frame = getattr(request, "frame", None)
                        if (not callable(is_navigation) or not is_navigation()
                                or frame is None or getattr(frame, "parent_frame", None) is not None
                                or request_url != page_url
                                or fetch_permit_url != request_url):
                            record_route_failure(SourceError("SOURCE_BLOCKED"))
                            call(route, "abort", cleanup=True)
                            return
                        # The page permit is one-use and is consumed before source I/O.
                        fetch_permit_url = None
                        try:
                            self._wait_for_rate_limit()
                            body, media_type = self._fetch_document(request_url)
                            call(route, "fulfill",
                                status=200,
                                headers={"content-type": media_type,
                                         "content-length": str(len(body)),
                                         "cache-control": "no-store"},
                                body=body,
                            )
                        except SourceError as failure:
                            record_route_failure(failure)
                            call(route, "abort", cleanup=True)
                        except Exception as failure:
                            from services.agents.registry import AgentToolError
                            from workers.operations import (
                                OperationCancelled, OperationControlUnavailable,
                                OperationTimedOut,
                            )
                            if isinstance(failure, (AgentToolError, OperationCancelled,
                                                    OperationControlUnavailable, OperationTimedOut)):
                                _close_without_masking_control(
                                    lambda: call(route, "abort", cleanup=True))
                                raise
                            record_route_failure(SourceError("SOURCE_NETWORK_ERROR"))
                            call(route, "abort", cleanup=True)

                    call(context, "route", "**/*", route_guard)
                    route_web_socket = getattr(context, "route_web_socket", None)
                    if not callable(route_web_socket):
                        raise SourceError("BROWSER_RUNTIME_UNAVAILABLE")

                    def block_web_socket(web_socket):
                        nonlocal routed_request_count
                        routed_request_count += 1
                        record_route_failure(SourceError("SOURCE_BLOCKED"))
                        call(web_socket, "close", code=1008, reason="read-only collection", cleanup=True)

                    call(context, "route_web_socket", "**/*", block_web_socket)
                    page = call(context, "new_page")
                    subscribe = getattr(page, "on", None)
                    if callable(subscribe):
                        subscribe("crash", record_page_crash)
                    try:
                        for _ in range(_MAX_PAGES):
                            self.check()
                            self.check.consume_page()
                            fetch_permit_url = page_url
                            timeout_ms = max(1, min(
                                self.request_timeout * 1000,
                                int(remaining() * 1000),
                            ))
                            page.set_default_timeout(timeout_ms)
                            page.set_default_navigation_timeout(timeout_ms)
                            try:
                                response = call(page, "goto", page_url, wait_until="domcontentloaded",
                                                     timeout=timeout_ms)
                            finally:
                                fetch_permit_url = None
                            self.check()
                            refuse_crashed_page()
                            if first_route_failure is not None:
                                raise first_route_failure
                            if response is None or response.status >= 400:
                                raise SourceError("BROWSER_PAGE_UNAVAILABLE")
                            timeout_ms = max(1, min(
                                self.request_timeout * 1000,
                                int(remaining() * 1000),
                            ))
                            page.set_default_timeout(timeout_ms)
                            page.set_default_navigation_timeout(timeout_ms)
                            content = call(page, "evaluate", CONTENT_SCRIPT, MAX_DOCUMENT_BYTES)
                            refuse_crashed_page()
                            if (not isinstance(content, str)
                                    or len(content.encode("utf-8")) > MAX_DOCUMENT_BYTES):
                                raise SourceError("BROWSER_PAGE_TOO_LARGE")
                            script_values = call(page, "evaluate", SCRIPTS_SCRIPT, _MAX_JSON_LD_CHARS)
                            if script_values is None:
                                raise SourceError("BROWSER_ARTIFACT_TOO_LARGE")
                            self.check()
                            refuse_crashed_page()
                            page_postings = []
                            malformed_json_ld = False
                            total_json_chars = 0
                            for script in script_values[:64]:
                                self.check()
                                if not isinstance(script, str):
                                    continue
                                total_json_chars += len(script)
                                if total_json_chars > _MAX_JSON_LD_CHARS:
                                    raise SourceError("BROWSER_ARTIFACT_TOO_LARGE")
                                try:
                                    page_postings.extend(_job_postings(json.loads(script)))
                                except (TypeError, ValueError):
                                    malformed_json_ld = True
                            if malformed_json_ld:
                                raise SourceError("SOURCE_PAYLOAD_INVALID")
                            if not page_postings:
                                page_postings = _semantic_job_postings(
                                    content, page_url, self.origin,
                                )
                            if not page_postings:
                                # With scripts disabled, a dynamic shell (or an
                                # unsupported document) is not evidence of an
                                # empty inventory. Never retire known jobs on
                                # the strength of an uninterpreted page.
                                raise SourceError("SOURCE_PAYLOAD_INVALID")
                            if len(page_postings) > _MAX_ITEMS_PER_PAGE:
                                raise SourceError("BROWSER_ITEM_LIMIT")
                            for posting in page_postings:
                                # Parsing a bounded JSON-LD payload can still
                                # take measurable time. Recheck the operation
                                # control while shaping results so an expired
                                # run cannot continue importing the remainder.
                                self.check()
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
                            next_link = page.locator('a[rel="next"]')
                            next_count = call(next_link, "count")
                            if next_count == 0:
                                complete_inventory = True
                                break
                            if next_count != 1:
                                raise SourceError("SOURCE_CHANGED")
                            next_href = call(next_link, "get_attribute", "href", timeout=timeout_ms)
                            if not isinstance(next_href, str) or not next_href.strip():
                                raise SourceError("SOURCE_CHANGED")
                            next_url = urldefrag(_join_url(page.url, next_href)).url
                            if _origin_from_url(next_url) != self.origin or next_url in seen_urls:
                                raise SourceError("SOURCE_CHANGED")
                            seen_urls.add(next_url)
                            page_url = next_url
                        else:
                            raise SourceError("PAGE_BUDGET_EXHAUSTED")
                    finally:
                        _close_without_masking_control(lambda: call(context, "close", cleanup=True))
                finally:
                    _close_without_masking_control(lambda: call(browser, "close", cleanup=True))
            if first_route_failure is not None:
                raise first_route_failure
            refuse_crashed_page()
            self.status = "HEALTHY"
            return SearchBatch(endpoint=self.origin + "/", items=tuple(items),
                               source_company=first_company,
                               complete_inventory=complete_inventory)
        except SourceError as failure:
            self.status = failure.code
            raise
        except Exception as failure:
            from services.agents.registry import AgentToolError
            from workers.operations import OperationCancelled, OperationControlUnavailable, OperationTimedOut
            if isinstance(failure, AgentToolError):
                self.status = failure.code
                raise
            if isinstance(failure, (OperationCancelled, OperationControlUnavailable, OperationTimedOut)):
                self.status = getattr(failure, "code", "OPERATION_INTERRUPTED")
                raise
            if first_route_failure is not None:
                self.status = first_route_failure.code
                raise first_route_failure from None
            refuse_crashed_page()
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
