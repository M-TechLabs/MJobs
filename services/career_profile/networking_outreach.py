"""Draft-only, deterministic networking outreach grounded in approved facts."""
from __future__ import annotations

import re

from sqlalchemy.exc import NoResultFound

from packages.persistence.store import identity, now
from services.career_profile.story_bank import _fact_eligible


MAX_SELECTED_FACTS = 20
MAX_DRAFT_CHARS = 1600
_EMAIL_OR_HANDLE = re.compile(r"[^\s<>]+")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>]+|\b(?:[A-Z0-9-]+\.)+[A-Z]{2,}(?:/[^\s<>]*)?")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d().\s-]{5,}\d)(?!\w)")
_ROLES = ("Recruiter", "Talent acquisition partner", "Hiring manager")


class NetworkingOutreachError(ValueError):
    def __init__(self, code: str, status_code: int, message: str):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _fail(code: str, message: str, status_code: int = 422):
    raise NetworkingOutreachError(code, status_code, message)


def _profile(store, profile_id: str) -> dict:
    try:
        profile = store.profile(profile_id)
    except (NoResultFound, KeyError, LookupError, TypeError, ValueError):
        _fail("PROFILE_NOT_FOUND", "Career profile was not found", 404)
    if not isinstance(profile, dict) or profile.get("id") != profile_id:
        _fail("PROFILE_NOT_FOUND", "Career profile was not found", 404)
    return profile


def _scrub(text: str) -> str:
    text = _EMAIL_OR_HANDLE.sub(lambda m: "[redacted]" if "@" in m.group(0) else m.group(0), text)
    text = _URL.sub("[redacted]", text)
    text = _PHONE.sub(lambda m: "[redacted]" if sum(c.isdigit() for c in m.group(0)) >= 7 else m.group(0), text)
    return " ".join(text.split())


def _job(store, profile_id: str, profile_version: str, job_id: str) -> dict:
    """Load a job only through Store's current profile-match authority check."""
    try:
        job = store.job(job_id, profile_id)
    except (NoResultFound, KeyError, LookupError, TypeError, ValueError):
        _fail("JOB_NOT_FOUND", "Selected job is unavailable", 404)
    if not isinstance(job, dict) or not isinstance(job.get("match"), dict):
        _fail("JOB_NOT_SELECTED", "Select a current job for this profile before continuing", 404)
    if job["match"].get("profile_version") != profile_version:
        _fail("STALE_CONTEXT", "The profile changed; reload the selected job before continuing", 409)
    return job


def _job_fingerprint(job: dict) -> str:
    projection = {key: job.get(key) for key in (
        "canonical_job_id", "title", "company_id", "company_name", "description_text",
        "responsibilities", "required_qualifications", "preferred_qualifications", "skills",
    )}
    return identity("networking-outreach-job-v1", projection)


def networking_outreach_snapshot(store, repository, profile_id: str, job_id: str) -> dict:
    """Return current selected scope and exact scoped history for UI intents."""
    profile = _profile(store, profile_id)
    job = _job(store, profile_id, profile["version"], job_id)
    rows = repository.list_versions(profile_id, job_id)
    return {"schema_version": 1, "profile_id": profile_id, "job_id": job_id,
            "profile_version": profile["version"], "job_fingerprint": _job_fingerprint(job),
            "drafts": [_draft_response(row) for row in rows]}


def _draft_response(row: dict) -> dict:
    """Flatten the durable repository envelope into the API draft contract."""
    if not isinstance(row, dict):
        _fail("DRAFT_READBACK_INVALID", "Saved draft could not be read back", 503)
    content = row.get("content")
    if isinstance(content, dict):
        return {**content, "draft_id": row.get("id"), "draft_version": row.get("version")}
    return row


