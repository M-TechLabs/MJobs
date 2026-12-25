"""Company-domain normalization and evidence-aware persistence."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import ipaddress
import re
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy import select, text

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert


AGGREGATOR_HOSTS = {
    "linkedin.com", "indeed.com", "crunchbase.com", "glassdoor.com",
    "ziprecruiter.com", "monster.com", "careerbuilder.com", "simplyhired.com",
    "remotive.com", "remoteok.com", "weworkremotely.com",
    "arbeitnow.com", "arbeitnow.co.uk", "arbeitnow.fr", "arbeitnow.ch", "arbeitnow.nl",
    "usajobs.gov", "yubhub.co",
}
# Multi-tenant ATS origins cannot establish employer ownership. Keep the exact
# shared service hosts separate from suffixes that allocate provider tenants;
# first-party custom domains such as careers.example.org remain eligible.
SHARED_ATS_HOSTS = frozenset({
    "boards.greenhouse.io", "boards-api.greenhouse.io", "job-boards.greenhouse.io",
    "jobs.lever.co", "api.lever.co", "jobs.eu.lever.co", "api.eu.lever.co",
    "jobs.ashbyhq.com", "api.ashbyhq.com",
})
SHARED_ATS_SUFFIXES = frozenset({
    "myworkdayjobs.com", "workdayjobs.com", "icims.com", "smartrecruiters.com",
    "applytojob.com",
})
VERIFIED_METHODS = {
    "FIRST_PARTY_JOB_LINK", "VERIFIED_EXISTING_DOMAIN", "ATS_COMPANY_METADATA",
    "OFFICIAL_CAREER_REDIRECT", "OFFICIAL_STRUCTURED_METADATA",
}
DOCUMENTED_EVIDENCE_METHODS = (
    "FIRST_PARTY_JOB_LINK",
    "VERIFIED_EXISTING_DOMAIN",
    "ATS_COMPANY_METADATA",
    "OFFICIAL_CAREER_REDIRECT",
    "OFFICIAL_STRUCTURED_METADATA",
    "CONFIGURED_WEB_SEARCH",
    "PUBLIC_METADATA",
)
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
METHOD_CONFIDENCE = {
    "FIRST_PARTY_JOB_LINK": 0.99,
    "VERIFIED_EXISTING_DOMAIN": 0.99,
    "ATS_COMPANY_METADATA": 0.98,
    "OFFICIAL_CAREER_REDIRECT": 0.96,
    "OFFICIAL_STRUCTURED_METADATA": 0.92,
    "CONFIGURED_WEB_SEARCH": 0.65,
    "PUBLIC_METADATA": 0.55,
    "CANDIDATE_DOMAIN_UNVERIFIED": 0.45,
}
METHOD_PRIORITY = {
    method: index for index, method in enumerate((
        "FIRST_PARTY_JOB_LINK",
        "VERIFIED_EXISTING_DOMAIN",
        "ATS_COMPANY_METADATA",
        "OFFICIAL_CAREER_REDIRECT",
        "OFFICIAL_STRUCTURED_METADATA",
        "CONFIGURED_WEB_SEARCH",
        "PUBLIC_METADATA",
        "CANDIDATE_DOMAIN_UNVERIFIED",
    ))
}
VERIFIED_NAME_CONFIRMATION_SOURCE = "USER_CONFIRMED_VERIFIED_DOMAIN"
VERIFIED_NAME_CONFIRMATION_EVIDENCE = ["EXACT_CURRENT_COMPANY_NAME_CONFIRMED"]


def exact_company_name_key(value):
    """Return the exact displayed company name a user must confirm.

    No Unicode compatibility folding, case folding, punctuation removal or legal
    suffix stripping is applied. A confirmation covers only the spelling the
    user restated, so a renamed company must be confirmed again instead of
    silently reusing an earlier confirmation.
    """
    if not isinstance(value, str):
        return ""
    exact = value[:200]
    if not any(unicodedata.category(char)[0] in {"L", "N"} for char in exact):
        return ""
    return exact


def normalize_domain(value):
    """Return a normalized public-looking hostname without fetching it."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or len(raw) > 2000 or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return ""
    try:
        parsed = urlsplit(raw if "://" in raw else "https://" + raw)
        # User-info, unusual ports, whitespace/backslash in netloc, local names, and non-web schemes are not company domains.
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or "\\" in parsed.netloc or any(char.isspace() for char in parsed.netloc)
                or parsed.port not in (None, 80, 443)):
            return ""
        raw_host = parsed.hostname.casefold()
        if raw_host.endswith(".."):
            return ""
        host = raw_host.rstrip(".").removeprefix("www.")
        if (not host or "." not in host or host == "localhost"
                or host.endswith((".localhost", ".local", ".internal"))):
            return ""
        try:
            ipaddress.ip_address(host)
            return ""
        except ValueError:
            pass
        encoded = host.encode("idna").decode("ascii").casefold().rstrip(".").removeprefix("www.")
        if (not encoded or len(encoded) > 253 or "." not in encoded
                or encoded == "localhost" or encoded.endswith((".localhost", ".local", ".internal"))):
            return ""
        labels = encoded.split(".")
        if any(not _DOMAIN_LABEL.fullmatch(label) for label in labels) or labels[-1].isdigit():
            return ""
        return host
    except (UnicodeError, ValueError):
        return ""


