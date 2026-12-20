"""Pure, bounded extraction of an employer-attributed structured statement.

This module extracts provenance-bearing text only. It does not establish
company authority, verify a domain, persist evidence, or fetch a response.
Callers must supply the current company name and only uniquely verified aliases
after they have established the existing source authority.
"""
from __future__ import annotations

import hashlib
from html import unescape
import json
import math
import re
import unicodedata
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from bs4.element import NavigableString

from services.company_discovery.application_links import (
    MAX_JSONLD_DEPTH,
    MAX_JSONLD_NODES,
    MAX_JSONLD_SCRIPTS,
    MAX_SCRIPT_BYTES,
    _Scripts,
    _unique_object,
)
from services.discovery.sources.structured_text import _BLOCK_TAGS
from services.normalization.jobs import normalize_company_name


_MAX_RESPONSE_BYTES = 2_000_000
_MAX_RAW_STATEMENT_BYTES = 16_000
_MAX_STATEMENT_CHARS = 2_000
_MAX_RAW_IDENTITY_CHARS = 500
_MAX_RAW_IDENTITY_BYTES = 1_000
_MAX_NORMALIZED_IDENTITY_CHARS = 200
_MAX_ALIAS_COUNT = 100
_MAX_IDENTITY_TOTAL_CHARS = 4_096
_MAX_IDENTITY_TOTAL_BYTES = 8_192
_ORGANIZATION_TYPES = {
    "organization",
    "https://schema.org/organization",
    "http://schema.org/organization",
}
_STATEMENT_RECORD_KEYS = frozenset({
    "statement_kind", "statement", "organization_name", "attribution",
    "canonical_url", "response_sha256", "statement_sha256",
})
_HORIZONTAL_SPACE = re.compile(r"[\t\f\v ]+")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _origin_tuple(value: str) -> tuple[str, str, int | None]:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 2_000:
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as error:
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID") from error
    if (parsed.scheme.casefold() != "https" or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.netloc.endswith(":") or "\\" in parsed.netloc):
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID")
    scheme = parsed.scheme.casefold()
    if port not in (None, 443):
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID")
    try:
        host = hostname.encode("idna").decode("ascii").casefold().rstrip(".")
    except UnicodeError as error:
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID") from error
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2 or any(not _HOST_LABEL.fullmatch(label) for label in labels)
            or labels[-1].isdigit()):
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_INVALID")
    return scheme, host, None


def _canonical_response_url(value: str) -> str:
    origin = _origin_tuple(value)
    parsed = urlsplit(value)
    host = origin[1]
    netloc = host
    # _origin_tuple accepts only the scheme's default port; omit it in the
    # canonical URL so equivalent approved-origin spellings hash identically.
    path = parsed.path or "/"
    # Query strings and fragments may contain user or session data and are not
    # needed to attribute a statement to its approved origin and page path.
    return urlunsplit((origin[0], netloc, path, "", ""))


def _same_origin_url(value: str, base_url: str, approved_origin: tuple[str, str, int | None]) -> None:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > 2_000):
        raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_URL_INVALID")
    try:
        absolute = urljoin(base_url, value)
    except ValueError as error:
        raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_URL_INVALID") from error
    try:
        organization_origin = _origin_tuple(absolute)
    except ValueError as error:
        raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_URL_INVALID") from error
    if organization_origin != approved_origin:
        raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_ORIGIN_MISMATCH")


def _is_organization(value: dict) -> bool:
    raw_types = value.get("@type")
    types = [raw_types] if isinstance(raw_types, str) else raw_types
    return isinstance(types, list) and any(
        isinstance(item, str) and item.casefold() in _ORGANIZATION_TYPES
        for item in types
    )