def _current_facts(profile: dict, selected_fact_ids: list[str]) -> list[dict]:
    facts = profile.get("facts", [])
    index: dict[str, list[dict]] = {}
    for fact in facts if isinstance(facts, list) else []:
        if isinstance(fact, dict):
            fact_id = fact.get("fact_id", fact.get("id"))
            if isinstance(fact_id, str):
                index.setdefault(fact_id, []).append(fact)
    selected = []
    for fact_id in selected_fact_ids:
        matches = index.get(fact_id, [])
        if len(matches) != 1:
            _fail("FACT_NOT_FOUND", "A selected career fact is unavailable")
        fact = matches[0]
        if not _fact_eligible(fact):
            _fail("FACT_NOT_APPROVED", "Every selected fact must be verified, approved, and supported")
        selected.append(fact)
    return selected


def list_networking_outreach_facts(store, profile_id: str) -> dict:
    """Return only unique verified facts eligible for explicit user selection."""
    if not isinstance(profile_id, str) or not profile_id.strip() or len(profile_id) > 128:
        _fail("INVALID_PROFILE", "A valid profile ID is required")
    profile = _profile(store, profile_id)
    index: dict[str, list[dict]] = {}
    for fact in profile.get("facts", []) if isinstance(profile.get("facts"), list) else []:
        if isinstance(fact, dict):
            fact_id = fact.get("fact_id", fact.get("id"))
            if isinstance(fact_id, str):
                index.setdefault(fact_id, []).append(fact)
    eligible = [rows[0] for rows in index.values() if len(rows) == 1 and _fact_eligible(rows[0])]
    return {"schema_version": 1, "profile_id": profile_id, "profile_version": profile["version"],
            "facts": [{"fact_id": fact.get("fact_id", fact.get("id")),
                       "text": fact["text"], "source": fact["source"]} for fact in eligible]}


def _job_evidence(job: dict) -> list[str]:
    values = []
    for key in ("responsibilities", "required_qualifications", "preferred_qualifications", "skills"):
        raw = job.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if isinstance(raw, list):
            for value in raw:
                if isinstance(value, str) and value.strip() and value.strip() not in values:
                    values.append(value.strip())
                if len(values) >= 5:
                    return values
    if not values:
        description = job.get("description_text") or ""
        values = [line.strip(" \t-*:") for line in description.splitlines()
                  if line.strip() and len(line.strip()) <= 180][:5]
    return values