def _canonical_domain_key(domain):
    """Return the lowercase ASCII IDNA key used to correlate equivalent spellings."""
    return domain.encode("idna").decode("ascii").casefold().rstrip(".")


def _equivalent_domains(domain):
    """Return equivalent normalized spellings without rewriting stored values."""
    variants = [domain]
    try:
        ascii_host = _canonical_domain_key(domain)
        if ascii_host:
            variants.append(ascii_host)
            unicode_host = ascii_host.encode("ascii").decode("idna").casefold().rstrip(".")
            if unicode_host:
                variants.append(unicode_host)
    except UnicodeError:
        pass
    return tuple(dict.fromkeys(variants))


def is_aggregator_domain(host):
    host = normalize_domain(host)
    if not host:
        return False
    return any(
        candidate == domain or candidate.endswith("." + domain)
        for candidate in _equivalent_domains(host)
        for domain in AGGREGATOR_HOSTS
    )


def is_shared_ats_domain(host):
    """Return whether host is a shared ATS service or provider tenant host."""
    host = normalize_domain(host)
    if not host:
        return False
    if any(candidate == shared or candidate.endswith("." + shared)
           for candidate in _equivalent_domains(host) for shared in SHARED_ATS_HOSTS):
        return True
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in SHARED_ATS_SUFFIXES)


def lock_domain_evidence(connection, host):
    """Serialize all evidence for one host, including a not-yet-present owner."""
    domain = normalize_domain(host)
    if not domain:
        raise ValueError("COMPANY_DOMAIN_INVALID")
    if connection.dialect.name == "postgresql":
        canonical = _canonical_domain_key(domain)
        digest = hashlib.sha256(b"mjobs-domain-evidence-v1\0" + canonical.encode("utf-8")).digest()
        key = int.from_bytes(digest[:8], "big", signed=True)
        connection.execute(text("SELECT pg_advisory_xact_lock(:domain_key)"), {"domain_key": key})
    equivalents = _equivalent_domains(domain)
    domain_filter = (
        m.company_domains.c.domain == equivalents[0]
        if len(equivalents) == 1
        else m.company_domains.c.domain.in_(equivalents)
    )
    query = select(m.company_domains).where(domain_filter).order_by(m.company_domains.c.id)
    if connection.dialect.name == "postgresql":
        query = query.with_for_update()
    return [dict(row) for row in connection.execute(query).mappings()]


