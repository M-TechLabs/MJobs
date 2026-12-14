"""Bounded, read-only YubHub job discovery.

Search is one fixed public JSON request. Provider employer labels and links are
untrusted observations; they do not establish a verified employer identity.
This adapter never submits applications or follows response-selected URLs.
"""
from __future__ import annotations

import ipaddress
import logging
import math
import re
import threading
import time
from urllib.parse import urlsplit

import httpx

from services.discovery.search_semantics import (
    classify_location, normalize_employment_type, normalize_experience_level,
    normalize_title, parse_salary,
)
from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from services.discovery.sources.structured_text import structured_text

API_URL = "https://api.yubhub.co/search?q=Backend+Engineer&perPage=10&country=US&arrangement=remote"
ATTRIBUTION_URL = "https://yubhub.co"
MAX_RESPONSE_BYTES = 1_500_000
MAX_DETAIL_RESPONSE_BYTES = 256 * 1024
MAX_PAGE_ITEMS = 10
MAX_DETAIL_ITEMS = 10
_DETAIL_STOP_CODES = frozenset({
    "SOURCE_TIME_LIMIT", "SOURCE_TIMEOUT", "SOURCE_NETWORK_ERROR",
    "SOURCE_SERVER_ERROR", "SOURCE_UNAVAILABLE", "SOURCE_RATE_LIMITED",
    "SOURCE_PAYLOAD_LIMIT", "SOURCE_REDIRECT_BLOCKED",
})
_LOGGER = logging.getLogger("mjobs.discovery.sources.yubhub")
POLL_INTERVAL = 0.05
_JOB_ID = re.compile(r"job_[A-Za-z0-9-]{1,80}\Z")
_COMPANY_KEY = re.compile(r"[^a-z0-9]+")


def _invalid_json_constant(_value):
    raise ValueError()


def _finite_json_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError()
    return result


