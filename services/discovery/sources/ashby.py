"""Bounded public Ashby job-board inventory; unauthenticated GET only."""
import hashlib
import re
from urllib.parse import urlsplit

from services.discovery.sources.contract import SearchBatch, SourceCompany, SourceItem
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse


HOST = "api.ashbyhq.com"
BOARD_HOST = "jobs.ashbyhq.com"
_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_JOB_LIMIT = 1000


def tenant_identifier(value):
    if not isinstance(value, str) or not _TENANT.fullmatch(value):
        raise ValueError("SOURCE_INVALID_TENANT")
    return value.casefold()


def endpoint(tenant):
    return f"https://{HOST}/posting-api/job-board/{tenant_identifier(tenant)}"


def _board_url(value, tenant):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname != BOARD_HOST
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.query or parsed.fragment
                or "\\" in value):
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


class Ashby(Greenhouse):
    """Collect only listed jobs from Ashby's documented public posting API."""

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
        job_url = _board_url(raw.get("jobUrl"), self.tenant)
        apply_url = _board_url(raw.get("applyUrl"), self.tenant)
        if not job_url or not apply_url:
            raise SourceError("SOURCE_INVALID_JOB")
        job_path = urlsplit(job_url).path.rstrip("/")
        apply_path = urlsplit(apply_url).path.rstrip("/")
        if apply_path not in {job_path, job_path + "/application"}:
            raise SourceError("SOURCE_INVALID_JOB")
        if type(raw.get("isListed")) is not bool:
            raise SourceError("SOURCE_INVALID_JOB")
        mapped = {
            "id": _native_id(job_url), "title": raw.get("title"),
            "content": raw.get("descriptionHtml") or raw.get("descriptionPlain") or "",
            "location": {"name": raw.get("location") or "Unknown"},
            "absolute_url": apply_url,
            "first_published_at": raw.get("publishedAt"),
        }
        result = super().normalize(mapped)
        result["requisition"] = job_url.rsplit("/", 1)[-1]
        result["attributes"].update({
            "provider": "ashby", "tenant": self.tenant,
            "native_job_id": job_url.rsplit("/", 1)[-1],
            "native_posting_id": job_url,
            "workplace_type": raw.get("workplaceType") if isinstance(raw.get("workplaceType"), str) else None,
            "department": raw.get("department") if isinstance(raw.get("department"), str) else None,
            "team": raw.get("team") if isinstance(raw.get("team"), str) else None,
        })
        return result

    def search(self):
        if self.concurrency == 1 and self.transport is None:
            with self._request_client_scope():
                return self._search_inventory()
        return self._search_inventory()

    def _search_inventory(self):
        self._reset_request_status()
        payload = self._get("")
        if not isinstance(payload, dict) or payload.get("apiVersion") != "1" or not isinstance(payload.get("jobs"), list):
            raise SourceError("SOURCE_INVALID_FORMAT")
        rows = payload["jobs"]
        if len(rows) > _JOB_LIMIT:
            raise SourceError("SOURCE_JOB_LIMIT")
        company_name = self.tenant
        items = []
        seen = set()
        for raw in rows:
            if not isinstance(raw, dict):
                raise SourceError("SOURCE_INVALID_JOB")
            if raw.get("isListed") is False:
                continue
            normalized = self.normalize(raw)
            requisition = normalized["requisition"]
            if requisition in seen:
                raise SourceError("SOURCE_DUPLICATE_JOB_ID")
            seen.add(requisition)
            items.append(SourceItem(raw, SourceCompany(("ashby", self.tenant), company_name,
                                                       f"https://{BOARD_HOST}/{self.tenant}")))
        company = SourceCompany(("ashby", self.tenant), company_name,
                                f"https://{BOARD_HOST}/{self.tenant}")
        return SearchBatch(endpoint(self.tenant), tuple(items), company, complete_inventory=True)

    def fetch(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
            raise ValueError("SOURCE_INVALID_JOB_ID")
        batch = self.search()
        for item in batch.items:
            if self.normalize(item.raw)["requisition"] == job_id:
                return item.raw
        raise SourceError("SOURCE_JOB_NOT_FOUND")