def resolve_official_domain(candidates):
    """Rank sourced domain candidates and preserve ties as ambiguous."""
    blocked_sources = {
        "AGGREGATOR", "DIRECTORY", "STAFFING_AGENCY", "LINKEDIN", "INDEED", "CRUNCHBASE",
        "THIRD_PARTY", "JOB_BOARD", "RECRUITER", "EMPLOYMENT_AGENCY", "TALENT_AGENCY",
    }
    usable = []
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        domain_value = candidate.get("domain")
        raw_target = candidate.get("url") if domain_value is None or domain_value == "" else domain_value
        host = normalize_domain(raw_target)
        raw_method = candidate.get("method")
        method = raw_method.strip().upper() if isinstance(raw_method, str) else ""
        raw_source_type = candidate.get("source_type")
        if raw_source_type is not None and not isinstance(raw_source_type, str):
            continue
        source_type = (
            re.sub(r"[^A-Z0-9]+", "_", raw_source_type.upper()).strip("_")
            if raw_source_type
            else ""
        )
        if (not host or is_aggregator_domain(host) or is_shared_ats_domain(host)
                or source_type in blocked_sources
                or method not in METHOD_CONFIDENCE):
            continue
        usable.append({"domain": host, "method": method, "confidence": METHOD_CONFIDENCE[method],
                       "evidence": list(candidate.get("evidence") or [])})
    if not usable:
        return {"status": "NOT_FOUND", "domain": "", "confidence": 0.0, "evidence": []}
    highest_priority = min(METHOD_PRIORITY[row["method"]] for row in usable)
    best = [row for row in usable if METHOD_PRIORITY[row["method"]] == highest_priority]
    domains = sorted({row["domain"] for row in best})
    if len(domains) > 1:
        confidence = max(row["confidence"] for row in best)
        return {"status": "AMBIGUOUS", "domain": "", "confidence": confidence,
                "evidence": ["EQUAL_RANK_DOMAIN_CANDIDATES"], "candidates": domains}
    winner = best[0]
    return {"status": "VERIFIED" if winner["confidence"] >= 0.90 else "CANDIDATE",
            **winner}


def _verified_domain_proof(connection, company_id):
    rows = connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == company_id,
        m.company_domains.c.verified.is_(True),
    )).mappings().all()
    candidates = [
        {"domain": row["domain"], "method": row["verification_method"],
         "evidence": row["evidence"] or []}
        for row in rows
        if row["verification_method"] in VERIFIED_METHODS and row["evidence"]
    ]
    if not candidates:
        return {"status": "NOT_FOUND", "domain": "", "confidence": 0.0, "evidence": []}
    return resolve_official_domain(candidates)


def resolve_verified_company_domain(store, company_id):
    """Select only persisted, evidenced official domains for an existing company."""
    with store.engine.connect() as connection:
        return _verified_domain_proof(connection, company_id)


def record_company_name_confirmation(connection, profile_id, company_id,
                                     company_name, job_id, timestamp=None):
    """Persist one exact profile/company confirmation derived from the current name.

    The row is overwritten when the same profile confirms the same company again,
    so a changed company name invalidates the previous confirmation.
    """
    if (not isinstance(profile_id, str) or not profile_id or len(profile_id) > 128):
        raise ValueError("COMPANY_NAME_CONFIRMATION_PROFILE_NOT_FOUND")
    if (not isinstance(job_id, str) or not job_id or len(job_id) > 128):
        raise ValueError("COMPANY_NAME_CONFIRMATION_JOB_INVALID")
    if connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none() is None:
        raise ValueError("COMPANY_NAME_CONFIRMATION_PROFILE_NOT_FOUND")
    row = connection.execute(select(m.companies.c.id, m.companies.c.name).where(
        m.companies.c.id == company_id).with_for_update()).mappings().one_or_none()
    if row is None:
        raise ValueError("COMPANY_NAME_CONFIRMATION_COMPANY_NOT_FOUND")
    current_name = row["name"]
    key = exact_company_name_key(current_name)
    if not key:
        raise ValueError("COMPANY_NAME_CONFIRMATION_NAME_INVALID")
    if not isinstance(company_name, str) or company_name != current_name:
        raise ValueError("COMPANY_NAME_CONFIRMATION_REQUIRED")
    job_company = connection.execute(select(m.jobs.c.company_id).where(
        m.jobs.c.id == job_id)).scalar_one_or_none()
    if job_company is None or job_company != company_id:
        raise ValueError("COMPANY_NAME_CONFIRMATION_JOB_INVALID")
    timestamp = timestamp or now()
    upsert(connection, m.company_name_confirmations, {
        "id": identity("company-name-confirmation", profile_id, company_id),
        "profile_id": profile_id,
        "company_id": company_id,
        "company_name": key,
        "job_id": job_id,
        "created_at": timestamp,
    }, replace=True)
    _record_verified_company_name(connection, company_id, timestamp, company_name)
    return {
        "company_id": company_id,
        "company_name": current_name,
        "confirmed_company_name": company_name,
        "verified": True,
    }