def _label(value, *, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise SourceError("SOURCE_INVALID_JOB")
    cleaned = " ".join(structured_text(value).split())
    if not cleaned:
        raise SourceError("SOURCE_INVALID_JOB")
    return cleaned


def _optional_text(value, *, limit=1000):
    if not isinstance(value, str):
        return ""
    return " ".join(structured_text(value[:limit]).split())


def _skill_list(value):
    if not isinstance(value, list):
        return []
    skills = []
    for item in value[:100]:
        if isinstance(item, str) and item.strip() and len(item) <= 200:
            cleaned = " ".join(structured_text(item).split())
            if cleaned and cleaned not in skills:
                skills.append(cleaned)
    return skills


def _native_id(raw):
    if not isinstance(raw, dict):
        raise SourceError("SOURCE_INVALID_JOB")
    value = raw.get("id")
    if not isinstance(value, str) or len(value) > 84 or not _JOB_ID.fullmatch(value):
        raise SourceError("SOURCE_INVALID_JOB")
    return value


def _safe_application_url(raw):
    value = raw.get("source_url")
    if (not isinstance(value, str) or len(value) > 2048 or "\\" in value
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise SourceError("SOURCE_INVALID_JOB")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme != "https" or not host or parsed.username is not None
                or parsed.password is not None or parsed.port is not None
                or parsed.fragment):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError()
        if host.casefold() in {"localhost", "localhost.localdomain"} or "." not in host:
            raise ValueError()
    except ValueError:
        raise SourceError("SOURCE_INVALID_JOB") from None
    return value


def company_identity(raw):
    """Use the provider's employer name only as an unverified grouping hint."""
    native_id = _native_id(raw)
    name = _label(raw.get("company"), limit=1000)
    key = _COMPANY_KEY.sub("-", name.casefold()).strip("-")[:160] or native_id
    return SourceCompany(
        identity_parts=("yubhub", key),
        name=name,
        # This is the data provider's domain, not an asserted employer domain.
        domain="yubhub.co",
    )


def listing_url(raw):
    """Return the documented provider detail URL for a validated native ID."""
    return f"https://api.yubhub.co/stats/job/{_native_id(raw)}"


def _supports_detail(raw):
    """Allow detail reads for any safe published application URL."""
    try:
        _safe_application_url(raw)
    except (SourceError, ValueError):
        return False
    return True


def _detail_record(payload):
    if not isinstance(payload, dict):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    record = data.get("job", data)
    if not isinstance(record, dict):
        raise SourceError("SOURCE_PAYLOAD_INVALID")
    return record


def _verified_detail(search_row, payload):
    detail = _detail_record(payload)
    # Every identity element must match byte-for-byte before detail can enrich
    # a search result. No normalized-name matching is permitted here.
    for key in ("id", "company", "title", "source_url"):
        if (not isinstance(search_row.get(key), str)
                or not isinstance(detail.get(key), str)
                or detail[key] != search_row[key]):
            raise SourceError("SOURCE_DETAIL_IDENTITY_MISMATCH")
    return detail


class YubHub:
    def __init__(self, tenant="default", transport=None, check=None,
                 request_timeout=10, rate_limit=20, concurrency=1):
        if not isinstance(tenant, str) or tenant.strip().casefold() != "default":
            raise ValueError("SOURCE_INVALID_TENANT")
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise ValueError("SOURCE_INVALID_REQUEST_TIMEOUT")
        # The provider documents 30/minute; leave headroom for other clients.
        if type(rate_limit) is not int or not 1 <= rate_limit <= 30:
            raise ValueError("SOURCE_INVALID_RATE_LIMIT")
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ValueError("SOURCE_INVALID_CONCURRENCY")
        self.tenant = "default"
        self.transport = transport
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.rate_limit = rate_limit
        self.concurrency = concurrency
        self._request_slots = threading.BoundedSemaphore(concurrency)
        self._rate_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._last_request = None
        self.status = "NOT_CHECKED"

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.PUBLIC_JSON, frozenset({
            SourceCapability.DISCOVERY,
        }))

    def health(self):
        with self._status_lock:
            return self.status

    def _set_status(self, status):
        with self._status_lock:
            self.status = status

    def _wait_for_rate_limit(self):
        interval = 60.0 / self.rate_limit
        with self._rate_lock:
            current = time.monotonic()
            scheduled = (current if self._last_request is None else
                         max(current, self._last_request + interval))
            self._last_request = scheduled
        while True:
            self.check()
            delay = scheduled - time.monotonic()
            if delay <= 0:
                return
            time.sleep(min(delay, POLL_INTERVAL))

    def _new_http_client(self, max_response_bytes, *, pool=False, check=None):
        return SourceHttpClient(
            transport=self.transport, check=self.check if check is None else check,
            request_timeout=self.request_timeout, rate_limit=self.rate_limit,
            user_agent="MJobs-Discovery/1.0", accept="application/json",
            max_body_bytes=max_response_bytes,
            watcher_name="mjobs-yubhub-cancellation", log_label="yubhub",
            admit_rate_limit=False, pool=pool)

    def _close_search_client(self, client):
        try:
            client.close()
        except BaseException:
            # Keep cleanup diagnostics fixed and never replace search outcomes.
            try:
                _LOGGER.warning("yubhub_search_http_close_failed")
            except BaseException:
                pass

    def _request(self, url=None, *, max_response_bytes=MAX_RESPONSE_BYTES,
                 _http_client=None):
        if url is None:
            url = API_URL
        try:
            parsed_target = urlsplit(url)
            allowed_path = (url == API_URL or (
                parsed_target.scheme == "https" and parsed_target.hostname == "api.yubhub.co"
                and parsed_target.port is None and parsed_target.username is None
                and parsed_target.password is None
                and re.fullmatch(r"/stats/job/job_[A-Za-z0-9-]{1,80}", parsed_target.path)
                and not parsed_target.query and not parsed_target.fragment
            ))
        except ValueError:
            allowed_path = False
        if not allowed_path:
            raise SourceError("SOURCE_REDIRECT_BLOCKED")
        self.check()
        while not self._request_slots.acquire(timeout=POLL_INTERVAL):
            self.check()
        try:
            if self.transport is None:
                self._wait_for_rate_limit()
            budget = float(self.request_timeout)
            remaining = getattr(self.check, "remaining_seconds", None)
            if callable(remaining):
                budget = min(budget, remaining())
            deadline = time.monotonic() + budget

            def bounded_check():
                self.check()
                if time.monotonic() >= deadline:
                    raise SourceError("SOURCE_TIME_LIMIT")

            bounded_check()
            client = (_http_client if _http_client is not None else
                      self._new_http_client(max_response_bytes, check=bounded_check))
            return client.get_json(
                url, poll_interval=POLL_INTERVAL, content_type="application/json",
                parse_constant=_invalid_json_constant, parse_float=_finite_json_float,
                absolute_deadline=deadline)
        except SourceError as failure:
            self._set_status(failure.code)
            raise
        except httpx.TimeoutException:
            self.check()
            self._set_status("SOURCE_TIMEOUT")
            raise SourceError("SOURCE_TIMEOUT", retry_seconds=120) from None
        except httpx.HTTPError:
            self.check()
            self._set_status("SOURCE_NETWORK_ERROR")
            raise SourceError("SOURCE_NETWORK_ERROR", retry_seconds=120) from None
        finally:
            if _http_client is None and "client" in locals():
                self._close_search_client(client)
            self._request_slots.release()

    def search(self):
        """Read only the configured page; response links are never followed."""
        # Only the existing same-origin detail reads share a pool. The listing
        # keeps its original one-request client and byte limit.
        detail_client = None
        try:
            payload = self._request()
            rows = payload.get("data", {}).get("jobs") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > MAX_PAGE_ITEMS:
                raise SourceError("SOURCE_PAYLOAD_INVALID")
            items = []
            for raw in rows:
                self.check()
                company = company_identity(raw)
                _safe_application_url(raw)
                items.append(SourceItem(raw, company))
            # Detail enrichment is deliberately bounded and deterministic.
            # Every safe published application URL is eligible, while all
            # requests remain on YubHub's API origin and the cap is ten.
            detail_count = 0
            stop_details = False
            enriched_items = []
            for item in items:
                self.check()
                if not stop_details and detail_count < MAX_DETAIL_ITEMS and _supports_detail(item.raw):
                    detail_count += 1
                    detail_raw = None
                    try:
                        if self.transport is None and detail_client is None:
                            detail_client = self._new_http_client(
                                MAX_DETAIL_RESPONSE_BYTES, pool=True,
                            )
                        detail_raw = _verified_detail(
                            item.raw, self._request(
                                listing_url(item.raw),
                                max_response_bytes=MAX_DETAIL_RESPONSE_BYTES,
                                _http_client=detail_client,
                            ))
                    except SourceError as failure:
                        if failure.code in _DETAIL_STOP_CODES:
                            stop_details = True
                        # Keep the search fields intact and mark their limited
                        # scope instead of treating an unverified detail as fact.
                        detail_raw = None
                    raw = dict(item.raw)
                    raw["yubhub_detail"] = (
                        detail_raw if detail_raw is not None else {
                            "scope": "search_metadata_only",
                            "status": "UNAVAILABLE_OR_UNVERIFIED",
                        }
                    )
                    enriched_items.append(SourceItem(raw, item.company))
                else:
                    enriched_items.append(item)
            items = enriched_items
            self.check()
        except SourceError as failure:
            self._set_status(failure.code)
            raise
        else:
            self._set_status("HEALTHY")
            return SearchBatch(endpoint=API_URL, items=tuple(items), source_company=None,
                               complete_inventory=False)
        finally:
            if detail_client is not None:
                self._close_search_client(detail_client)

    def fetch(self, job_id):
        raise SourceError("SOURCE_UNSUPPORTED")

    def normalize(self, raw):
        company = company_identity(raw)
        native_id = _native_id(raw)
        application_url = _safe_application_url(raw)
        title = _label(raw.get("title"), limit=5000)[:500]
        location = _optional_text(raw.get("location")) or "Unknown"
        arrangement = _optional_text(raw.get("work_arrangement"), limit=200)
        experience_raw = _optional_text(raw.get("experience_level"), limit=200)
        category = _optional_text(raw.get("category"), limit=200)
        industry = _optional_text(raw.get("industry"), limit=200)
        salary_range = _optional_text(raw.get("salary_range"), limit=500)
        detail = raw.get("yubhub_detail")
        if isinstance(detail, dict) and detail.get("id") is not None:
            detail = _verified_detail(raw, {"data": {"job": detail}})
        else:
            detail = None
        description_value = (detail.get("description") if detail else None) or raw.get("description")
        if isinstance(description_value, str) and description_value.strip():
            description = structured_text(description_value)[:50000]
            description_scope = "provider_detail_description" if detail else "provider_full_description"
        else:
            details = [f"{label}: {value}" for label, value in (
                ("Employer", company.name), ("Location", location),
                ("Work arrangement", arrangement), ("Experience level", experience_raw),
                ("Salary range", salary_range), ("Category", category), ("Industry", industry),
            ) if value and value != "Unknown"]
            description = ". ".join(details)[:4000]
            description_scope = "provider_listing_metadata_summary"
        location_facts = classify_location(location, arrangement)
        title_info = normalize_title(title)
        experience = normalize_experience_level(experience_raw or title)
        salary = parse_salary(salary_range, "SOURCE_PROVIDED")
        required_skills = _skill_list(detail.get("required_skills")) if detail else []
        preferred_skills = _skill_list(detail.get("preferred_skills")) if detail else []
        if detail and isinstance(detail.get("skills"), dict):
            required_skills = required_skills or _skill_list(detail["skills"].get("required"))
            preferred_skills = preferred_skills or _skill_list(detail["skills"].get("preferred"))
        all_skills = list(dict.fromkeys(required_skills + preferred_skills))
        return {
            "requisition": native_id,
            "title": title,
            "description": description,
            "skills": all_skills,
            "location": location,
            "remote_type": location_facts["remote_type"],
            "application_url": application_url,
            "attributes": {
                "provider": "yubhub",
                "tenant": self.tenant,
                "company_name": company.name[:200],
                "native_posting_id": native_id,
                "native_job_id": native_id,
                "provider_listing_url": listing_url(raw),
                "source_attribution": {
                    "name": "Data by YubHub",
                    "url": ATTRIBUTION_URL,
                    "license": "CC BY 4.0",
                    "license_url": "https://creativecommons.org/licenses/by/4.0/",
                },
                "lifecycle_claim": "POSSIBLY_ACTIVE",
                "description_scope": description_scope,
                "required_skills": required_skills,
                "preferred_skills": preferred_skills,
                "work_arrangement_raw": arrangement,
                "experience_level_raw": experience_raw,
                "experience_level": experience["level"],
                "normalized_title": title_info["normalized_title"],
                "title_family": title_info["title_family"],
                "category": category or None,
                "industry": industry or None,
                "salary_min": salary["salary_min"],
                "salary_max": salary["salary_max"],
                "salary_period": salary["salary_period"],
                "salary_currency": salary["currency"],
                "salary_source": salary["salary_source"],
                "salary_raw": salary_range or None,
                "reported_posted_at": None,
                "reported_posted_at_raw": None,
                "provider_enriched_at_raw": raw.get("enriched_at"),
                "remote_regions": location_facts["remote_regions"],
                "country": location_facts["country"],
                "state": location_facts["state"],
                "city": location_facts["city"],
                "submission_capability": "MANUAL_ONLY",
                "fictional": False,
                "application_url_status": "PROVIDER_SUPPLIED",
            },
        }
