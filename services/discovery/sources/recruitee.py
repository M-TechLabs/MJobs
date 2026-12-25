"""Bounded public Recruitee tenant offer feed; GET only, no credentials."""
from datetime import datetime, timezone
import math
import re
from urllib.parse import urlsplit, urlunsplit

from services.discovery.sources.contract import SearchBatch, SourceCompany, SourceItem
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse, plain_text
from services.discovery.sources.structured_text import structured_text
from services.discovery.search_semantics import (
    classify_location, normalize_employment_type, normalize_experience_level,
    normalize_title, parse_education_requirement, parse_salary, parse_timestamp,
)
from services.discovery.skill_taxonomy import extract_skills
from services.discovery.requirement_parsers import parse_job_requirements
from services.discovery.negative_filters import parse_negative_conditions


_TENANT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_SLUG = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,118}[A-Za-z0-9])?\Z")
_RESERVED = frozenset({
    "www", "api", "app", "docs", "help", "status", "blog", "legal", "trust",
})
_JOB_LIMIT = 1000


def tenant_identity(value):
    if (not isinstance(value, str) or not _TENANT.fullmatch(value)
            or value.casefold() in _RESERVED):
        raise ValueError("SOURCE_INVALID_TENANT")
    return value.casefold()


def endpoint(tenant):
    return f"https://{tenant_identity(tenant)}.recruitee.com/api/offers"