def confirm_company_name(store, company_id, confirmed_company_name, *,
                         profile_id, job_id, connection=None):
    """Record the user's exact-name confirmation for a profile and company.

    This works for every job source, including manual jobs without domain
    evidence. It never accepts a near match or a punctuation/emoji-only name,
    and it verifies the cover-letter identity gate inside the same transaction
    before reporting success.
    """
    if not isinstance(confirmed_company_name, str) or not confirmed_company_name.strip():
        raise ValueError("COMPANY_NAME_CONFIRMATION_REQUIRED")
    if len(confirmed_company_name) > 200:
        raise ValueError("COMPANY_NAME_CONFIRMATION_INVALID")
    if connection is not None:
        return _confirm_company_name(
            connection, company_id, confirmed_company_name,
            profile_id=profile_id, job_id=job_id,
        )
    with store.engine.begin() as owned:
        if owned.dialect.name == "sqlite":
            owned.exec_driver_sql("BEGIN IMMEDIATE")
        return _confirm_company_name(
            owned, company_id, confirmed_company_name,
            profile_id=profile_id, job_id=job_id,
        )


def _confirm_company_name(connection, company_id, confirmed_company_name, *,
                          profile_id, job_id):
    result = record_company_name_confirmation(
        connection, profile_id, company_id, confirmed_company_name, job_id,
    )
    from services.company_discovery.company_context import company_identity_verified
    if not company_identity_verified(connection, job_id, company_id, profile_id):
        raise ValueError("COMPANY_NAME_CONFIRMATION_NOT_VERIFIED")
    return result


def resolve_persisted_company_domain(store, company_id, *, connection=None):
    """Read-only reconciliation of the seven documented evidence tiers.

    Unlike :func:`resolve_verified_company_domain`, this path also surfaces
    persisted candidate-tier evidence as ``CANDIDATE``. It never writes a
    verified domain, never authorizes acquisition, and must not be used as the
    VERIFIED-only trust gate. Verified-tier rows count only when they are
    already verified and evidenced; intermediary identities stay terminal.
    """
    with (nullcontext(connection) if connection is not None
          else store.engine.connect()) as active:
        rows = active.execute(select(m.company_domains).where(
            m.company_domains.c.company_id == company_id,
            m.company_domains.c.verification_method.in_(DOCUMENTED_EVIDENCE_METHODS),
        )).mappings().all()
    candidates = []
    for row in rows:
        method = row["verification_method"]
        if method not in DOCUMENTED_EVIDENCE_METHODS or not row["evidence"]:
            continue
        if method in VERIFIED_METHODS and not row["verified"]:
            continue
        if is_aggregator_domain(row["domain"]) or is_shared_ats_domain(row["domain"]):
            continue
        candidates.append({
            "domain": row["domain"], "method": method,
            "evidence": list(row["evidence"]),
        })
    if not candidates:
        return {"status": "NOT_FOUND", "domain": "", "confidence": 0.0, "evidence": []}
    result = resolve_official_domain(candidates)
    if result["status"] == "VERIFIED" and result.get("method") not in VERIFIED_METHODS:
        result = {**result, "status": "CANDIDATE"}
    return result


