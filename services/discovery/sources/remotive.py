"""Documented public GET adapter for Remotive. No credentials or application submission."""
from html import unescape
import re
import threading
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import SourceHttpClient
from services.discovery.sources.structured_text import structured_text

from services.discovery.sources.contract import (
    CollectionStrategy, SearchBatch, SourceCapabilities, SourceCapability,
    SourceCompany, SourceItem,
)
from services.discovery.search_semantics import (
    classify_location, normalize_employment_type, normalize_experience_level, normalize_title,
    parse_education_requirement, parse_salary, parse_timestamp,
)
from services.discovery.skill_taxonomy import extract_skills
from services.discovery.requirement_parsers import parse_job_requirements
from services.discovery.negative_filters import parse_negative_conditions

HOST = "https://remotive.com"
API_URL = "https://remotive.com/api/remote-jobs"
CANCELLATION_POLL_INTERVAL = 0.05
MAX_CANDIDATE_LOCATION_EVIDENCE_CHARS = 256
_STRUCTURED_LOCATION_ALIASES = {
    "us": "Remote USA",
    "u.s.": "Remote USA",
    "usa": "Remote USA",
    "u.s.a.": "Remote USA",
    "united states": "Remote USA",
    "united states of america": "Remote USA",
    "canada": "Remote Canada",
    "uk": "Remote UK",
    "united kingdom": "Remote UK",
    "worldwide": "Remote Worldwide",
    "global": "Remote Worldwide",
    "anywhere": "Remote Worldwide",
    "anywhere in the world": "Remote Worldwide",
}




def plain_text(value):
    value = str(value or "")[:500_000]
    for _ in range(2):
        value = unescape(value)
    parsed = BeautifulSoup(value, "html.parser")
    for element in parsed(["script", "style", "noscript"]):
        element.decompose()
    return parsed.get_text(" ", strip=True)


def _candidate_location_facts(value):
    """Use only a bounded, exact provider location value for region eligibility."""
    unknown = classify_location("Remote")
    if not isinstance(value, str) or len(value) > MAX_CANDIDATE_LOCATION_EVIDENCE_CHARS:
        return unknown

    location = " ".join(value.split()).casefold()
    if location.startswith("remote "):
        location = location[len("remote "):]
    if location.endswith(" only"):
        location = location[:-len(" only")]
    canonical_location = _STRUCTURED_LOCATION_ALIASES.get(location)
    if canonical_location is None:
        return unknown
    return classify_location(canonical_location)


def company_slug(name):
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").casefold()).strip("-")[:80] or "unknown"
    return slug


