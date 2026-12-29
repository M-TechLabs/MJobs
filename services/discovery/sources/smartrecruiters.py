"""Bounded public SmartRecruiters Posting API collector; GET only."""
import hashlib
import re
from urllib.parse import urlsplit

from services.discovery.sources.contract import SearchBatch, SourceCompany, SourceItem
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse


HOST = "api.smartrecruiters.com"
BOARD_HOST = "jobs.smartrecruiters.com"
_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_PAGE_SIZE = 50
_JOB_LIMIT = 50


def tenant_identifier(value):
    if not isinstance(value, str) or not _TENANT.fullmatch(value):
        raise ValueError("SOURCE_INVALID_TENANT")
    return value.casefold()


def endpoint(tenant):
    return f"https://{HOST}/v1/companies/{tenant_identifier(tenant)}/postings"


def _board_url(value, tenant):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname not in {BOARD_HOST, "www.smartrecruiters.com"}
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.fragment or "\\" in value):
            return None
        parts = parsed.path.split("/")
        if len(parts) < 3 or parts[0] != "" or parts[1].casefold() != tenant:
            return None
        if any(part in {"", ".", ".."} for part in parts[1:]):
            return None
        return f"https://{BOARD_HOST}/{tenant}/" + "/".join(parts[2:])
    except (TypeError, ValueError):
        return None


def _native_id(value):
    return int.from_bytes(hashlib.sha256(value.encode("utf-8")).digest()[:7], "big") or 1


class SmartRecruiters(Greenhouse):
    """Read active company postings and their public details from the documented API."""

    def __init__(self, tenant, **kwargs):
        self.tenant = tenant_identifier(tenant)
        super().__init__(self.tenant, **kwargs)

    def _request_url(self, suffix):
        return endpoint(self.tenant) + suffix

    def _application_url(self, raw):
        return _board_url(raw.get("applyUrl") or raw.get("absolute_url"), self.tenant) or ""

    def normalize(self, raw):
        if not isinstance(raw, dict):
            raise SourceError("SOURCE_INVALID_JOB")
        job_id = raw.get("id")
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
            raise SourceError("SOURCE_INVALID_JOB")
        location = raw.get("location") or {}
        if not isinstance(location, dict):
            raise SourceError("SOURCE_INVALID_JOB_LOCATION")
        location_name = ", ".join(str(location.get(key, "")).strip()
                                   for key in ("city", "region", "country")
                                   if isinstance(location.get(key), str) and location.get(key).strip())
        sections = ((raw.get("jobAd") or {}).get("sections")
                    if isinstance(raw.get("jobAd"), dict) else {})
        if not isinstance(sections, dict):
            raise SourceError("SOURCE_INVALID_JOB")
        description_parts = []
        for key in ("jobDescription", "qualifications", "additionalInformation"):
            section = sections.get(key)
            if isinstance(section, dict) and isinstance(section.get("text"), str):
                description_parts.append(section["text"])
        mapped = {
            "id": _native_id(job_id), "title": raw.get("name"),
            "content": "\n".join(description_parts),
            "location": {"name": location_name or "Unknown"},
            "absolute_url": raw.get("applyUrl") or f"https://{BOARD_HOST}/{self.tenant}/{job_id}",
            "first_published_at": raw.get("releasedDate"),
        }
        company = raw.get("company")
        if isinstance(company, dict):
            company_identifier = company.get("identifier", self.tenant)
            if (not isinstance(company_identifier, str)
                    or company_identifier.casefold() != self.tenant):
                raise SourceError("COMPANY_ATS_JOB_TENANT_MISMATCH")
        result = super().normalize(mapped)
        result["requisition"] = job_id
        result["attributes"].update({
            "provider": "smartrecruiters", "tenant": self.tenant,
            "native_job_id": job_id, "native_posting_id": job_id,
        })
        return result

    def search(self):
        if self.concurrency == 1 and self.transport is None:
            with self._request_client_scope():
                return self._search_inventory()
        return self._search_inventory()

    def _search_inventory(self):
        self._reset_request_status()
        summaries = []
        offset = 0
        total = None
        while total is None or offset < total:
            payload = self._get("", {"limit": _PAGE_SIZE, "offset": offset})
            if (not isinstance(payload, dict) or not isinstance(payload.get("content"), list)
                    or type(payload.get("totalFound")) is not int
                    or type(payload.get("limit")) is not int or type(payload.get("offset")) is not int):
                raise SourceError("SOURCE_INVALID_FORMAT")
            if payload["limit"] <= 0 or payload["offset"] != offset or payload["totalFound"] < 0:
                raise SourceError("SOURCE_INVALID_FORMAT")
            if total is None:
                total = payload["totalFound"]
                if total > _JOB_LIMIT:
                    raise SourceError("SOURCE_JOB_LIMIT")
            elif payload["totalFound"] != total:
                raise SourceError("SOURCE_INVENTORY_CHANGED")
            rows = payload["content"]
            if len(rows) > _PAGE_SIZE or (total > offset and not rows):
                raise SourceError("SOURCE_INVALID_FORMAT")
            summaries.extend(rows)
            offset += len(rows)
            if offset > total:
                raise SourceError("SOURCE_INVALID_FORMAT")
            if not rows:
                break
        items = []
        seen = set()
        for row in summaries:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise SourceError("SOURCE_INVALID_JOB")
            job_id = row["id"]
            if job_id in seen:
                raise SourceError("SOURCE_DUPLICATE_JOB_ID")
            seen.add(job_id)
            raw = self._get("/" + job_id)
            if not isinstance(raw, dict) or raw.get("id") != job_id:
                raise SourceError("SOURCE_JOB_ID_MISMATCH")
            self.normalize(raw)
            company_data = raw.get("company") if isinstance(raw.get("company"), dict) else {}
            company = SourceCompany(("smartrecruiters", self.tenant),
                                    str(company_data.get("name") or self.tenant)[:200],
                                    f"https://{BOARD_HOST}/{self.tenant}")
            items.append(SourceItem(raw, company))
        company = (items[0].company if items else
                   SourceCompany(("smartrecruiters", self.tenant), self.tenant,
                                 f"https://{BOARD_HOST}/{self.tenant}"))
        return SearchBatch(endpoint(self.tenant), tuple(items), company, complete_inventory=True)

    def fetch(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
            raise ValueError("SOURCE_INVALID_JOB_ID")
        self._reset_request_status()
        raw = self._get("/" + job_id)
        if not isinstance(raw, dict) or raw.get("id") != job_id:
            raise SourceError("SOURCE_JOB_ID_MISMATCH")
        self.normalize(raw)
        return raw

    def search_posting(self, job_id):
        raw = self.fetch(job_id)
        company_data = raw.get("company") if isinstance(raw.get("company"), dict) else {}
        company = SourceCompany(("smartrecruiters", self.tenant),
                                str(company_data.get("name") or self.tenant)[:200],
                                f"https://{BOARD_HOST}/{self.tenant}")
        return SearchBatch(endpoint(self.tenant), (SourceItem(raw, company),), company)