def record_company_domain(store, company_id, value, method="CANDIDATE_DOMAIN_UNVERIFIED", evidence=None,
                          confirmed_company_name=None):
    """Persist domain evidence and record a name only with exact caller confirmation."""
    host = normalize_domain(value)
    method = str(method or "").upper()
    if not host or is_aggregator_domain(host) or is_shared_ats_domain(host):
        return None
    if method not in METHOD_CONFIDENCE:
        raise ValueError("COMPANY_DOMAIN_EVIDENCE_METHOD_INVALID")
    verified = method in VERIFIED_METHODS
    confidence = METHOD_CONFIDENCE[method]
    evidence = list(evidence or [])
    now = datetime.now(timezone.utc).isoformat()
    record_id = identity(company_id, host)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        owner_rows = [row for row in lock_domain_evidence(connection, host)
                      if row["company_id"] == company_id]
        if len(owner_rows) > 1:
            raise ValueError("COMPANY_DOMAIN_AMBIGUOUS")
        current = owner_rows[0] if owner_rows else None
        company_name = connection.execute(select(m.companies.c.name).where(
            m.companies.c.id == company_id)).scalar_one_or_none()
        if current:
            if current["verified"] and not verified:
                return dict(current)
            # Repeated discovery must not replace stronger provenance with a
            # later, lower-ranked observation (or strand a candidate at its
            # initial weaker tier). Confidence ties still use evidence order.
            current_priority = METHOD_PRIORITY.get(current["verification_method"], len(METHOD_PRIORITY))
            strongest_method = (method if METHOD_PRIORITY[method] < current_priority
                                else current["verification_method"])
            data = {
                "id": current["id"], "company_id": company_id, "domain": current["domain"],
                "confidence": max(float(current["confidence"]), confidence),
                "verified": bool(current["verified"] or verified),
                "verification_method": strongest_method,
                "first_seen_at": current["first_seen_at"],
                "last_verified_at": now if verified else current["last_verified_at"],
                "evidence": list(dict.fromkeys(list(current["evidence"] or []) + evidence)),
            }
        else:
            data = {
                "id": record_id, "company_id": company_id, "domain": host,
                "confidence": confidence, "verified": verified,
                "verification_method": method,
                "first_seen_at": now, "last_verified_at": now if verified else None,
                "evidence": evidence,
            }
        upsert(connection, m.company_domains, data, replace=True)
        if (verified and isinstance(company_name, str) and company_name
                and confirmed_company_name == company_name):
            _record_verified_company_name(connection, company_id, now, confirmed_company_name)
    return data


def _record_verified_company_name(connection, company_id, timestamp, confirmed_company_name):
    """Remember the exact current company name explicitly confirmed by the caller.

    Cover letters only name a company whose current name is still one of its
    verified names, so a later rename blocks new letters until re-verified.
    """
    from services.normalization.jobs import normalize_company_name
    name = connection.execute(select(m.companies.c.name).where(
        m.companies.c.id == company_id)).scalar_one_or_none()
    if not isinstance(name, str) or not name or confirmed_company_name != name:
        return
    key = exact_company_name_key(name)
    if not key:
        return
    display_name = key
    normalized = (normalize_company_name(name) or key)[:200]
    if not normalized:
        return
    # A fresh confirmation supersedes every earlier confirmed name for this
    # company. Keeping old VERIFIED_NAME rows active would silently accept an
    # old confirmation again if the company later reverted to that spelling.
    connection.execute(m.company_aliases.update().where(
        m.company_aliases.c.company_id == company_id,
        m.company_aliases.c.alias_type == "VERIFIED_NAME",
        m.company_aliases.c.normalized_alias != normalized,
    ).values(alias_type="FORMER", verified=False))
    existing = connection.execute(select(m.company_aliases.c.id).where(
        m.company_aliases.c.company_id == company_id,
        m.company_aliases.c.normalized_alias == normalized)).scalar_one_or_none()
    if existing is not None:
        connection.execute(m.company_aliases.update().where(
            m.company_aliases.c.id == existing).values(
                alias=display_name, alias_type="VERIFIED_NAME", verified=True,
                source=VERIFIED_NAME_CONFIRMATION_SOURCE,
                evidence=VERIFIED_NAME_CONFIRMATION_EVIDENCE))
        return
    connection.execute(m.company_aliases.insert().values(
        id=identity("company-verified-name", company_id, normalized), company_id=company_id, alias=display_name,
        normalized_alias=normalized, alias_type="VERIFIED_NAME", confidence=1.0,
        verified=True, source=VERIFIED_NAME_CONFIRMATION_SOURCE,
        evidence=VERIFIED_NAME_CONFIRMATION_EVIDENCE, created_at=timestamp))