class Remotive:
    def __init__(self, tenant="default", transport=None, check=None, request_timeout=10, rate_limit=60, concurrency=1):
        self.tenant = str(tenant or "default").strip().casefold()
        if type(request_timeout) is not int or not 2 <= request_timeout <= 60:
            raise ValueError("SOURCE_INVALID_REQUEST_TIMEOUT")
        if type(rate_limit) is not int or not 1 <= rate_limit <= 600:
            raise ValueError("SOURCE_INVALID_RATE_LIMIT")
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ValueError("SOURCE_INVALID_CONCURRENCY")
        self.transport = transport
        self.check = check or (lambda: None)
        self.request_timeout = request_timeout
        self.rate_limit = rate_limit
        self.concurrency = concurrency
        self._status_lock = threading.Lock()
        self._request_failed = False
        self.status = "NOT_CHECKED"
        self._http = SourceHttpClient(
            transport=self.transport, check=self.check,
            request_timeout=self.request_timeout, rate_limit=self.rate_limit,
            watcher_name="mjobs-remotive-cancellation", log_label="remotive", pool=True,
        )

    def close(self):
        """Close the adapter-owned shared HTTP pool."""
        self._http.close()

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.PUBLIC_JSON, frozenset({
            SourceCapability.DISCOVERY, SourceCapability.JOB_DETAIL,
            SourceCapability.SALARY, SourceCapability.REMOTE_METADATA,
            SourceCapability.APPLICATION_REDIRECT,
        }))

    def health(self):
        with self._status_lock:
            return self.status

    def _reset_request_status(self):
        with self._status_lock:
            self.status = "NOT_CHECKED"
            self._request_failed = False

    def _request(self, params=None):
        self.check()
        try:
            payload = self._http.get_json(
                API_URL, params=params,
                poll_interval=CANCELLATION_POLL_INTERVAL,
            )
        except SourceError as failure:
            with self._status_lock:
                self.status = failure.code
                self._request_failed = True
            raise

        if (not isinstance(payload, dict) or "jobs" not in payload
                or not isinstance(payload["jobs"], list)):
            with self._status_lock:
                self.status = "SOURCE_PAYLOAD_INVALID"
                self._request_failed = True
            raise SourceError("SOURCE_PAYLOAD_INVALID")

        with self._status_lock:
            if not self._request_failed:
                self.status = "HEALTHY"

        return payload

    def search(self, category=None, search_term=None, limit=None):
        self._reset_request_status()
        params = {}
        if category:
            params["category"] = str(category).strip()
        if search_term:
            params["search"] = str(search_term).strip()
        if limit is not None:
            if type(limit) is not int or limit <= 0:
                raise ValueError("SOURCE_INVALID_LIMIT")
            params["limit"] = str(limit)

        payload = self._request(params=params or None)
        jobs = payload["jobs"]
        items = []
        for raw in jobs:
            if not isinstance(raw, dict):
                continue
            company_name = plain_text(raw.get("company_name") or "Unknown Company")
            slug = company_slug(company_name)
            company = SourceCompany(
                identity_parts=("remotive", slug),
                name=company_name,
                domain="https://remotive.com",
            )
            items.append(SourceItem(raw, company))
            if limit is not None and len(items) >= limit:
                break

        return SearchBatch(
            endpoint=API_URL,
            items=tuple(items),
            source_company=None,
            complete_inventory=False,
        )

    def fetch(self, job_id):
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("SOURCE_INVALID_JOB_ID")
        self._reset_request_status()
        batch = self.search()
        for item in batch.items:
            if item.raw.get("id") == job_id:
                self.normalize(item.raw)
                return item.raw
        raise SourceError("SOURCE_JOB_NOT_FOUND")

    def normalize(self, raw):
        if not isinstance(raw, dict) or type(raw.get("id")) not in (int, str):
            raise SourceError("SOURCE_INVALID_JOB")
        try:
            raw_id = str(raw["id"])
            native_id = (
                int(raw["id"])
                if isinstance(raw["id"], int) or raw_id.isdigit()
                else raw["id"]
            )
        except ValueError:
            # isdigit() includes characters int() cannot parse; Python also
            # limits integer conversions. Reject the posting, not its batch.
            raise SourceError("SOURCE_INVALID_JOB") from None
        if not raw_id.strip():
            raise SourceError("SOURCE_INVALID_JOB")
        if not isinstance(raw.get("title"), str) or not raw["title"].strip():
            raise SourceError("SOURCE_INVALID_JOB")

        title = plain_text(raw["title"])[:500]
        description = structured_text(raw.get("description"))[:50000]
        company_name = plain_text(raw.get("company_name") or "Unknown Company")[:200]
        candidate_location = raw.get("candidate_required_location")
        location_raw = plain_text(candidate_location or "Remote")[:1000]
        location_facts = _candidate_location_facts(candidate_location)

        tags = raw.get("tags") if isinstance(raw.get("tags"), list) else []
        tag_str = " ".join(str(t) for t in tags if isinstance(t, str))
        combined = f"{title} {description} {tag_str}"

        raw_type = str(raw.get("job_type") or "").replace("_", "-")
        employment_type = normalize_employment_type(raw_type or combined)
        experience = normalize_experience_level(title)
        title_info = normalize_title(title)
        education = parse_education_requirement(description)
        skill_data = extract_skills(combined)

        url = raw.get("url") if isinstance(raw.get("url"), str) else ""
        try:
            parsed = urlsplit(url)
            # Only the adapter's canonical HTTPS origin is provider-supplied.
            # Reject parser/browser ambiguities rather than repairing source data.
            if (parsed.scheme != "https" or parsed.hostname != "remotive.com"
                    or parsed.username is not None or parsed.password is not None
                    or parsed.port not in (None, 443)
                    or "\\" in url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)):
                url = ""
        except ValueError:
            url = ""

        salary_text = str(raw.get("salary") or "")
        salary = parse_salary(salary_text or description, "EMPLOYER_PROVIDED" if salary_text else "SOURCE_PROVIDED")

        reported = parse_timestamp(raw.get("publication_date"))
        requirements = parse_job_requirements(description)
        negative_conditions = parse_negative_conditions(description, requirements["clearance"])

        return {
            "requisition": str(native_id),
            "title": title,
            "description": description,
            "skills": skill_data["labels"],
            "location": location_raw,
            "remote_type": "REMOTE",
            "application_url": url,
            "attributes": {
                "provider": "remotive",
                "tenant": self.tenant,
                "company_name": company_name,
                "native_posting_id": native_id,
                "native_job_id": native_id,
                "lifecycle_claim": "ACTIVE",
                "category": raw.get("category"),
                "tags": tags,
                "employment_type": employment_type,
                "experience_level": experience["level"],
                "experience_level_raw": experience["raw"],
                "normalized_title": title_info["normalized_title"],
                "title_family": title_info["title_family"],
                "skill_ids": skill_data["ids"],
                "skill_mentions": skill_data["mentions"],
                "education_requirement": education["classification"],
                "education_requirement_raw": education["raw"],
                "experience_requirements": requirements["experience"],
                "certifications": requirements["certifications"],
                "clearance": requirements["clearance"],
                "work_authorization": requirements["work_authorization"],
                "negative_conditions": negative_conditions,
                "salary_min": salary["salary_min"],
                "salary_max": salary["salary_max"],
                "salary_period": salary["salary_period"],
                "salary_currency": salary["currency"],
                "salary_source": salary["salary_source"],
                "salary_raw": salary["salary_raw"],
                "reported_posted_at": reported.isoformat() if reported else None,
                "reported_posted_at_raw": raw.get("publication_date"),
                "remote_regions": location_facts["remote_regions"],
                "remote_indicated": True,
                "country": location_facts["country"],
                "state": location_facts["state"],
                "city": location_facts["city"],
                "skill_evidence": "description_mentions",
                "submission_capability": "MANUAL_ONLY",
                "fictional": False,
                "application_url_status": "PROVIDER_SUPPLIED" if url else "UNAVAILABLE",
            },
        }
