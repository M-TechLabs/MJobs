"""Immutable, source-grounded company-intelligence refresh revisions.

The existing user-provided ``company_contexts`` table is never modified here.
Generated proposals use their own append-only revision table and stay
``PENDING``/unapproved until an explicit review.  Fetching uses the existing
bounded ``PublicCompanyClient`` unless a caller supplies an owned client (for
example, a synthetic fixture or worker-owned client).  Generation is delegated
to an injected callback and its result is validated through the existing
strict ``CompanySummaryResult`` schema; this module never invokes a live model
provider or reads raw profile documents.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import re
import unicodedata
from copy import deepcopy

from bs4 import BeautifulSoup
from bs4.element import NavigableString
from sqlalchemy import func, select

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.ai.structured_output import (
    CompanySummaryResult,
    StructuredOutputError,
    parse_structured_output,
)
from services.company_discovery.company_context import (
    _REQUEST_ID,
    _SHA256,
    _identity_for_source_url,
    _source_url,
    _within_domain,
)
from services.company_discovery.employer_statement import (
    canonical_response_url,
    extract_employer_statement,
    is_valid_employer_statement_provenance,
    response_origin,
)
from services.company_discovery.public_client import (
    MAX_RESPONSE_BYTES,
    PublicCompanyClient,
    PublicFetchError,
)
from services.discovery.sources.structured_text import _BLOCK_TAGS, _HIDDEN_STYLE
from services.normalization.jobs import normalize_company_name


MAX_SOURCE_SNAPSHOT_BYTES = 32 * 1024
MAX_SOURCE_EXCERPT_CHARS = 8_000
MAX_CONTENT_CHARS = 4_000
MAX_APPROVED_FACTS = 200
MAX_SUMMARY_SIGNALS = 10
_SNAPSHOT_KEYS = frozenset({
    "schema_version", "source_url", "final_url", "status_code",
    "content_type", "response_sha256", "fetched_at", "text_length",
    "text_excerpt",
})
_STATEMENT_SNAPSHOT_KEY = "employer_statement"
_SUPPORT_BOUNDARY_TAGS = tuple(sorted(_BLOCK_TAGS | {
    "body", "br", "button", "caption", "head", "html", "label", "li", "option",
    "summary", "title",
}))
_UNPARSED_MARKUP = re.compile(r"<[A-Za-z!/?]")
# Punctuation that keeps two word characters in one token: hyphens, soft hyphen,
# decimal/thousands separators, and apostrophes.
_WORD_CONNECTORS = frozenset("-\u2010\u00ad.,'\u2019")


def _canonical_bytes(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _facts_digest(profile_id, profile_version, facts):
    return _digest({
        "schema_version": 1,
        "profile_id": profile_id,
        "profile_version": profile_version,
        "approved_facts": facts,
    })


def _approved_facts(profile):
    """Return only verified, user-approved career facts in canonical order."""
    rows = []
    for row in profile.get("facts", []):
        if (not isinstance(row, dict)
                or row.get("verified") is not True
                or row.get("user_approved") is not True):
            continue
        fact_id = str(row.get("fact_id", row.get("id", "")) or "").strip()
        text = str(row.get("text", "") or "").strip()
        source = str(row.get("source", "") or "").strip()
        kind = str(row.get("kind", "skill") or "skill").strip()
        try:
            confidence = float(row.get("confidence"))
        except (TypeError, ValueError):
            raise ValueError("COMPANY_CONTEXT_PROFILE_INVALID") from None
        if (not fact_id or len(fact_id) > 128 or not text or len(text) > 10_000
                or not source or len(source) > 1_000 or not kind or len(kind) > 32
                or not math.isfinite(confidence) or not 0 <= confidence <= 100):
            raise ValueError("COMPANY_CONTEXT_PROFILE_INVALID")
        rows.append({
            "fact_id": fact_id, "kind": kind, "text": text,
            "source": source, "confidence": confidence,
        })
    rows.sort(key=lambda item: item["fact_id"])
    if len(rows) > MAX_APPROVED_FACTS:
        raise ValueError("COMPANY_CONTEXT_PROFILE_INVALID")
    if len({item["fact_id"] for item in rows}) != len(rows):
        raise ValueError("COMPANY_CONTEXT_PROFILE_INVALID")
    return rows


def _profile_and_facts(store, profile_id, expected_version):
    try:
        profile = store.profile(profile_id)
    except Exception:
        raise ValueError("COMPANY_CONTEXT_PROFILE_NOT_FOUND") from None
    if profile.get("version") != expected_version:
        raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
    facts = _approved_facts(profile)
    return facts, _facts_digest(profile_id, expected_version, facts)


def _profile_facts_on_connection(store, connection, profile_id, expected_version):
    current = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id)).scalar_one_or_none()
    if current is None:
        raise ValueError("COMPANY_CONTEXT_PROFILE_NOT_FOUND")
    if current != expected_version:
        raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
    try:
        profile = store.profile(profile_id, expected_version, connection=connection)
    except Exception:
        raise ValueError("COMPANY_CONTEXT_PROFILE_STALE") from None
    if profile.get("version") != expected_version:
        raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
    facts = _approved_facts(profile)
    return facts, _facts_digest(profile_id, expected_version, facts)


def _normalize_support_text(value):
    return " ".join(unicodedata.normalize("NFKC", html.unescape(value)).casefold().split())


def _visible_excerpt_blocks(excerpt, *, truncated):
    """Return the visible text blocks of a captured page excerpt.

    Markup, attributes, comments, scripts and hidden elements are not source
    statements.  Blocks stay separate so a quote cannot be assembled from two
    unrelated headings, list items or table cells.
    """
    if truncated:
        # The final token may be only the first part of a longer source word.
        excerpt = re.sub(r"\S+\Z", "", excerpt)
    try:
        document = BeautifulSoup(excerpt, "html.parser")
        for element in document(("script", "style", "noscript", "template")):
            element.decompose()
        for element in list(document.find_all(True)):
            if element.decomposed:
                continue
            aria_hidden = element.get("aria-hidden")
            style = element.get("style")
            if (element.has_attr("hidden")
                    or (isinstance(aria_hidden, str)
                        and aria_hidden.strip().casefold() == "true")
                    or (isinstance(style, str) and _HIDDEN_STYLE.search(style))):
                element.decompose()
        for element in list(document.find_all(_SUPPORT_BOUNDARY_TAGS)):
            element.insert_before(NavigableString("\x00"))
            element.insert_after(NavigableString("\x00"))
        parts = []
        for node in document.strings:
            # CDATA sections are markup, not visible text. Depending on the
            # html.parser patch level, an unterminated one arrives as a CData
            # node or as plain text, so both paths must be rejected.
            if type(node) is not NavigableString:
                continue
            # html.parser returns an unterminated tag or comment as text.
            if _UNPARSED_MARKUP.match(node.lstrip()):
                break
            parts.append(str(node))
    except Exception:
        return []
    return "".join(parts).split("\x00")


def _is_word_character(value):
    return value.isalnum() or value == "_" or unicodedata.category(value)[0] == "M"


def _continues_token(source, edge, step):
    """Whether the text just beyond a match edge belongs to the same token."""
    outside = edge + step
    if not 0 <= outside < len(source):
        return False
    if _is_word_character(source[outside]):
        return True
    beyond = outside + step
    return (source[outside] in _WORD_CONNECTORS
            and _is_word_character(source[edge])
            and 0 <= beyond < len(source)
            and _is_word_character(source[beyond]))


def _quotes_whole_words(claim, source):
    start = source.find(claim)
    while start >= 0:
        if (not _continues_token(source, start, -1)
                and not _continues_token(source, start + len(claim) - 1, 1)):
            return True
        start = source.find(claim, start + 1)
    return False


def _summary_has_source_support(result, source_snapshot):
    """Require each generated factual field to quote whole, visible source words."""
    if not isinstance(source_snapshot, dict):
        return False
    evidence = []
    excerpt = source_snapshot.get("text_excerpt")
    if isinstance(excerpt, str):
        length = source_snapshot.get("text_length")
        evidence.extend(_visible_excerpt_blocks(
            excerpt,
            truncated=type(length) is int and length > len(excerpt),
        ))
    statement = source_snapshot.get(_STATEMENT_SNAPSHOT_KEY)
    if isinstance(statement, dict):
        quote = statement.get("statement")
        if isinstance(quote, str):
            evidence.append(quote)
    evidence = [value for value in map(_normalize_support_text, evidence) if value]
    claims = [result.industry, result.summary, *result.key_signals]
    for claim in claims:
        normalized = _normalize_support_text(claim)
        if (not any(map(str.isalnum, normalized))
                or not any(_quotes_whole_words(normalized, source)
                           for source in evidence)):
            return False
    return True


def _stored_summary_has_source_support(row):
    """Re-run the support check on a saved revision before it is trusted."""
    try:
        result = parse_structured_output(row.get("content"), CompanySummaryResult)
    except (StructuredOutputError, TypeError, ValueError):
        return False
    return _summary_has_source_support(result, row.get("source_snapshot"))


def _summary_result(raw, source_snapshot, *, company_name=None,
                    verified_aliases=()):
    try:
        if isinstance(raw, CompanySummaryResult):
            result = raw
        elif isinstance(raw, str):
            result = parse_structured_output(raw, CompanySummaryResult)
        elif isinstance(raw, dict):
            encoded = json.dumps(raw, ensure_ascii=False, allow_nan=False)
            result = parse_structured_output(encoded, CompanySummaryResult)
        else:
            raise ValueError
    except (StructuredOutputError, TypeError, ValueError):
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID") from None
    if (not result.company_name.strip() or len(result.company_name) > 200
            or not result.industry.strip() or len(result.industry) > 200
            or not result.summary.strip() or len(result.summary) > 3_000
            or len(result.key_signals) > MAX_SUMMARY_SIGNALS):
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    for signal in result.key_signals:
        if (not isinstance(signal, str) or not signal.strip()
                or len(signal) > 300 or "\x00" in signal):
            raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    if "\x00" in result.company_name or "\x00" in result.industry or "\x00" in result.summary:
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    if company_name is not None:
        # The generated name must be the verified company (or one of its
        # verified aliases); otherwise the revision would describe another
        # employer under this company's identity.
        # Exact text covers non-Latin names; the company form covers legal suffixes.
        names = [value for value in (company_name, *verified_aliases)
                 if isinstance(value, str)]
        if not any(
            normalize(result.company_name)
            and normalize(result.company_name) in {normalize(value) for value in names}
            for normalize in (_normalize_support_text, normalize_company_name)
        ):
            raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    if not _summary_has_source_support(result, source_snapshot):
        raise ValueError("COMPANY_CONTEXT_SUMMARY_UNSUPPORTED")
    content = _canonical_bytes(result.model_dump()).decode("utf-8")
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    return result, content, hashlib.sha256(content.encode("utf-8")).hexdigest()


def _snapshot_evidence(response, source_url):
    status = getattr(response, "status_code", None)
    if type(status) is not int or not 200 <= status < 300:
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    content = getattr(response, "content", None)
    if (not isinstance(content, (bytes, bytearray)) or not content
            or len(content) > MAX_RESPONSE_BYTES):
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    raw = bytes(content)
    if b"\x00" in raw:
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    text = raw.decode("utf-8", errors="replace")
    final_url = str(getattr(response, "url", "") or source_url)
    final_url, _ = _source_url(final_url)
    headers = getattr(response, "headers", None) or {}
    try:
        content_type = str(headers.get("content-type", "") or "")[:200]
    except Exception:
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID") from None
    snapshot = {
        "schema_version": 1,
        "source_url": source_url,
        "final_url": final_url,
        "status_code": status,
        "content_type": content_type,
        "response_sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at": now(),
        "text_length": len(text),
        "text_excerpt": text[:MAX_SOURCE_EXCERPT_CHARS],
    }
    if len(_canonical_bytes(snapshot)) > MAX_SOURCE_SNAPSHOT_BYTES:
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    return snapshot, _digest(snapshot), raw


def _first_party_response(source_url, *, client=None, check=None,
                          timeout_seconds=30):
    if client is None:
        if (type(timeout_seconds) not in (int, float)
                or not math.isfinite(timeout_seconds)
                or not 2 <= timeout_seconds <= 90):
            raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
        bounded = PublicCompanyClient(
            source_url, check=check, total_timeout=timeout_seconds,
        )
        try:
            return bounded.get(source_url)
        except PublicFetchError:
            raise ValueError("COMPANY_CONTEXT_FETCH_FAILED") from None
        except Exception:
            raise ValueError("COMPANY_CONTEXT_FETCH_FAILED") from None
        finally:
            bounded.close()
    if not callable(getattr(client, "get", None)):
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    try:
        return client.get(source_url)
    except Exception:
        raise ValueError("COMPANY_CONTEXT_FETCH_FAILED") from None


def fetch_first_party_snapshot(source_url, *, client=None, check=None,
                               timeout_seconds=30):
    """Fetch one already-verified first-party page into a bounded snapshot."""
    source_url, _ = _source_url(source_url)
    response = _first_party_response(
        source_url, client=client, check=check, timeout_seconds=timeout_seconds,
    )
    snapshot, snapshot_sha256, _ = _snapshot_evidence(response, source_url)
    return snapshot, snapshot_sha256


def _verified_aliases(connection, company_id, company_name):
    """Return only verified aliases uniquely owned by this exact company."""
    rows = [dict(row) for row in connection.execute(select(
        m.company_aliases.c.company_id,
        m.company_aliases.c.alias,
        m.company_aliases.c.normalized_alias,
    ).where(m.company_aliases.c.verified.is_(True))).mappings()]
    owners = {}
    for row in rows:
        owners.setdefault(row["normalized_alias"], set()).add(row["company_id"])
    company_identity = normalize_company_name(company_name)
    aliases = {}
    for row in rows:
        if row["company_id"] != company_id:
            continue
        normalized = row["normalized_alias"]
        if owners.get(normalized) != {company_id}:
            continue
        alias = row["alias"]
        if (not isinstance(alias, str) or not alias or len(alias) > 500
                or any(ord(char) < 32 and char not in "\t\n\r" for char in alias)):
            continue
        alias_identity = normalize_company_name(alias)
        if (not alias_identity or len(alias_identity) > 200
                or alias_identity == company_identity
                or alias_identity in aliases):
            continue
        aliases[alias_identity] = alias
    return tuple(aliases[key] for key in sorted(aliases))


def _extract_statement(response_bytes, snapshot, company_name, verified_aliases):
    try:
        statement = extract_employer_statement(
            response_bytes,
            response_url=snapshot["final_url"],
            approved_response_origin=response_origin(snapshot["final_url"]),
            company_name=company_name,
            verified_aliases=verified_aliases,
        )
    except ValueError:
        raise ValueError("COMPANY_CONTEXT_STATEMENT_INVALID") from None
    if statement is None:
        return None
    if (not is_valid_employer_statement_provenance(
                statement, response_url=snapshot["final_url"],
                response_sha256=snapshot["response_sha256"])
            or statement["response_sha256"] != snapshot["response_sha256"]
            or statement["canonical_url"]
            != canonical_response_url(snapshot["final_url"])):
        raise ValueError("COMPANY_CONTEXT_STATEMENT_INVALID")
    return statement


def _snapshot_integrity(row):
    snapshot = row.get("source_snapshot")
    if not isinstance(snapshot, dict):
        return False
    keys = set(snapshot)
    if keys not in {
        _SNAPSHOT_KEYS,
        _SNAPSHOT_KEYS | {_STATEMENT_SNAPSHOT_KEY},
    }:
        return False
    if (snapshot.get("schema_version") != 1
            or snapshot.get("source_url") != row.get("source_url")
            or not isinstance(snapshot.get("final_url"), str)
            or type(snapshot.get("status_code")) is not int
            or not isinstance(snapshot.get("content_type"), str)
            or not isinstance(snapshot.get("response_sha256"), str)
            or not isinstance(snapshot.get("fetched_at"), str)
            or type(snapshot.get("text_length")) is not int
            or snapshot.get("text_length") < 0
            or not isinstance(snapshot.get("text_excerpt"), str)
            or len(snapshot.get("text_excerpt")) > MAX_SOURCE_EXCERPT_CHARS):
        return False
    if _STATEMENT_SNAPSHOT_KEY in snapshot:
        statement = snapshot.get(_STATEMENT_SNAPSHOT_KEY)
        if (not is_valid_employer_statement_provenance(
                statement, response_url=snapshot["final_url"],
                response_sha256=snapshot.get("response_sha256"))
                or statement["response_sha256"] != snapshot.get("response_sha256")):
            return False
        try:
            _, statement_host = _source_url(statement["canonical_url"])
        except (TypeError, ValueError):
            return False
        if not _within_domain(statement_host, row.get("verified_domain") or ""):
            return False
    try:
        encoded = _canonical_bytes(snapshot)
    except (TypeError, ValueError):
        return False
    if len(encoded) > MAX_SOURCE_SNAPSHOT_BYTES:
        return False
    return _digest(snapshot) == row.get("source_snapshot_sha256")


def _binding_aliases(connection, company_id):
    """Verified aliases that may name a company in a summary (former names excluded)."""
    return tuple(connection.execute(select(m.company_aliases.c.alias).where(
        m.company_aliases.c.company_id == company_id,
        m.company_aliases.c.verified.is_(True),
        m.company_aliases.c.alias_type != "FORMER",
    )).scalars())


def _company_name_bound(connection, row):
    """True when the generated company_name is still the company's current name or a verified alias.

    A company can be renamed after a revision was approved; the summary must
    then stop describing the employer under the new name.
    """
    try:
        content = json.loads(row["content"])
    except (TypeError, ValueError):
        return False
    generated = content.get("company_name") if isinstance(content, dict) else None
    if not isinstance(generated, str):
        return False
    current = connection.execute(select(m.companies.c.name).where(
        m.companies.c.id == row["company_id"])).scalar_one_or_none()
    if not isinstance(current, str) or not current.strip():
        return False
    # Match generation's accepted names exactly: the current name plus verified
    # aliases that are uniquely owned by this company and are not former names.
    verified = _verified_aliases(connection, row["company_id"], current)
    name_aliases = _binding_aliases(connection, row["company_id"])
    names = [current, *(alias for alias in verified if alias in name_aliases)]
    return any(
        normalize(generated) and normalize(generated) == normalize(value)
        for value in names
        for normalize in (_normalize_support_text, normalize_company_name)
    )


def _display(connection, row, *, replayed=False):
    result = dict(row)
    result["user_reviewed"] = result["review_state"] in {"APPROVED", "REJECTED"}
    result["user_approved"] = result["review_state"] == "APPROVED"
    integrity = (
        isinstance(result.get("content"), str)
        and hashlib.sha256(result["content"].encode("utf-8")).hexdigest()
        == result.get("content_sha256")
    )
    snapshot_integrity = _snapshot_integrity(result)
    result["content_integrity"] = "VALID" if integrity else "MISMATCH"
    result["source_snapshot_integrity"] = "VALID" if snapshot_integrity else "MISMATCH"
    supported = bool(integrity and snapshot_integrity
                     and _stored_summary_has_source_support(result))
    result["source_support"] = "SUPPORTED" if supported else "UNSUPPORTED"
    name_bound = _company_name_bound(connection, row)
    result["company_name_bound"] = name_bound
    proof = _identity_for_source_url(
        connection, row["company_source_id"], row["source_url"], row["company_id"],
    )
    current = bool(
        proof and row["identity_status"] == "VERIFIED"
        and row["verified_domain"] == proof["verified_domain"]
        and row["source_identity_method"] == proof["source_identity_method"]
        and row["source_host"] == proof["source_host"]
    )
    result["identity_status_recorded"] = row["identity_status"]
    result["identity_status"] = "VERIFIED" if current else "UNVERIFIED"
    profile_version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == row["profile_id"])).scalar_one_or_none()
    result["profile_current"] = profile_version == row["profile_version"]
    if (not current or not integrity or not snapshot_integrity or not supported
            or not name_bound or not result["profile_current"]):
        result["user_approved"] = False
    result["replayed"] = bool(replayed)
    return result


def _prior_request(connection, profile_id, source_id, request_id):
    return connection.execute(select(m.company_intelligence_revisions).where(
        m.company_intelligence_revisions.c.profile_id == profile_id,
        m.company_intelligence_revisions.c.company_source_id == source_id,
        m.company_intelligence_revisions.c.request_id == request_id,
    )).mappings().one_or_none()


def _check_replay(prior, *, source_url, profile_version):
    if (prior["source_url"] != source_url
            or prior["profile_version"] != profile_version):
        raise ValueError("COMPANY_CONTEXT_REQUEST_CONFLICT")
    return prior


def _latest_revision(connection, profile_id, source_id):
    return int(connection.execute(select(func.coalesce(
        func.max(m.company_intelligence_revisions.c.revision), 0)).where(
            m.company_intelligence_revisions.c.profile_id == profile_id,
            m.company_intelligence_revisions.c.company_source_id == source_id,
        )).scalar_one())


def _require_scope(company_source_id, profile_id):
    source_id = str(company_source_id or "").strip()
    profile_id = str(profile_id or "").strip()
    if not source_id:
        raise ValueError("COMPANY_CONTEXT_SOURCE_REQUIRED")
    if not profile_id:
        raise ValueError("COMPANY_CONTEXT_PROFILE_REQUIRED")
    return source_id, profile_id


def refresh_company_context(store, company_source_id, *, profile_id,
                            expected_profile_version, expected_revision,
                            request_id, source_url, summarize, client=None,
                            check=None, timeout_seconds=30):
    """Refresh one verified source into a new immutable unapproved revision.

    Any failed fetch, invalid typed summary, stale source/profile/revision or
    caller conflict raises before writing; existing revisions are never
    updated.  ``summarize`` receives bounded first-party evidence and only
    verified, user-approved facts from the selected profile version.
    """
    source_id = str(company_source_id or "").strip()
    profile_id = str(profile_id or "").strip()
    if not source_id:
        raise ValueError("COMPANY_CONTEXT_SOURCE_REQUIRED")
    if not profile_id:
        raise ValueError("COMPANY_CONTEXT_PROFILE_REQUIRED")
    if (not isinstance(expected_profile_version, str)
            or not expected_profile_version.strip()):
        raise ValueError("COMPANY_CONTEXT_PROFILE_VERSION_INVALID")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("COMPANY_CONTEXT_REVISION_INVALID")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("COMPANY_CONTEXT_REQUEST_ID_INVALID")
    if not callable(summarize):
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
    source_url, _ = _source_url(source_url)

    with store.engine.connect() as connection:
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id)).mappings().one_or_none()
        if source is None:
            raise ValueError("COMPANY_CONTEXT_SOURCE_NOT_FOUND")
        proof = _identity_for_source_url(
            connection, source_id, source_url, source["company_id"],
        )
        if proof is None:
            raise ValueError("COMPANY_CONTEXT_SOURCE_UNVERIFIED")
        prior = _prior_request(connection, profile_id, source_id, request_id)
        if prior is not None:
            prior = _check_replay(
                prior, source_url=source_url,
                profile_version=expected_profile_version,
            )
            return _display(connection, prior, replayed=True)
        if _latest_revision(connection, profile_id, source_id) != expected_revision:
            raise ValueError("COMPANY_CONTEXT_REVISION_STALE")
        company = connection.execute(select(m.companies.c.name).where(
            m.companies.c.id == source["company_id"])).scalar_one_or_none()
        verified_aliases = _verified_aliases(
            connection, source["company_id"], str(company or ""),
        )
        name_aliases = _binding_aliases(connection, source["company_id"])
    facts, facts_sha256 = _profile_and_facts(
        store, profile_id, expected_profile_version,
    )

    response = _first_party_response(
        source_url, client=client, check=check, timeout_seconds=timeout_seconds,
    )
    snapshot, snapshot_sha256, response_bytes = _snapshot_evidence(
        response, source_url,
    )
    _, final_host = _source_url(snapshot["final_url"])
    if not _within_domain(final_host, proof["verified_domain"]):
        raise ValueError("COMPANY_CONTEXT_SOURCE_UNVERIFIED")
    if snapshot["source_url"] != source_url:
        raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
    statement = _extract_statement(
        response_bytes, snapshot, str(company or ""), verified_aliases,
    )
    if statement is not None:
        snapshot = {**snapshot, _STATEMENT_SNAPSHOT_KEY: statement}
        if len(_canonical_bytes(snapshot)) > MAX_SOURCE_SNAPSHOT_BYTES:
            raise ValueError("COMPANY_CONTEXT_FETCH_INVALID")
        snapshot_sha256 = _digest(snapshot)

    summary_input = {
        "schema_version": 1,
        "company": {
            "id": source["company_id"],
            "name": str(company or ""),
        },
        "source": {
            "company_source_id": source_id,
            "source_url": source_url,
            "verified_domain": proof["verified_domain"],
            "source_identity_method": proof["source_identity_method"],
            "source_snapshot": snapshot,
            "source_snapshot_sha256": snapshot_sha256,
        },
        "approved_profile": {
            "profile_id": profile_id,
            "profile_version": expected_profile_version,
            "approved_facts": facts,
        },
    }
    try:
        raw_summary = summarize(summary_input)
    except Exception:
        raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID") from None
    _, content, content_sha256 = _summary_result(
        raw_summary, snapshot, company_name=str(company or ""),
        # Aliases must be uniquely owned by this company and not a former name.
        verified_aliases=tuple(
            alias for alias in verified_aliases if alias in name_aliases
        ),
    )

    revision_id = identity(
        "company-intelligence-revision", profile_id, source_id, request_id,
    )
    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current_source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id,
        ).with_for_update()).mappings().one_or_none()
        if current_source is None:
            raise ValueError("COMPANY_CONTEXT_SOURCE_NOT_FOUND")
        current_proof = _identity_for_source_url(
            connection, source_id, source_url, current_source["company_id"],
        )
        if (current_proof is None or current_source["company_id"] != source["company_id"]
                or current_proof != proof):
            raise ValueError("COMPANY_CONTEXT_SOURCE_STALE")
        current_facts, current_facts_sha256 = _profile_facts_on_connection(
            store, connection, profile_id, expected_profile_version,
        )
        if (current_facts_sha256 != facts_sha256
                or current_facts != facts):
            raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
        prior = _prior_request(connection, profile_id, source_id, request_id)
        if prior is not None:
            prior = _check_replay(
                prior, source_url=source_url,
                profile_version=expected_profile_version,
            )
            return _display(connection, prior, replayed=True)
        latest = _latest_revision(connection, profile_id, source_id)
        if latest != expected_revision:
            raise ValueError("COMPANY_CONTEXT_REVISION_STALE")
        if not _company_name_bound(connection, {
            "company_id": current_source["company_id"],
            "content": content,
        }):
            raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
        revision = latest + 1
        row = {
            "id": revision_id,
            "company_id": current_source["company_id"],
            "company_source_id": source_id,
            "profile_id": profile_id,
            "profile_version": expected_profile_version,
            "revision": revision,
            "request_id": request_id,
            "content": content,
            "content_origin": "GENERATED",
            "content_status": "SOURCE_GROUNDED",
            "content_sha256": content_sha256,
            "source_url": source_url,
            "source_host": proof["source_host"],
            "verified_domain": proof["verified_domain"],
            "source_identity_method": proof["source_identity_method"],
            "identity_status": "VERIFIED",
            "source_snapshot": snapshot,
            "source_snapshot_sha256": snapshot_sha256,
            "approved_fact_ids": [fact["fact_id"] for fact in facts],
            "approved_facts_sha256": facts_sha256,
            "review_state": "PENDING",
            "reviewed_at": None,
            "created_at": timestamp,
        }
        upsert(connection, m.company_intelligence_revisions, row)
        current = connection.execute(select(m.company_intelligence_revisions).where(
            m.company_intelligence_revisions.c.id == revision_id,
        )).mappings().one_or_none()
        if current is None:
            raise ValueError("COMPANY_CONTEXT_REFRESH_CONFLICT")
        if (current["content_sha256"] != content_sha256
                or current["source_snapshot_sha256"] != snapshot_sha256
                or current["request_id"] != request_id
                or current["revision"] != revision):
            raise ValueError("COMPANY_CONTEXT_REQUEST_CONFLICT")
        return _display(connection, current)


def review_generated_company_context(store, revision_id, *, approved,
                                     content_sha256, profile_id,
                                     company_source_id):
    """Record one explicit review on a pending revision in its exact scope."""
    if type(approved) is not bool:
        raise ValueError("COMPANY_CONTEXT_REVIEW_INVALID")
    if not isinstance(content_sha256, str) or not _SHA256.fullmatch(content_sha256):
        raise ValueError("COMPANY_CONTEXT_CONTENT_CHANGED")
    source_id, profile_id = _require_scope(company_source_id, profile_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        scope = (
            m.company_intelligence_revisions.c.id == revision_id,
            m.company_intelligence_revisions.c.profile_id == profile_id,
            m.company_intelligence_revisions.c.company_source_id == source_id,
        )
        row = connection.execute(select(m.company_intelligence_revisions).where(
            *scope).with_for_update()).mappings().one_or_none()
        if row is None:
            raise ValueError("COMPANY_CONTEXT_REVISION_NOT_FOUND")
        actual_hash = hashlib.sha256(row["content"].encode("utf-8")).hexdigest()
        if (actual_hash != row["content_sha256"] or content_sha256 != actual_hash
                or not _snapshot_integrity(row)):
            raise ValueError("COMPANY_CONTEXT_CONTENT_CHANGED")
        wanted_state = "APPROVED" if approved else "REJECTED"
        if row["review_state"] != "PENDING":
            if row["review_state"] == wanted_state:
                return _display(connection, row)
            raise ValueError("COMPANY_CONTEXT_REVIEW_CONFLICT")
        if approved:
            if not _stored_summary_has_source_support(row):
                raise ValueError("COMPANY_CONTEXT_SUMMARY_UNSUPPORTED")
            if not _company_name_bound(connection, row):
                raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
            proof = _identity_for_source_url(
                connection, row["company_source_id"], row["source_url"],
                row["company_id"],
            )
            if (proof is None or row["identity_status"] != "VERIFIED"
                    or row["verified_domain"] != proof["verified_domain"]
                    or row["source_identity_method"] != proof["source_identity_method"]
                    or row["source_host"] != proof["source_host"]):
                raise ValueError("COMPANY_CONTEXT_SOURCE_UNVERIFIED")
            facts, facts_sha256 = _profile_facts_on_connection(
                store, connection, row["profile_id"], row["profile_version"],
            )
            if (facts_sha256 != row["approved_facts_sha256"]
                    or [fact["fact_id"] for fact in facts]
                    != list(row["approved_fact_ids"])):
                raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
        timestamp = now()
        changed = connection.execute(m.company_intelligence_revisions.update().where(
            *scope).values(review_state=wanted_state, reviewed_at=timestamp))
        if changed.rowcount != 1:
            raise ValueError("COMPANY_CONTEXT_REVISION_NOT_FOUND")
        current = connection.execute(select(m.company_intelligence_revisions).where(
            *scope)).mappings().one()
        return _display(connection, current)


def restore_generated_company_context(store, revision_id, *, profile_id,
                                      company_source_id, expected_profile_version,
                                      request_id):
    """Append a new pending proposal from a stored generated revision.

    No first-party fetch or model call occurs. The restored proposal copies the
    chosen revision's content and source snapshot, stays unapproved and keeps
    the existing revision history intact; explicit review is required again.
    """
    if (not isinstance(revision_id, str) or not revision_id
            or len(revision_id) > 200):
        raise ValueError("COMPANY_CONTEXT_REVISION_NOT_FOUND")
    if (not isinstance(expected_profile_version, str)
            or not expected_profile_version.strip()):
        raise ValueError("COMPANY_CONTEXT_PROFILE_VERSION_INVALID")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("COMPANY_CONTEXT_REQUEST_ID_INVALID")
    source_id, profile_id = _require_scope(company_source_id, profile_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        source = connection.execute(select(m.company_sources).where(
            m.company_sources.c.id == source_id,
        ).with_for_update()).mappings().one_or_none()
        if source is None:
            raise ValueError("COMPANY_CONTEXT_SOURCE_NOT_FOUND")
        target = connection.execute(select(m.company_intelligence_revisions).where(
            m.company_intelligence_revisions.c.id == revision_id,
            m.company_intelligence_revisions.c.profile_id == profile_id,
            m.company_intelligence_revisions.c.company_source_id == source_id,
        )).mappings().one_or_none()
        if target is None:
            raise ValueError("COMPANY_CONTEXT_REVISION_NOT_FOUND")
        prior = _prior_request(connection, profile_id, source_id, request_id)
        if prior is not None:
            if (prior["revision"] > target["revision"]
                    and prior["content_sha256"] == target["content_sha256"]
                    and prior["source_snapshot_sha256"]
                    == target["source_snapshot_sha256"]
                    and prior["approved_facts_sha256"]
                    == target["approved_facts_sha256"]
                    and prior["profile_version"] == expected_profile_version
                    and prior["profile_version"] == target["profile_version"]
                    and prior["source_url"] == target["source_url"]
                    and prior["company_id"] == target["company_id"]):
                return _display(connection, prior, replayed=True)
            raise ValueError("COMPANY_CONTEXT_REQUEST_CONFLICT")
        actual_hash = hashlib.sha256(
            target["content"].encode("utf-8")).hexdigest()
        if (actual_hash != target["content_sha256"]
                or not _snapshot_integrity(target)):
            raise ValueError("COMPANY_CONTEXT_CONTENT_CHANGED")
        proof = _identity_for_source_url(
            connection, source_id, target["source_url"], source["company_id"],
        )
        if proof is None:
            raise ValueError("COMPANY_CONTEXT_SOURCE_UNVERIFIED")
        if (target["company_id"] != source["company_id"]
                or target["verified_domain"] != proof["verified_domain"]
                or target["source_identity_method"]
                != proof["source_identity_method"]
                or target["source_host"] != proof["source_host"]):
            raise ValueError("COMPANY_CONTEXT_SOURCE_STALE")
        facts, facts_sha256 = _profile_facts_on_connection(
            store, connection, profile_id, expected_profile_version,
        )
        if (facts_sha256 != target["approved_facts_sha256"]
                or [fact["fact_id"] for fact in facts]
                != list(target["approved_fact_ids"])):
            raise ValueError("COMPANY_CONTEXT_PROFILE_STALE")
        if not _stored_summary_has_source_support(target):
            raise ValueError("COMPANY_CONTEXT_SUMMARY_UNSUPPORTED")
        if not _company_name_bound(connection, target):
            raise ValueError("COMPANY_CONTEXT_SUMMARY_INVALID")
        latest = _latest_revision(connection, profile_id, source_id)
        revision = latest + 1
        restored_id = identity(
            "company-intelligence-revision", profile_id, source_id, request_id,
        )
        row = {
            "id": restored_id,
            "company_id": source["company_id"],
            "company_source_id": source_id,
            "profile_id": profile_id,
            "profile_version": expected_profile_version,
            "revision": revision,
            "request_id": request_id,
            "content": target["content"],
            "content_origin": "GENERATED",
            "content_status": "SOURCE_GROUNDED",
            "content_sha256": target["content_sha256"],
            "source_url": target["source_url"],
            "source_host": proof["source_host"],
            "verified_domain": proof["verified_domain"],
            "source_identity_method": proof["source_identity_method"],
            "identity_status": "VERIFIED",
            "source_snapshot": deepcopy(target["source_snapshot"]),
            "source_snapshot_sha256": target["source_snapshot_sha256"],
            "approved_fact_ids": [fact["fact_id"] for fact in facts],
            "approved_facts_sha256": facts_sha256,
            "review_state": "PENDING",
            "reviewed_at": None,
            "created_at": now(),
        }
        upsert(connection, m.company_intelligence_revisions, row)
        current = connection.execute(select(m.company_intelligence_revisions).where(
            m.company_intelligence_revisions.c.id == restored_id,
        )).mappings().one_or_none()
        if current is None:
            raise ValueError("COMPANY_CONTEXT_REFRESH_CONFLICT")
        if (current["content_sha256"] != row["content_sha256"]
                or current["source_snapshot_sha256"]
                != row["source_snapshot_sha256"]
                or current["revision"] != revision
                or current["request_id"] != request_id):
            raise ValueError("COMPANY_CONTEXT_REQUEST_CONFLICT")
        return _display(connection, current)


def list_generated_company_contexts(store, company_source_id, *, profile_id):
    """Return immutable generated revisions newest first for the exact scope."""
    source_id, profile_id = _require_scope(company_source_id, profile_id)
    with store.engine.connect() as connection:
        rows = connection.execute(select(m.company_intelligence_revisions).where(
            m.company_intelligence_revisions.c.company_source_id == source_id,
            m.company_intelligence_revisions.c.profile_id == profile_id,
        ).order_by(
            m.company_intelligence_revisions.c.revision.desc(),
            m.company_intelligence_revisions.c.created_at.desc(),
        )).mappings()
        return [_display(connection, row) for row in rows]


def approved_generated_company_context(store, company_source_id, profile_id, *, connection=None):
    """Return the newest approved generated revision that still passes fences."""
    source_id, profile_id = _require_scope(company_source_id, profile_id)
    def select_approved(connection):
        rows = connection.execute(select(m.company_intelligence_revisions).where(
            m.company_intelligence_revisions.c.company_source_id == source_id,
            m.company_intelligence_revisions.c.profile_id == profile_id,
            m.company_intelligence_revisions.c.review_state == "APPROVED",
        ).order_by(
            m.company_intelligence_revisions.c.revision.desc(),
        )).mappings()
        try:
            for row in rows:
                item = _display(connection, row)
                if not item["user_approved"]:
                    continue
                try:
                    facts, facts_sha256 = _profile_and_facts(
                        store, profile_id, row["profile_version"],
                    )
                except ValueError:
                    continue
                if (facts_sha256 != row["approved_facts_sha256"]
                        or [fact["fact_id"] for fact in facts]
                        != list(row["approved_fact_ids"])):
                    continue
                return item
        finally:
            rows.close()
    if connection is not None:
        return select_approved(connection)
    with store.engine.connect() as owned_connection:
        return select_approved(owned_connection)