def tenant_from_host(value):
    """Return the canonical tenant from one exact Recruitee tenant hostname."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("SOURCE_INVALID_TENANT")
    host = value.casefold()
    suffix = ".recruitee.com"
    if not host.endswith(suffix):
        raise ValueError("SOURCE_INVALID_TENANT")
    label = host[:-len(suffix)]
    if not label or "." in label:
        raise ValueError("SOURCE_INVALID_TENANT")
    return tenant_identity(label)


def listing_url(tenant, url):
    """Return a canonical sanitized URL only for this exact Recruitee tenant host."""
    canonical = tenant_identity(tenant)
    if not isinstance(url, str) or not url or len(url) > 2048:
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or parsed.query or parsed.fragment or "\\" in url
                or "%" in parsed.path or not parsed.hostname):
            return None
        if tenant_from_host(parsed.hostname) != canonical:
            return None
        path = parsed.path or "/"
        parts = path.split("/")
        if (not path.startswith("/") or path.startswith("//")
                or any(not part for part in parts[1:-1])
                or any(part in {".", ".."}
                       or any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
                       for part in parts)):
            return None
    except (TypeError, ValueError):
        return None
    return urlunsplit(
        ("https", f"{canonical}.recruitee.com", path, "", ""),
    )


def _request_endpoint(tenant):
    return endpoint(tenant) + "/"


def _timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = parse_timestamp(value)
    if parsed is not None:
        return parsed
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S UTC").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


def _salary_number(value):
    if type(value) in (int, float):
        return value if 0 <= value < 1e9 and math.isfinite(value) else None
    if isinstance(value, str) and re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?\Z", value.strip()):
        try:
            number = float(value.replace(",", ""))
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) and 0 <= number < 1e9 else None
    return None


def _employment_type(code, combined):
    value = str(code or "").casefold()
    if value.startswith(("fulltime", "full_time", "full-time")):
        return "FULL_TIME"
    if value.startswith(("parttime", "part_time", "part-time")):
        return "PART_TIME"
    if value.startswith(("intern", "internship")):
        return "INTERNSHIP"
    if value.startswith(("temporary", "temp")):
        return "TEMPORARY"
    if value.startswith(("contract", "freelance")):
        return "CONTRACT"
    return normalize_employment_type(str(code or "").replace("_", " ") + " " + combined)


class Recruitee(Greenhouse):
    """Read one public Recruitee tenant's published offers feed."""

    def __init__(self, tenant, **kwargs):
        canonical = tenant_identity(tenant)
        super().__init__(canonical, **kwargs)
        self.tenant = canonical

    def _request_url(self, suffix):
        return _request_endpoint(self.tenant) + suffix

    def search(self):
        if self.concurrency == 1 and self.transport is None:
            with self._request_client_scope():
                return self._search_inventory()
        return self._search_inventory()

    def _search_inventory(self):
        self._reset_request_status()
        payload = self._get("")
        if not isinstance(payload, dict) or not isinstance(payload.get("offers"), list):
            raise SourceError("SOURCE_INVALID_FORMAT")
        rows = payload["offers"]
        if len(rows) > _JOB_LIMIT:
            raise SourceError("SOURCE_JOB_LIMIT")
        company_name = ""
        for raw in rows:
            if isinstance(raw, dict):
                value = raw.get("company_name")
                if isinstance(value, str) and value.strip():
                    company_name = plain_text(value)[:200]
                    break
        company = SourceCompany(("recruitee", self.tenant),
                                company_name or self.tenant,
                                f"https://{self.tenant}.recruitee.com")
        items = []
        seen = set()
        for raw in rows:
            normalized = self.normalize(raw)
            identifier = normalized["requisition"]
            if identifier in seen:
                raise SourceError("SOURCE_DUPLICATE_JOB_ID")
            seen.add(identifier)
            items.append(SourceItem(raw, company))
        return SearchBatch(endpoint(self.tenant), tuple(items), company,
                           complete_inventory=True)

    def fetch(self, job_id):
        if isinstance(job_id, int) and not isinstance(job_id, bool) and job_id > 0:
            target_id, target_slug = job_id, None
        elif isinstance(job_id, str) and _SLUG.fullmatch(job_id):
            target_id, target_slug = None, job_id.casefold()
        else:
            raise ValueError("SOURCE_INVALID_JOB_ID")
        self._reset_request_status()
        batch = self.search()
        for item in batch.items:
            raw = item.raw
            if ((target_slug is not None
                 and isinstance(raw.get("slug"), str)
                 and raw["slug"].casefold() == target_slug)
                    or (target_id is not None and raw.get("id") == target_id)):
                self.normalize(raw)
                return raw
        raise SourceError("SOURCE_JOB_NOT_FOUND")

    def _application_url(self, raw, slug):
        canonical = f"https://{self.tenant}.recruitee.com/o/{slug}"
        candidates = [raw.get(key) for key in ("careers_url", "careers_apply_url")
                      if raw.get(key) not in (None, "")]
        if not candidates:
            return "", "UNAVAILABLE"
        for candidate in candidates:
            try:
                if (not isinstance(candidate, str) or not candidate
                        or len(candidate) > 2048
                        or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate)):
                    raise ValueError()
                parsed = urlsplit(candidate)
                if (parsed.scheme != "https" or parsed.username is not None
                        or parsed.password is not None or parsed.port not in (None, 443)
                        or parsed.fragment or "\\" in candidate):
                    raise ValueError()
                if parsed.hostname != f"{self.tenant}.recruitee.com":
                    raise ValueError()
                parts = parsed.path.strip("/").split("/")
                if len(parts) not in (2, 4) or parts[0] != "o":
                    raise ValueError()
                if (len(parts) == 4 and parts[2:] != ["c", "new"]):
                    raise ValueError()
                if parts[1].casefold() != slug:
                    raise ValueError()
            except (TypeError, ValueError):
                if self._authoritative_tenant_binding:
                    raise SourceError("COMPANY_ATS_JOB_TENANT_MISMATCH") from None
                return "", "UNAVAILABLE"
        return canonical, "PROVIDER_SUPPLIED"

    def normalize(self, raw):
        if not isinstance(raw, dict):
            raise SourceError("SOURCE_INVALID_JOB")
        title_raw, slug_raw, identifier = raw.get("title"), raw.get("slug"), raw.get("id")
        if (not isinstance(title_raw, str) or not title_raw.strip()
                or not isinstance(slug_raw, str) or not _SLUG.fullmatch(slug_raw)
                or type(identifier) is not int or identifier <= 0):
            raise SourceError("SOURCE_INVALID_JOB")
        status = raw.get("status")
        if status is not None and (not isinstance(status, str)
                                   or status.casefold() != "published"):
            raise SourceError("SOURCE_INVALID_JOB")
        slug = slug_raw.casefold()
        title = plain_text(title_raw)[:500]
        if not title:
            raise SourceError("SOURCE_INVALID_JOB")
        description_parts = []
        for key in ("description", "requirements", "highlight"):
            value = raw.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                raise SourceError("SOURCE_INVALID_JOB")
            description_parts.append(value[:500_000])
        description = structured_text(" ".join(description_parts))[:50000]
        location_raw = raw.get("location")
        if location_raw is not None and not isinstance(location_raw, str):
            raise SourceError("SOURCE_INVALID_JOB_LOCATION")
        location = plain_text(location_raw)[:1000] if isinstance(location_raw, str) else ""
        locations_raw = raw.get("locations")
        if locations_raw is not None and not isinstance(locations_raw, list):
            raise SourceError("SOURCE_INVALID_JOB_LOCATION")
        if not location.strip() and isinstance(locations_raw, list):
            names = []
            for entry in locations_raw[:5]:
                if isinstance(entry, dict):
                    name = entry.get("name")
                    if isinstance(name, str) and name.strip():
                        names.append(" ".join(name.split()))
                    else:
                        joined = ", ".join(
                            " ".join(value.split())
                            for value in (entry.get("city"), entry.get("state"),
                                          entry.get("country"))
                            if isinstance(value, str) and value.strip())
                        if joined:
                            names.append(joined)
            location = "; ".join(names)
        if not location.strip():
            parts = []
            for key in ("city", "state_name", "country"):
                value = raw.get(key)
                if isinstance(value, str) and value.strip():
                    parts.append(" ".join(value.split()))
            location = ", ".join(parts)
        location = plain_text(location)[:1000] or "Unknown"
        facts = classify_location(location, description)
        remote_type = facts["remote_type"]
        remote_indicated = facts["remote_indicated"]
        if raw.get("remote") is True:
            remote_type = "REMOTE"
            remote_indicated = True
        elif raw.get("hybrid") is True:
            remote_type = "HYBRID"
        elif raw.get("on_site") is True:
            remote_type = "ONSITE"
        employment_code = raw.get("employment_type_code")
        if employment_code is not None and not isinstance(employment_code, str):
            raise SourceError("SOURCE_INVALID_JOB")
        employment_type = _employment_type(
            employment_code, title + " " + description)
        experience = normalize_experience_level(title)
        title_info = normalize_title(title)
        education = parse_education_requirement(description)
        skill_data = extract_skills(title + " " + description)
        url, url_status = self._application_url(raw, slug)
        salary = parse_salary(description, "EMPLOYER_PROVIDED")
        explicit = raw.get("salary")
        if isinstance(explicit, dict):
            low = _salary_number(explicit.get("min"))
            high = _salary_number(explicit.get("max"))
            interval = str(explicit.get("period") or "").casefold()
            period = ({"hour": "HOUR", "hourly": "HOUR", "year": "YEAR",
                       "annual": "YEAR", "yearly": "YEAR"}.get(interval, "UNKNOWN"))
            if ((low is None or high is None or low <= high)
                    and (low is not None or high is not None)):
                raw_salary = {"min": low, "max": high, "period": interval[:32] or None,
                              "currency": str(explicit.get("currency") or "")[:8] or None}
                salary = {"salary_min": low, "salary_max": high,
                          "salary_period": period,
                          "currency": raw_salary["currency"],
                          "salary_source": "EMPLOYER_PROVIDED",
                          "salary_raw": raw_salary}
        reported_raw = raw.get("published_at")
        reported = _timestamp(reported_raw)
        requirements = parse_job_requirements(description)
        negative_conditions = parse_negative_conditions(description, requirements["clearance"])
        return {
            "requisition": slug,
            "title": title,
            "description": description,
            "skills": skill_data["labels"],
            "location": location,
            "remote_type": remote_type,
            "application_url": url,
            "attributes": {
                "provider": "recruitee",
                "tenant": self.tenant,
                "native_job_id": identifier,
                "native_posting_id": raw.get("guid") if isinstance(raw.get("guid"), str)
                else str(identifier),
                "description_status": "SOURCE_PROVIDED" if description else "UNAVAILABLE",
                "lifecycle_claim": "ACTIVE",
                "updated_at": raw.get("updated_at") if isinstance(raw.get("updated_at"), str)
                else None,
                "salary": None,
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
                "reported_posted_at_raw": reported_raw if isinstance(reported_raw, str) else None,
                "remote_regions": facts["remote_regions"],
                "remote_indicated": remote_indicated,
                "country": facts["country"],
                "state": facts["state"],
                "city": facts["city"],
                "skill_evidence": "description_mentions" if description else "title_mentions",
                "submission_capability": "MANUAL_ONLY",
                "fictional": False,
                "application_url_status": url_status,
            },
        }