def _jsonld_organizations(document: str) -> list[dict]:
    parser = _Scripts()
    try:
        parser.feed(document)
        parser.close()
    except (ValueError, RecursionError) as error:
        raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID") from error
    if (parser.ambiguous_attributes or parser._active
            or len(parser.scripts) > MAX_JSONLD_SCRIPTS):
        raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID")

    organizations: list[dict] = []
    visited = 0

    def visit(value, depth=0):
        nonlocal visited
        visited += 1
        if visited > MAX_JSONLD_NODES or depth > MAX_JSONLD_DEPTH:
            raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_LIMIT")
        if isinstance(value, dict):
            if _is_organization(value):
                organizations.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                visit(child, depth + 1)

    def reject_non_finite(value):
        raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID")

    def finite_float(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID")
        return result

    for script in parser.scripts:
        try:
            if len(script.encode("utf-8")) > MAX_SCRIPT_BYTES:
                raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_LIMIT")
            duplicate_keys = []
            parsed = json.loads(
                script,
                object_pairs_hook=lambda pairs: _unique_object(pairs, duplicate_keys),
                parse_float=finite_float,
                parse_constant=reject_non_finite,
            )
        except ValueError as error:
            code = str(error)
            if code.startswith("EMPLOYER_STATEMENT_"):
                raise
            raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID") from error
        except (TypeError, RecursionError) as error:
            raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID") from error
        if duplicate_keys:
            raise ValueError("EMPLOYER_STATEMENT_STRUCTURED_DATA_INVALID")
        visit(parsed)
    return organizations


def _normalized_statement(value: str, maximum_chars: int) -> str:
    if not isinstance(value, str):
        raise ValueError("EMPLOYER_STATEMENT_TEXT_INVALID")
    try:
        if len(value.encode("utf-8")) > _MAX_RAW_STATEMENT_BYTES:
            raise ValueError("EMPLOYER_STATEMENT_TEXT_LIMIT")
    except UnicodeEncodeError as error:
        raise ValueError("EMPLOYER_STATEMENT_TEXT_INVALID") from error
    if any(unicodedata.category(char) == "Cc" and char not in "\t\n\r" for char in value):
        raise ValueError("EMPLOYER_STATEMENT_TEXT_INVALID")
    # Match the established plain-text policy: decode entities twice, parse
    # the unchanged markup, then remove non-visible content before extracting
    # text. Joining surviving nodes with spaces preserves LF within each node
    # without rewriting markup tokens or letting excluded tags leak text.
    decoded = value
    for _ in range(2):
        decoded = unescape(decoded)
    parsed = BeautifulSoup(decoded, "html.parser")
    for element in parsed(("script", "style", "noscript")):
        element.decompose()
    for element in list(parsed.find_all("br")):
        element.replace_with(NavigableString("\n"))
    for element in list(parsed.find_all("li")):
        element.insert_before(NavigableString("\n- "))
        element.insert_after(NavigableString("\n"))
    for element in list(parsed.find_all(_BLOCK_TAGS)):
        element.insert_before(NavigableString("\n"))
        element.insert_after(NavigableString("\n"))
    text = parsed.get_text("", strip=False)
    if any(unicodedata.category(char) == "Cc" and char not in "\t\n\r" for char in text):
        raise ValueError("EMPLOYER_STATEMENT_TEXT_INVALID")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFC", text)
    lines = [_HORIZONTAL_SPACE.sub(" ", line).strip() for line in text.split("\n")]
    normalized = "\n".join(line for line in lines if line)
    if not normalized:
        raise ValueError("EMPLOYER_STATEMENT_TEXT_INVALID")
    if len(normalized) > maximum_chars:
        raise ValueError("EMPLOYER_STATEMENT_TEXT_LIMIT")
    return normalized


def _identity_name(value: str, error_code: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_RAW_IDENTITY_CHARS:
        raise ValueError(error_code)
    if any(unicodedata.category(char) == "Cc" and char not in "\t\n\r" for char in value):
        raise ValueError(error_code)
    try:
        if len(value.encode("utf-8")) > _MAX_RAW_IDENTITY_BYTES:
            raise ValueError(error_code)
    except UnicodeEncodeError as error:
        raise ValueError(error_code) from error
    normalized = normalize_company_name(value)
    if (not normalized or len(normalized) > _MAX_NORMALIZED_IDENTITY_CHARS
            or any(unicodedata.category(char) == "Cc" for char in normalized)):
        raise ValueError(error_code)
    return normalized


def extract_employer_statement(
    response_bytes: bytes,
    *,
    response_url: str,
    approved_response_origin: str,
    company_name: str,
    verified_aliases=(),
    max_statement_chars: int = _MAX_STATEMENT_CHARS,
) -> dict | None:
    """Return one attributed Organization description, or ``None`` if absent/ambiguous.

    ``verified_aliases`` must contain only aliases already proven unique for
    this company by the caller. The supplied response and every Organization
    ``url``/``@id`` must resolve to the exact approved response origin. This
    function returns provenance data only; it does not grant verified status.
    Malformed, oversized, or mismatched inputs raise a stable ``ValueError``.
    ``approved_response_origin`` is the verified expected source origin from
    the caller's authority check; ``response_url`` must be the actual final URL
    returned by the existing bounded HTTPS client. This function cannot prove
    the expected origin or decide that a supplied alias is verified.
    """
    if not isinstance(response_bytes, bytes):
        raise ValueError("EMPLOYER_STATEMENT_RESPONSE_INVALID")
    if not response_bytes or len(response_bytes) > _MAX_RESPONSE_BYTES:
        raise ValueError("EMPLOYER_STATEMENT_RESPONSE_SIZE_INVALID")
    if (type(max_statement_chars) is not int or not 1 <= max_statement_chars <= _MAX_STATEMENT_CHARS):
        raise ValueError("EMPLOYER_STATEMENT_LIMIT_INVALID")
    company_identity = _identity_name(company_name, "EMPLOYER_STATEMENT_COMPANY_INVALID")
    if (not isinstance(verified_aliases, (list, tuple))
            or len(verified_aliases) > _MAX_ALIAS_COUNT):
        raise ValueError("EMPLOYER_STATEMENT_ALIAS_INVALID")
    aliases = set()
    identity_total_chars = len(company_name)
    try:
        identity_total_bytes = len(company_name.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("EMPLOYER_STATEMENT_COMPANY_INVALID") from error
    for alias in verified_aliases:
        normalized_alias = _identity_name(alias, "EMPLOYER_STATEMENT_ALIAS_INVALID")
        identity_total_chars += len(alias)
        try:
            identity_total_bytes += len(alias.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise ValueError("EMPLOYER_STATEMENT_ALIAS_INVALID") from error
        if normalized_alias == company_identity or normalized_alias in aliases:
            raise ValueError("EMPLOYER_STATEMENT_ALIAS_AMBIGUOUS")
        aliases.add(normalized_alias)
    normalized_total_chars = len(company_identity) + sum(map(len, aliases))
    if (identity_total_chars > _MAX_IDENTITY_TOTAL_CHARS
            or identity_total_bytes > _MAX_IDENTITY_TOTAL_BYTES
            or normalized_total_chars > _MAX_IDENTITY_TOTAL_CHARS):
        raise ValueError("EMPLOYER_STATEMENT_IDENTITY_LIMIT")
    accepted_names = {company_identity, *aliases}

    canonical_url = _canonical_response_url(response_url)
    exact_origin = _origin_tuple(approved_response_origin)
    response_origin = _origin_tuple(canonical_url)
    if response_origin != exact_origin:
        raise ValueError("EMPLOYER_STATEMENT_ORIGIN_MISMATCH")
    try:
        document = response_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("EMPLOYER_STATEMENT_RESPONSE_ENCODING_INVALID") from error
    organizations = _jsonld_organizations(document)
    if not organizations:
        return None

    candidates = []
    for organization in organizations:
        # Validate every supplied identity URL, including those on non-matching
        # Organization nodes, so an off-origin identity cannot be overlooked.
        for key in ("url", "@id"):
            if key in organization:
                _same_origin_url(organization[key], canonical_url, exact_origin)
        name = organization.get("name")
        if not isinstance(name, str):
            continue
        if len(name) > _MAX_RAW_IDENTITY_CHARS or any(
            unicodedata.category(char) == "Cc" and char not in "\t\n\r" for char in name
        ):
            raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_NAME_INVALID")
        try:
            if len(name.encode("utf-8")) > _MAX_RAW_IDENTITY_BYTES:
                raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_NAME_INVALID")
        except UnicodeEncodeError as error:
            raise ValueError("EMPLOYER_STATEMENT_ORGANIZATION_NAME_INVALID") from error
        display_name = unicodedata.normalize("NFC", " ".join(name.split()))
        normalized_name = normalize_company_name(display_name)
        if not normalized_name or normalized_name not in accepted_names:
            continue
        if "description" not in organization:
            continue
        statement = _normalized_statement(organization["description"], max_statement_chars)
        candidates.append((statement, normalized_name, display_name))

    statements = {candidate[0] for candidate in candidates}
    if len(statements) != 1:
        return None
    statement, _, organization_name = min(
        candidates,
        key=lambda row: (
            row[1] != normalize_company_name(company_name), row[1],
            row[2].casefold(), row[2],
        ),
    )
    return {
        "statement_kind": "ORGANIZATION_DESCRIPTION",
        "statement": statement,
        "organization_name": organization_name,
        "attribution": "EMPLOYER_STRUCTURED_PAGE_STATEMENT",
        "canonical_url": canonical_url,
        "response_sha256": hashlib.sha256(response_bytes).hexdigest(),
        "statement_sha256": hashlib.sha256(statement.encode("utf-8")).hexdigest(),
    }


def _sha256_hex(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(char in "0123456789abcdef" for char in value))


def canonical_response_url(value: str) -> str:
    """Return the canonical HTTPS origin-and-path URL for a response."""
    return _canonical_response_url(value)


def response_origin(value: str) -> str:
    """Return the canonical HTTPS origin string for an approved response URL."""
    scheme, host, _ = _origin_tuple(value)
    return f"{scheme}://{host}"


def is_valid_employer_statement_provenance(
    record, *, response_url: str, response_sha256: str,
) -> bool:
    """Validate a persisted statement record against its exact response snapshot.

    This checks only self-consistency and binding to the supplied response URL
    and response-byte hash. It never grants identity or approval status.
    """
    if (not isinstance(record, dict) or set(record) != _STATEMENT_RECORD_KEYS
            or record.get("statement_kind") != "ORGANIZATION_DESCRIPTION"
            or record.get("attribution") != "EMPLOYER_STRUCTURED_PAGE_STATEMENT"):
        return False
    statement = record.get("statement")
    if (not isinstance(statement, str) or not statement
            or len(statement) > _MAX_STATEMENT_CHARS or "\r" in statement
            or any(unicodedata.category(char) == "Cc" and char != "\n"
                   for char in statement)):
        return False
    try:
        if len(statement.encode("utf-8")) > _MAX_RAW_STATEMENT_BYTES:
            return False
    except UnicodeEncodeError:
        return False
    if (not _sha256_hex(record.get("statement_sha256"))
            or record["statement_sha256"] != hashlib.sha256(
                statement.encode("utf-8")).hexdigest()
            or not _sha256_hex(response_sha256)
            or record.get("response_sha256") != response_sha256):
        return False
    try:
        _identity_name(record.get("organization_name"),
                       "EMPLOYER_STATEMENT_ORGANIZATION_NAME_INVALID")
        if record.get("canonical_url") != _canonical_response_url(response_url):
            return False
    except ValueError:
        return False
    return True