def create_networking_outreach_draft(store, repository, profile_id: str, job_id: str,
                                     selected_fact_ids: list[str], *, request_id: str,
                                     expected_profile_version: str,
                                     expected_job_fingerprint: str) -> dict:
    """Create one immutable, locally persisted draft version; never sends it."""
    if not isinstance(profile_id, str) or not profile_id.strip() or len(profile_id) > 128:
        _fail("INVALID_PROFILE", "A valid profile ID is required")
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 128:
        _fail("INVALID_JOB", "A valid job ID is required")
    if (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128):
        _fail("INVALID_REQUEST_ID", "A stable request ID is required")
    if (not isinstance(expected_profile_version, str) or not expected_profile_version
            or not isinstance(expected_job_fingerprint, str) or len(expected_job_fingerprint) != 64):
        _fail("INVALID_EXPECTED_SCOPE", "Displayed profile and job evidence is required")
    if (not isinstance(selected_fact_ids, list) or not selected_fact_ids
            or len(selected_fact_ids) > MAX_SELECTED_FACTS
            or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                   for value in selected_fact_ids)
            or len(set(selected_fact_ids)) != len(selected_fact_ids)):
        _fail("INVALID_FACT_SELECTION", "Select one to twenty unique career facts")
    profile = _profile(store, profile_id)
    if profile.get("version") != expected_profile_version:
        _fail("STALE_CONTEXT", "The profile changed; reload the selected job before creating a draft", 409)
    facts = _current_facts(profile, selected_fact_ids)
    job = _job(store, profile_id, profile["version"], job_id)
    job_fingerprint = _job_fingerprint(job)
    if job_fingerprint != expected_job_fingerprint:
        _fail("STALE_CONTEXT", "The selected job changed; reload before creating a draft", 409)
    title = job.get("title")
    company = job.get("company_name")
    if not isinstance(title, str) or not title.strip() or not isinstance(company, str) or not company.strip():
        _fail("JOB_EVIDENCE_UNAVAILABLE", "Selected job must include a title and company", 409)
    fact_lines = [_scrub(fact["text"])[:280] for fact in facts]
    evidence = [_scrub(item)[:180] for item in _job_evidence(job)]
    body_lines = [
        "Hello,",
        "",
        f"I’m interested in the {_scrub(title)} role at {_scrub(company)}.",
        "My verified experience includes:",
        *[f"• {line}" for line in fact_lines],
    ]
    if evidence:
        body_lines.extend(["", f"I noticed the role mentions: {evidence[0]}."])
    body_lines.extend([
        "", "Would you be open to connecting me with a " + _ROLES[0]
        + ", " + _ROLES[1] + ", or " + _ROLES[2] + " to discuss the role?",
        "", "Thank you.",
    ])
    body = _scrub("\n".join(body_lines))[:MAX_DRAFT_CHARS]
    refs = [f"career_fact:{fact.get('fact_id', fact.get('id'))}" for fact in facts]
    job_ref = f"canonical_job:{job.get('canonical_job_id')}:{_job_fingerprint(job)}"
    content = {
        "schema_version": 1,
        "profile_id": profile_id,
        "profile_version": profile["version"],
        "job_id": job_id,
        "job_fingerprint": job_fingerprint,
        "selected_fact_ids": list(selected_fact_ids),
        "source_refs": [job_ref, *refs],
        "contact_role_suggestions": list(_ROLES),
        "subject": _scrub(f"Interest in {_scrub(title)} at {_scrub(company)}")[:160],
        "body": body,
        "draft_only": True,
        "sent": False,
        "created_at": now(),
    }
    if len(body) > MAX_DRAFT_CHARS:
        _fail("DRAFT_TOO_LONG", "Draft exceeded the supported size")
    known_refusals = {
        "INVALID_REQUEST_ID": (422, "The draft request ID is invalid"),
        "INVALID_SCOPE": (422, "Draft scope is invalid"),
        "SCOPE_MISMATCH": (409, "Draft evidence does not match the selected scope"),
        "INVALID_EVIDENCE": (422, "Draft evidence is invalid"),
        "INVALID_CONTENT": (422, "Draft content is invalid"),
        "PROFILE_NOT_FOUND": (404, "Career profile was not found"),
        "STALE_PROFILE": (409, "The profile changed; reload before creating a draft"),
        "JOB_NOT_SELECTED": (404, "Selected job is unavailable"),
        "STALE_JOB": (409, "Selected job changed; reload before creating a draft"),
        "STALE_FACT": (409, "Selected facts changed; reload before creating a draft"),
        "IDEMPOTENCY_CONFLICT": (409, "Request ID was already used for different draft content"),
        "DRAFT_PERSISTENCE_FAILED": (503, "Networking draft persistence is unavailable"),
        "UNSUPPORTED_BACKEND": (503, "Networking draft persistence is unavailable"),
    }
    try:
        return _draft_response(repository.create_version(content, request_id=request_id))
    except Exception as error:
        refusal = known_refusals.get(getattr(error, "code", None))
        if refusal is None:
            _fail("DRAFT_PERSISTENCE_FAILED", "Networking draft persistence is unavailable", 503)
        _fail(getattr(error, "code"), refusal[1], refusal[0])


def list_networking_outreach_drafts(store, repository, profile_id: str, job_id: str) -> list[dict]:
    profile = _profile(store, profile_id)
    _job(store, profile_id, profile["version"], job_id)
    return [_draft_response(row) for row in repository.list_versions(profile_id, job_id)]


def get_networking_outreach_draft(store, repository, profile_id: str, job_id: str, draft_id: str):
    profile = _profile(store, profile_id)
    _job(store, profile_id, profile["version"], job_id)
    row = repository.get_version(profile_id, job_id, draft_id)
    return _draft_response(row) if row is not None else None
