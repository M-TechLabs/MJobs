"""Bounded public Workable account inventory; GET only, no credentials."""
import math
import re
from urllib.parse import unquote, urlsplit, urlunsplit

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


HOST = "apply.workable.com"
_TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_RESERVED = frozenset({"apply", "jobs", "www", "api", "j"})
_SHORTCODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{4,39}\Z")
_JOB_LIMIT = 1000


def tenant_identifier(value):
    if (not isinstance(value, str) or not _TENANT.fullmatch(value)
            or value.casefold() in _RESERVED):
        raise ValueError("SOURCE_INVALID_TENANT")
    return value.casefold()


def endpoint(tenant):
    return f"https://{HOST}/api/v1/widget/accounts/{tenant_identifier(tenant)}"


def tenant_from_url(value):
    """Return the canonical tenant from one exact public Workable board URL."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname != HOST
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.query
                or parsed.fragment or "\\" in value or "%" in parsed.path):
            return None
        parts = parsed.path.split("/")
    except (TypeError, ValueError):
        return None
    if (len(parts) < 2 or parts[0] != ""
            or not parts[1] or any(not part for part in parts[1:-1])
            or any(part in {".", ".."}
                   or any(ord(ch) < 32 or ord(ch) == 127 for ch in part)
                   for part in parts)):
        return None
    try:
        return tenant_identifier(parts[1])
    except ValueError:
        return None


def listing_url(tenant, url):
    """Return a canonical sanitized Workable URL only for this exact tenant."""
    canonical = tenant_identifier(tenant)
    if tenant_from_url(url) != canonical:
        return None
    parsed = urlsplit(url)
    return urlunsplit(("https", HOST, parsed.path or "/", "", ""))


def _optional_text(raw, key):
    value = raw.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SourceError("SOURCE_INVALID_JOB")
    return value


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


class Workable(Greenhouse):
    """Read one public Workable account inventory from the documented widget API."""

    def __init__(self, tenant, **kwargs):
        canonical = tenant_identifier(tenant)
        super().__init__(canonical, **kwargs)
        self.tenant = canonical

    def _request_url(self, suffix):
        return endpoint(self.tenant) + suffix

    def search(self):
        if self.concurrency == 1 and self.transport is None:
            with self._request_client_scope():
                return self._search_inventory()
        return self._search_inventory()

    def _search_inventory(self):
        self._reset_request_status()
        payload = self._get("", {"details": "true"})
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise SourceError("SOURCE_INVALID_FORMAT")
        rows = payload["jobs"]
        if len(rows) > _JOB_LIMIT:
            raise SourceError("SOURCE_JOB_LIMIT")
        raw_name = payload.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise SourceError("SOURCE_INVALID_FORMAT")
        name = plain_text(raw_name or self.tenant)[:200] or self.tenant
        company = SourceCompany(("workable", self.tenant), name,
                                f"https://{HOST}/{self.tenant}")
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
        if not isinstance(job_id, str) or not _SHORTCODE.fullmatch(job_id):
            raise ValueError("SOURCE_INVALID_JOB_ID")
        target = job_id.casefold()
        self._reset_request_status()
        batch = self.search()
        for item in batch.items:
            if self.normalize(item.raw)["requisition"] == target:
                return item.raw
        raise SourceError("SOURCE_JOB_NOT_FOUND")

    def _application_url(self, raw, shortcode):
        canonical = f"https://{HOST}/{self.tenant}/j/{shortcode}"
        candidates = [raw.get(key) for key in ("url", "shortlink", "application_url")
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
                decoded_path = unquote(parsed.path)
                if any(segment in (".", "..") for segment in decoded_path.split("/")):
                    raise ValueError()
                if parsed.hostname != HOST:
                    raise ValueError()
                parts = decoded_path.strip("/").split("/")
                if parts and parts[-1] == "apply":
                    parts = parts[:-1]
                if len(parts) == 2 and parts[0] == "j":
                    supplied_tenant = None
                    supplied_id = parts[1]
                elif len(parts) == 3 and parts[1] == "j":
                    supplied_tenant = parts[0].casefold()
                    supplied_id = parts[2]
                else:
                    raise ValueError()
                if (supplied_id.casefold() != shortcode
                        or (supplied_tenant is not None and supplied_tenant != self.tenant)):
                    raise ValueError()
            except (TypeError, ValueError):
                if self._authoritative_tenant_binding:
                    raise SourceError("COMPANY_ATS_JOB_TENANT_MISMATCH") from None
                return "", "UNAVAILABLE"
        return canonical, "PROVIDER_SUPPLIED"

    def normalize(self, raw):
        if not isinstance(raw, dict):
            raise SourceError("SOURCE_INVALID_JOB")
        shortcode_raw = raw.get("shortcode")
        title_raw = raw.get("title")
        if (not isinstance(shortcode_raw, str)
                or not _SHORTCODE.fullmatch(shortcode_raw)
                or not isinstance(title_raw, str) or not title_raw.strip()):
            raise SourceError("SOURCE_INVALID_JOB")
        shortcode = shortcode_raw.casefold()
        title = plain_text(title_raw)[:500]
        if not title:
            raise SourceError("SOURCE_INVALID_JOB")
        description_parts = [
            _optional_text(raw, key)
            for key in ("description", "requirements", "benefits")
        ]
        description = structured_text(" ".join(part[:500_000] for part in description_parts))[:50000]
        if raw.get("telecommuting") is not None and type(raw.get("telecommuting")) is not bool:
            raise SourceError("SOURCE_INVALID_JOB")
        if raw.get("locations") is not None and not isinstance(raw.get("locations"), list):
            raise SourceError("SOURCE_INVALID_JOB_LOCATION")
        location_parts = []
        for key in ("city", "state", "country"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                location_parts.append(" ".join(value.split()))
        if not location_parts:
            raw_location = raw.get("location")
            if raw_location is not None and not isinstance(raw_location, str):
                raise SourceError("SOURCE_INVALID_JOB_LOCATION")
            if isinstance(raw_location, str) and raw_location.strip():
                location_parts.append(" ".join(raw_location.split()))
        if not location_parts and isinstance(raw.get("locations"), list):
            for entry in raw["locations"][:5]:
                if isinstance(entry, dict):
                    values = [entry.get(key) for key in ("city", "region", "country")]
                    joined = ", ".join(" ".join(v.split()) for v in values
                                       if isinstance(v, str) and v.strip())
                    if joined:
                        location_parts.append(joined)
                        break
        location = plain_text(", ".join(location_parts))[:1000] or "Unknown"
        facts = classify_location(location, description)
        remote_type = facts["remote_type"]
        remote_indicated = facts["remote_indicated"]
        workplace = raw.get("workplace_type") or raw.get("workplaceType")
        if isinstance(workplace, str) and workplace.strip():
            normalized_workplace = workplace.strip().casefold()
            if normalized_workplace in {"remote", "hybrid", "on-site", "onsite"}:
                remote_type = {"remote": "REMOTE", "hybrid": "HYBRID",
                               "on-site": "ONSITE", "onsite": "ONSITE"}[normalized_workplace]
                remote_indicated = remote_indicated or remote_type == "REMOTE"
        if raw.get("telecommuting") is True:
            if remote_type not in {"HYBRID", "ONSITE"}:
                remote_type = "REMOTE"
            remote_indicated = True
        employment_raw = raw.get("employment_type")
        if employment_raw is not None and not isinstance(employment_raw, str):
            raise SourceError("SOURCE_INVALID_JOB")
        combined = " ".join(part for part in (
            str(employment_raw or ""), str(workplace or ""), title, description) if part)
        employment_type = normalize_employment_type(combined)
        experience = normalize_experience_level(title)
        title_info = normalize_title(title)
        education = parse_education_requirement(description)
        skill_data = extract_skills(title + " " + description)
        url, url_status = self._application_url(raw, shortcode)
        salary = parse_salary(description, "EMPLOYER_PROVIDED")
        explicit = raw.get("salary")
        if isinstance(explicit, dict):
            low = _salary_number(explicit.get("min", explicit.get("from")))
            high = _salary_number(explicit.get("max", explicit.get("to")))
            interval = str(explicit.get("period") or explicit.get("interval") or "").casefold()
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
        reported_raw = raw.get("published_on") or raw.get("created_at")
        reported = parse_timestamp(reported_raw)
        requirements = parse_job_requirements(description)
        negative_conditions = parse_negative_conditions(description, requirements["clearance"])
        return {
            "requisition": shortcode,
            "title": title,
            "description": description,
            "skills": skill_data["labels"],
            "location": location,
            "remote_type": remote_type,
            "application_url": url,
            "attributes": {
                "provider": "workable",
                "tenant": self.tenant,
                "native_job_id": shortcode_raw,
                "native_posting_id": shortcode,
                "description_status": "SOURCE_PROVIDED" if description else "UNAVAILABLE",
                "lifecycle_claim": "ACTIVE",
                "updated_at": None,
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
