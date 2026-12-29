"""Bounded discovery and validation for first-party machine-readable job feeds."""
from __future__ import annotations

import json
import math
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup


# Declared media type -> (strategy, preference rank, declaration basis, format).
# JSON Feed is explicit; generic JSON remains parseable as JSON Feed but ranks
# below RSS/Atom. A job-context title does not establish feed format.
_FEED_TYPES = {
    "application/feed+json": ("PUBLIC_JSON", 0, "EXPLICIT_JSON_FEED", "JSON_FEED"),
    "application/rss+xml": ("RSS", 2, "RSS_ATOM", "RSS"),
    "application/atom+xml": ("RSS", 2, "RSS_ATOM", "ATOM"),
    "application/json": ("PUBLIC_JSON", 3, "GENERIC_JSON", "JSON_FEED"),
}
_RESPONSE_MEDIA_TOKENS = {
    "application/feed+json": "JSON_FEED",
    "application/json": "JSON",
    "application/rss+xml": "RSS",
    "application/atom+xml": "ATOM",
    "application/xml": "XML",
    "text/xml": "XML",
}
# A bounded service can label JSON Feed as application/json or RSS/Atom as a
# generic XML type without changing the documented format. HTML and other
# representations never verify a machine-readable declaration.
_COMPATIBLE_RESPONSE_MEDIA = {
    "application/feed+json": frozenset({"JSON_FEED", "JSON"}),
    "application/json": frozenset({"JSON_FEED", "JSON"}),
    "application/rss+xml": frozenset({"RSS", "ATOM", "XML"}),
    "application/atom+xml": frozenset({"ATOM", "RSS", "XML"}),
}
_UNVERIFIED_PRECEDENCE = {
    "RSS": ("RSS_ATOM", 3),
    "PUBLIC_JSON": ("PUBLIC_STRUCTURED_JSON", 4),
}
_MAX_FEED_BYTES = 2_000_000
_MAX_JSON_DEPTH = 64
_MAX_JOBS = 1000
_MAX_STRUCTURED_HTML_JOBS = 100

_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def _has_invalid_percent_escape(value):
    """Return whether a URL component contains a malformed percent escape."""
    index = 0
    while index < len(value):
        if value[index] == "%":
            if _PERCENT_ESCAPE.match(value, index) is None:
                return True
            index += 3
            continue
        index += 1
    return False


def _feed_body_size_bytes(body):
    """Return bounded UTF-8 length; unencodable text fails closed as invalid."""
    if not isinstance(body, str):
        raise ValueError("COMPANY_JOB_FEED_SIZE_INVALID")
    try:
        return len(body.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("COMPANY_JOB_FEED_INVALID") from error


def _valid_json_feed_payload(payload):
    """Reject non-finite numbers, unpaired surrogates, and excessive nesting."""
    stack = [(payload, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            return False
        if isinstance(value, str):
            if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                return False
        elif isinstance(value, float):
            if not math.isfinite(value):
                return False
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)
        elif isinstance(value, dict):
            for key, child in value.items():
                stack.append((key, depth + 1))
                stack.append((child, depth + 1))
    return True


class _JobFeedTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        # Enforce the no-DTD contract after the parser detects its encoding.
        raise ET.ParseError("Document type declarations are not supported")


def _canonical_hostname(hostname, *, brackets=False):
    """Return one lowercase ASCII host identity, bracketing IPv6 literals."""
    if not isinstance(hostname, str) or not hostname:
        return None
    host = hostname.casefold().rstrip(".")
    if not host:
        return None
    if any(char in host for char in ("\u3002", "\uff0e", "\uff61")):
        return None
    if "%" in host and _has_invalid_percent_escape(host):
        return None
    if any(ord(char) > 127 for char in host):
        try:
            host = host.encode("idna").decode("ascii").casefold().rstrip(".")
        except UnicodeError:
            return None
        if not host:
            return None
    if brackets and ":" in host:
        host = f"[{host}]"
    return host


def _origin(url):
    try:
        parsed = urlsplit(str(url or ""))
        if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        host = _canonical_hostname(parsed.hostname)
        if host is None:
            return None
        port = parsed.port
        return parsed.scheme.casefold(), host, port
    except (TypeError, ValueError):
        return None


def _structured_https_origin(url):
    """Return one structured-discovery HTTPS origin with default port normalized."""
    origin = _origin(url)
    if origin is None or origin[0] != "https":
        return None
    return _canonical_origin(origin)


def _canonical_origin(origin):
    if origin is None:
        return None
    scheme, host, port = origin
    if port == (80 if scheme == "http" else 443):
        port = None
    return scheme, host, port


# Exact official documentation hosts only. Keep each entry's reason beside it;
# adding a host requires a reviewed PR with its own reason.
_EXTERNAL_FEED_DOCUMENTATION_HOSTS = {
    "developers.greenhouse.io": {
        "path_prefix": "/job-board.html",
        "reason": "Greenhouse Job Board API reference is published on this exact path.",
    },
    "docs.github.com": {
        "path_prefix": "/en/rest/",
        "reason": "GitHub REST API documentation; excludes repository and community content.",
    },
    "learn.microsoft.com": {
        "path_prefix": "/en-us/azure/",
        "reason": "Microsoft Azure documentation; excludes Answers and community routes.",
    },
}


def _external_documentation_url_reason(value):
    """Return why one URL is outside reviewed HTTPS documentation paths."""
    origin = _origin(value)
    if origin is None or origin[0] != "https":
        return "EXTERNAL_DOCUMENTATION_HTTPS_REQUIRED"
    if isinstance(value, str) and any(
            char.isspace() or ord(char) < 32 or ord(char) == 127
            for char in value):
        # urlsplit silently strips tabs/newlines, so classify whitespace
        # against the raw declaration instead of a normalized parse.
        scheme_part, _, remainder = value.partition("://")
        authority = remainder.split("/", 1)[0]
        if (any(char.isspace() or ord(char) < 32 or ord(char) == 127
                for char in scheme_part)
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127
                       for char in authority)):
            return "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"
        return "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    if origin[2] not in {None, 443}:
        return "EXTERNAL_DOCUMENTATION_PORT_INVALID"
    entry = _EXTERNAL_FEED_DOCUMENTATION_HOSTS.get(origin[1])
    if entry is None:
        return "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"
    try:
        parsed = urlsplit(value)
    except (TypeError, ValueError):
        return "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    path = parsed.path or "/"
    if (parsed.query or parsed.fragment or "%" in path or "\\" in path
            or path.startswith("//")
            or any(ord(char) <= 32 or ord(char) == 127 for char in path)):
        return "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    untrailed_path = path[:-1] if path.endswith("/") else path
    if posixpath.normpath(untrailed_path) != untrailed_path:
        return "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    prefix = entry["path_prefix"]
    if prefix.endswith("/"):
        path_matches = path == prefix[:-1] or path.startswith(prefix)
    else:
        path_matches = path == prefix
    if not path_matches:
        return "EXTERNAL_DOCUMENTATION_PATH_NOT_ALLOWLISTED"
    return None


def _canonical_documentation_url(value):
    """Return one bounded canonical HTTPS documentation URL, or None."""
    if not isinstance(value, str) or len(value) > 2000:
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "https" or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if "\\" in parsed.netloc:
            return None
        port = parsed.port
    except (TypeError, ValueError):
        return None
    host = _canonical_hostname(parsed.hostname, brackets=True)
    if host is None:
        return None
    netloc = host if port in (None, 443) else f"{host}:{port}"
    # Query and fragment components never establish reviewed documentation.
    path = parsed.path or "/"
    if _has_invalid_percent_escape(path):
        return None
    return urlunsplit(("https", netloc, path, "", ""))


def _canonical_url_component(value):
    """Return one URI path/query/fragment with a stable Unicode identity.

    Literal non-ASCII IRI text and its UTF-8 percent-encoded spelling name the
    same endpoint. Percent escapes keep their reserved meaning (for example
    ``%2F`` is never decoded into a path separator) while hex digits use one
    uppercase spelling.
    """
    if not value:
        return value
    pieces = []
    index = 0
    while index < len(value):
        if value[index] == "%":
            if _PERCENT_ESCAPE.match(value, index) is None:
                return None
            pieces.append(value[index:index + 3].upper())
            index += 3
            continue
        char = value[index]
        if ord(char) > 127:
            try:
                encoded = char.encode("utf-8")
            except UnicodeEncodeError:
                return None
            pieces.extend(f"%{byte:02X}" for byte in encoded)
        else:
            pieces.append(char)
        index += 1
    return "".join(pieces)


def _canonical_http_url(value):
    """Return one canonical HTTP(S) URL, preserving path, query and fragment."""
    if not isinstance(value, str) or not value:
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.casefold()
        if scheme not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if "\\" in parsed.netloc:
            return None
        port = parsed.port
    except (TypeError, ValueError):
        return None
    host = _canonical_hostname(parsed.hostname, brackets=True)
    if host is None:
        return None
    default_port = 443 if scheme == "https" else 80
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    path = _canonical_url_component(parsed.path or "/")
    query = _canonical_url_component(parsed.query)
    fragment = _canonical_url_component(parsed.fragment)
    if path is None or query is None or fragment is None:
        return None
    return urlunsplit((
        scheme,
        netloc,
        path,
        query,
        fragment,
    ))


def machine_readable_job_endpoints(page_url, html, *, include_provenance=False):
    """Return supported alternate feeds, same-origin only and best format first."""
    page_url = _canonical_http_url(page_url)
    origin = _origin(page_url)
    if page_url is None or origin is None:
        return []
    found = {}
    soup = BeautifulSoup(str(html or "")[:2_000_000], "html.parser")
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or ()
        if isinstance(rel, str):
            rel = rel.split()
        if "alternate" not in {str(item).casefold() for item in rel}:
            continue
        media_type = str(link.get("type") or "").split(";")[0].strip().casefold()
        candidate = _FEED_TYPES.get(media_type)
        if candidate is None:
            continue
        try:
            target = _canonical_http_url(
                urljoin(page_url, str(link["href"]).strip()))
        except ValueError:
            continue
        if target is None:
            continue
        target_origin = _origin(target)
        if target_origin is None:
            continue
        if _canonical_origin(target_origin) != _canonical_origin(origin):
            continue
        existing = found.get(target)
        if existing is None or (candidate[1], media_type) < (existing[0][1], existing[1]):
            found[target] = (candidate, media_type)
    documentation_urls = []
    for link in soup.find_all("link", href=True):
        rel = link.get("rel") or ()
        if isinstance(rel, str):
            rel = rel.split()
        if "documentation" not in {str(item).casefold() for item in rel}:
            continue
        try:
            documentation_url = urljoin(page_url, str(link["href"]).strip())
        except ValueError:
            continue
        documentation_origin = _canonical_origin(_origin(documentation_url))
        if (documentation_origin is not None
                and documentation_origin != _canonical_origin(origin)):
            documentation_urls.append(documentation_url)
    documentation_urls = sorted(set(documentation_urls))
    # An explicit JSON Feed declaration is only a documented-public-feed
    # candidate when every external documentation link is reviewed and they
    # canonicalize to exactly one HTTPS documentation URL that can establish
    # that tier. Canonical-equivalent duplicate declarations are not ambiguous.
    # Without that reviewed declaration it is admitted as
    # PUBLIC_STRUCTURED_JSON (order 4), below RSS/Atom (order 3); do not let
    # the media type alone outrank them.
    reviewed_documentation_urls = [
        url for url in documentation_urls
        if _external_documentation_url_reason(url) is None
    ]
    canonical_reviewed_documentation_urls = sorted({
        canonical
        for url in reviewed_documentation_urls
        if (canonical := _canonical_documentation_url(url)) is not None
    })
    documented_json_feed_declaration = (
        bool(documentation_urls)
        and len(reviewed_documentation_urls) == len(documentation_urls)
        and len(canonical_reviewed_documentation_urls) == 1
    )
    declaration_documentation_url = (
        canonical_reviewed_documentation_urls[0]
        if documented_json_feed_declaration
        else documentation_urls[0] if len(documentation_urls) == 1 else None
    )

    def _ordering_rank(target, candidate, media_type):
        if media_type == "application/feed+json":
            # An unverified explicit JSON Feed is still a stronger structured
            # JSON declaration than generic application/json, but both stay
            # below RSS/Atom while the documented-feed proof is absent.
            return (0, 0) if documented_json_feed_declaration else (3, 0)
        if media_type == "application/json":
            return (3, 1)
        return (candidate[1], 0)

    return [
        {"url": target, "strategy": candidate[0], **({"declaration": {
            "page_url": page_url, "media_type": media_type,
            "basis": candidate[2],
            "external_documentation_url": declaration_documentation_url,
            # A format declaration is evidence of the advertised format, not
            # proof that the served representation agrees. Verification is
            # performed against the bounded fetch response and, when linked,
            # an independent documentation page.
            "endpoint_documentation_verified": False,
        }} if include_provenance else {})}
        for target, (candidate, media_type) in sorted(
            found.items(),
            key=lambda item: (
                _ordering_rank(item[0], item[1][0], item[1][1]), item[0],
            ),
        )
    ]


def _feed_xml_root(body):
    """Parse a bounded feed XML document while rejecting DTDs and entities."""
    if _feed_body_size_bytes(body) > _MAX_FEED_BYTES:
        raise ValueError("COMPANY_JOB_FEED_SIZE_INVALID")
    # DTDs and entities are unnecessary for public job feeds and can expand a
    # small response into a large document before the item limit is checked.
    if "<!doctype" in body.casefold() or "<!entity" in body.casefold():
        raise ValueError("COMPANY_JOB_FEED_INVALID")
    try:
        parser = ET.XMLParser(target=_JobFeedTreeBuilder())
        return ET.fromstring(body, parser=parser)
    except (ET.ParseError, ValueError, RecursionError, UnicodeError) as error:
        raise ValueError("COMPANY_JOB_FEED_INVALID") from error


def parse_public_job_feed(body, strategy):
    """Validate RSS/Atom or JSON Feed and return bounded, untrusted raw items."""
    if _feed_body_size_bytes(body) > _MAX_FEED_BYTES:
        raise ValueError("COMPANY_JOB_FEED_SIZE_INVALID")
    if strategy == "PUBLIC_JSON":
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate JSON object key")
                result[key] = value
            return result

        def reject_constant(token):
            raise ValueError("Non-finite JSON constant")

        def finite_float(token):
            value = float(token)
            if not math.isfinite(value):
                raise ValueError("Non-finite JSON number")
            return value

        try:
            payload = json.loads(
                body,
                object_pairs_hook=unique_object,
                parse_constant=reject_constant,
                parse_float=finite_float,
            )
            if not _valid_json_feed_payload(payload):
                raise ValueError("Invalid JSON Feed payload")
        except (TypeError, ValueError, RecursionError, OverflowError, UnicodeError) as error:
            raise ValueError("COMPANY_JOB_FEED_INVALID") from error
        version = payload.get("version") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict)
                or not isinstance(version, str)
                or not version.startswith("https://jsonfeed.org/version/")
                or not isinstance(payload.get("items"), list)):
            raise ValueError("COMPANY_JOB_FEED_INVALID")
        items = payload["items"]
        if len(items) > _MAX_JOBS:
            raise ValueError("COMPANY_JOB_FEED_JOB_LIMIT")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("COMPANY_JOB_FEED_INVALID")
            title = item.get("title")
            destinations = (item.get("url"), item.get("external_url"))
            if (not isinstance(title, str) or not title.strip()
                    or any(value is not None and not isinstance(value, str)
                           for value in destinations)
                    or not any(isinstance(value, str) and value.strip()
                               for value in destinations)):
                raise ValueError("COMPANY_JOB_FEED_INVALID")
        return items
    if strategy != "RSS":
        raise ValueError("COMPANY_JOB_FEED_STRATEGY_INVALID")
    root = _feed_xml_root(body)
    root_name = root.tag.rsplit("}", 1)[-1].casefold()
    if root_name == "rss":
        items = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].casefold() == "item"]
    elif root_name == "feed":
        items = [node for node in root if node.tag.rsplit("}", 1)[-1].casefold() == "entry"]
    else:
        raise ValueError("COMPANY_JOB_FEED_INVALID")
    if len(items) > _MAX_JOBS:
        raise ValueError("COMPANY_JOB_FEED_JOB_LIMIT")
    normalized = []
    atom_namespace = "{http://www.w3.org/2005/Atom}"
    core_fields = {"link", "title", "guid", "id"}
    for item in items:
        row = {}
        atom_alternates = set()
        seen_unique_fields = set()
        for child in item:
            raw_tag = child.tag
            key = raw_tag.rsplit("}", 1)[-1].casefold()
            if (key in core_fields and raw_tag.startswith("{")
                    and (root_name == "rss"
                         or not raw_tag.startswith(atom_namespace))):
                # Foreign namespace extension elements (including Atom links
                # nested under RSS items) are not the RSS/Atom core job fields.
                continue
            if key == "link" and root_name == "feed":
                # Atom entries can also advertise self/enclosure links. Their
                # order must never decide the job destination.
                if child.attrib.get("rel", "alternate").strip().casefold() == "alternate":
                    # A declared PDF/feed/image alternate is not a job page.
                    # Omitted media types remain supported; declarations are
                    # advisory, so this does not verify the destination itself.
                    media_type = child.attrib.get("type", "").split(";", 1)[0].strip().casefold()
                    if media_type not in {"", "text/html", "application/xhtml+xml"}:
                        continue
                    target = (child.attrib.get("href") or child.text or "").strip()
                    if target:
                        atom_alternates.add(target)
            elif key == "link":
                if key in seen_unique_fields:
                    raise ValueError("COMPANY_JOB_FEED_INVALID")
                seen_unique_fields.add(key)
                row[key] = child.attrib.get("href") or child.text or ""
            else:
                if key in {"title", "guid", "id"}:
                    if key in seen_unique_fields:
                        raise ValueError("COMPANY_JOB_FEED_INVALID")
                    seen_unique_fields.add(key)
                row[key] = child.text or ""
        if root_name == "feed":
            # Distinct alternate destinations are ambiguous; do not invent a
            # winner or publish a self/enclosure URL as an application route.
            if len(atom_alternates) != 1:
                raise ValueError("COMPANY_JOB_FEED_INVALID")
            row["link"] = next(iter(atom_alternates))
        if not str(row.get("title") or "").strip() or not str(row.get("link") or "").strip():
            raise ValueError("COMPANY_JOB_FEED_INVALID")
        normalized.append(row)
    return normalized


def _feed_format_for_strategy(body, strategy):
    """Return the observed feed format and reject malformed bounded payloads."""
    if strategy == "PUBLIC_JSON":
        parse_public_job_feed(body, strategy)
        return "JSON_FEED"
    if strategy == "RSS":
        parse_public_job_feed(body, strategy)
        root = _feed_xml_root(body)
        root_name = root.tag.rsplit("}", 1)[-1].casefold()
        if root_name == "rss":
            return "RSS"
        if root_name == "feed":
            return "ATOM"
        raise ValueError("COMPANY_JOB_FEED_INVALID")
    raise ValueError("COMPANY_JOB_FEED_STRATEGY_INVALID")


def _response_media_type_token(value):
    """Map an untrusted Content-Type header into a fixed bounded token."""
    if value is None:
        return "MISSING"
    if not isinstance(value, str):
        return "OTHER"
    media_type = value.split(";", 1)[0].strip().casefold()
    if not media_type:
        return "MISSING"
    return _RESPONSE_MEDIA_TOKENS.get(media_type, "OTHER")


def verify_documented_feed(feed, *, body, response_media_type=None, final_url=None,
                           external_documentation_body=None,
                           external_documentation_url=None,
                           external_documentation_redirect_chain=None):
    """Verify one declared employer feed against its observed response.

    External proof requires an exact reviewed HTTPS documentation hostname at
    the declaration, every redirect hop, and the final address, plus a page
    that names this exact feed endpoint. Company-declared feeds remain
    admissible at the lower ``RSS_ATOM`` or ``PUBLIC_STRUCTURED_JSON`` tier,
    never as ``DOCUMENTED_PUBLIC_FEED``.
    """
    if not isinstance(feed, Mapping):
        raise ValueError("COMPANY_JOB_FEED_DECLARATION_INVALID")
    strategy = feed.get("strategy")
    if strategy not in _UNVERIFIED_PRECEDENCE:
        raise ValueError("COMPANY_JOB_FEED_STRATEGY_INVALID")
    declaration = feed.get("declaration")
    reasons = []
    page_url = declaration.get("page_url") if isinstance(declaration, Mapping) else None
    canonical_page_url = (
        _canonical_http_url(page_url) if isinstance(page_url, str) else None
    )
    media_type = declaration.get("media_type") if isinstance(declaration, Mapping) else None
    basis = declaration.get("basis") if isinstance(declaration, Mapping) else None
    page_origin = _canonical_origin(_origin(page_url))
    endpoint_origin = _canonical_origin(_origin(feed.get("url")))
    if not isinstance(declaration, Mapping):
        reasons.append("DECLARATION_MISSING")
    else:
        if page_origin is None or (
                isinstance(page_url, str) and canonical_page_url is None):
            reasons.append("DECLARATION_PAGE_INVALID")
        info = _FEED_TYPES.get(media_type) if isinstance(media_type, str) else None
        if info is None:
            reasons.append("DECLARATION_MEDIA_TYPE_INVALID")
        else:
            if info[0] != strategy:
                reasons.append("DECLARATION_STRATEGY_MISMATCH")
            if basis != info[2]:
                reasons.append("DECLARATION_BASIS_MISMATCH")
        if endpoint_origin is None or (page_origin is not None and page_origin != endpoint_origin):
            reasons.append("DECLARATION_ORIGIN_MISMATCH")
        if not isinstance(declaration.get("endpoint_documentation_verified"), bool):
            reasons.append("DECLARATION_INVALID")
    observed_media_type = _response_media_type_token(response_media_type)
    if observed_media_type == "MISSING":
        reasons.append("RESPONSE_MEDIA_TYPE_MISSING")
    elif (isinstance(media_type, str)
            and media_type in _COMPATIBLE_RESPONSE_MEDIA
            and (page_origin is None or observed_media_type
                 not in _COMPATIBLE_RESPONSE_MEDIA[media_type])):
        reasons.append("RESPONSE_MEDIA_TYPE_MISMATCH")
    if final_url is not None:
        final_origin = _canonical_origin(_origin(final_url))
        canonical_final_url = (
            _canonical_http_url(final_url) if isinstance(final_url, str) else None
        )
        if (final_origin is None or canonical_final_url is None
                or (page_origin is not None and final_origin != page_origin)):
            reasons.append("RESPONSE_FINAL_URL_MISMATCH")
    observed_format = None
    try:
        observed_format = _feed_format_for_strategy(body, strategy)
    except (TypeError, ValueError):
        reasons.append("FEED_FORMAT_MISMATCH")
    else:
        declared_info = _FEED_TYPES.get(media_type) if isinstance(media_type, str) else None
        if declared_info is not None and declared_info[3] != observed_format:
            reasons.append("FEED_FORMAT_MISMATCH")
    verified = not reasons
    declared_documentation_url = (
        declaration.get("external_documentation_url")
        if isinstance(declaration, Mapping) else None)
    documentation_urls = [declared_documentation_url]
    if isinstance(external_documentation_redirect_chain, (list, tuple)):
        documentation_urls.extend(external_documentation_redirect_chain)
    documentation_urls.append(external_documentation_url)
    documentation_urls = [value for value in documentation_urls if value is not None]
    external_reason = None
    if not documentation_urls:
        external_reason = "EXTERNAL_DOCUMENTATION_UNVERIFIED"
    elif any(not isinstance(value, str) for value in documentation_urls):
        external_reason = "EXTERNAL_DOCUMENTATION_NOT_ALLOWLISTED"
    elif any(_origin(value) is None or _origin(value)[0] != "https"
             for value in documentation_urls):
        external_reason = "EXTERNAL_DOCUMENTATION_HTTPS_REQUIRED"
    else:
        external_reason = next((reason for value in documentation_urls
                                if (reason := _external_documentation_url_reason(value)) is not None),
                               None)
    external_verified = _external_feed_documentation_matches(
        feed,
        body=external_documentation_body,
        documentation_url=external_documentation_url,
        redirect_chain=external_documentation_redirect_chain,
    )
    canonical_documentation_url = _canonical_documentation_url(
        declared_documentation_url)
    canonical_final_documentation_url = _canonical_documentation_url(
        external_documentation_url)
    redirect_chain_values = (
        list(external_documentation_redirect_chain)
        if isinstance(external_documentation_redirect_chain, (list, tuple))
        else []
    )
    canonical_redirect_chain = [
        _canonical_documentation_url(value) for value in redirect_chain_values
    ]
    if external_verified and (
            canonical_documentation_url is None
            or canonical_final_documentation_url is None
            or any(value is None for value in canonical_redirect_chain)):
        external_verified = False
    if isinstance(declaration, Mapping):
        if external_reason is not None:
            reasons.append(external_reason)
        elif not external_verified:
            reasons.append("EXTERNAL_DOCUMENTATION_UNVERIFIED")
    fully_verified = verified and external_verified
    if fully_verified:
        tier, order = "DOCUMENTED_PUBLIC_FEED", 2
    else:
        tier, order = _UNVERIFIED_PRECEDENCE[strategy]
    normalized = {
        "page_url": (
            canonical_page_url
            if canonical_page_url is not None
            else page_url if isinstance(page_url, str) and len(page_url) <= 2000
            else None
        ),
        "media_type": media_type if isinstance(media_type, str) and media_type in _FEED_TYPES else None,
        "basis": basis if isinstance(basis, str) and len(basis) <= 64 else None,
        "endpoint_documentation_verified": fully_verified,
        "same_origin_declaration_verified": verified,
        "verification": {
            "status": ("VERIFIED" if fully_verified else
                       "COMPANY_DECLARED" if verified else "UNVERIFIED"),
            "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
            "precedence_tier": tier,
            "precedence_order": order,
            "observed_media_type": observed_media_type,
            "reasons": reasons,
        },
    }
    if observed_format is not None:
        normalized["verification"]["observed_format"] = observed_format
    normalized["external_documentation_url"] = canonical_documentation_url
    normalized["external_documentation_verified"] = external_verified
    if external_verified:
        documentation_chain = [canonical_documentation_url]
        documentation_chain.extend(canonical_redirect_chain)
        documentation_chain.append(canonical_final_documentation_url)
        normalized["verification"].update({
            "external_documentation_url": canonical_final_documentation_url,
            "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
            "external_documentation_redirect_chain": documentation_chain,
        })
    return {
        "verified": fully_verified,
        "reasons": list(reasons),
        "observed_media_type": observed_media_type,
        "observed_format": observed_format,
        "precedence_tier": tier,
        "precedence_order": order,
        "declaration": normalized,
    }


_URL_TOKEN_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    "-._~:/?#[]@!$&*+,;=%"
)
_TRAILING_SENTENCE_PUNCTUATION = frozenset(".,;:!?)]}")


def _is_url_token_character(char):
    """Include non-ASCII letters/marks/digits in IDN and Unicode URL tokens."""
    if char in _URL_TOKEN_CHARACTERS:
        return True
    if ord(char) <= 127 or char.isspace():
        return False
    return unicodedata.category(char)[0] not in {"C", "P", "Z"}


def _exact_endpoint_reference(endpoint, value, *, prose_punctuation=False):
    """Return whether value names endpoint as a complete URL token.

    Documentation that mentions a longer URL beginning with the feed endpoint
    is not proof of that exact endpoint. Trailing sentence punctuation is
    ignored only for prose text, never for a link attribute identity.
    """
    if (not isinstance(endpoint, str) or not endpoint
            or not isinstance(value, str)):
        return False
    start = 0
    while True:
        index = value.find(endpoint, start)
        if index < 0:
            return False
        before = value[index - 1] if index else ""
        after = value[index + len(endpoint):]
        if not before or not _is_url_token_character(before):
            if not after or not _is_url_token_character(after[0]):
                return True
            if prose_punctuation:
                trimmed = after.lstrip("".join(_TRAILING_SENTENCE_PUNCTUATION))
                if (trimmed != after
                        and (not trimmed
                             or not _is_url_token_character(trimmed[0]))):
                    return True
        start = index + 1


def _external_feed_documentation_matches(feed, *, body, documentation_url,
                                         redirect_chain=None):
    """Require an exact allowlisted HTTPS host to name the exact feed URL."""
    if (not isinstance(feed, Mapping) or not isinstance(body, str)
            or not isinstance(documentation_url, str)):
        return False
    try:
        if _feed_body_size_bytes(body) > _MAX_FEED_BYTES:
            return False
    except ValueError:
        return False
    declaration = feed.get("declaration")
    page_url = declaration.get("page_url") if isinstance(declaration, Mapping) else None
    page_origin = _canonical_origin(_origin(page_url))
    docs_origin = _canonical_origin(_origin(documentation_url))
    endpoint = _canonical_http_url(feed.get("url"))
    declared_docs_url = (declaration.get("external_documentation_url")
                         if isinstance(declaration, Mapping) else None)
    urls = [declared_docs_url]
    if isinstance(redirect_chain, (list, tuple)):
        urls.extend(redirect_chain)
    urls.append(documentation_url)
    if (page_origin is None or docs_origin is None or docs_origin == page_origin
            or endpoint is None):
        return False
    if any(_external_documentation_url_reason(value) is not None for value in urls):
        return False
    soup = BeautifulSoup(body, "html.parser")
    endpoint_values = [node.get_text(" ", strip=True) for node in soup.find_all(True)]
    endpoint_values.extend(str(value) for value in soup.stripped_strings)
    links = [node.get("href") for node in soup.find_all("a", href=True)]
    links.extend(node.get("href") for node in soup.find_all("link", href=True))
    text_candidates = [value for value in endpoint_values
                      if isinstance(value, str)]
    link_candidates = [value for value in links if isinstance(value, str)]

    def matches_endpoint_link(value):
        if value == endpoint:
            return True
        candidate = _canonical_http_url(value)
        return candidate is not None and candidate == endpoint

    def matches_endpoint_text(value):
        if _exact_endpoint_reference(endpoint, value, prose_punctuation=True):
            return True
        token = []
        tokens = []
        for char in value + " ":
            if _is_url_token_character(char):
                token.append(char)
            elif token:
                tokens.append("".join(token))
                token = []
        for candidate in tokens:
            if candidate == endpoint:
                return True
            trimmed = candidate.rstrip("".join(_TRAILING_SENTENCE_PUNCTUATION))
            if ("://" in trimmed
                    and _canonical_http_url(trimmed) == endpoint):
                return True
        return False

    return (
        any(matches_endpoint_text(value) for value in text_candidates)
        or any(matches_endpoint_link(value) for value in link_candidates)
    )


def documented_feed_admission(feed, *, body, response_media_type=None, final_url=None,
                              external_documentation_body=None,
                              external_documentation_url=None,
                              external_documentation_redirect_chain=None):
    """Return one feed with its verified declaration and admission tier."""
    verification = verify_documented_feed(
        feed, body=body, response_media_type=response_media_type, final_url=final_url,
        external_documentation_body=external_documentation_body,
        external_documentation_url=external_documentation_url,
        external_documentation_redirect_chain=external_documentation_redirect_chain)
    admitted = dict(feed)
    canonical_endpoint = _canonical_http_url(feed.get("url"))
    if canonical_endpoint is not None:
        admitted["url"] = canonical_endpoint
    if isinstance(feed.get("declaration"), Mapping):
        admitted["declaration"] = verification["declaration"]
    return {
        "feed": admitted,
        "documented": verification["verified"],
        "precedence_tier": verification["precedence_tier"],
        "precedence_order": verification["precedence_order"],
        "verification": {
            "status": verification["declaration"]["verification"]["status"],
            "observed_media_type": verification["observed_media_type"],
            "observed_format": verification["observed_format"],
            "reasons": verification["reasons"],
        },
    }


def parse_structured_html_jobs(html, page_url, company_name):
    """Parse only bounded, same-origin JobPosting JSON-LD from a verified career page."""
    if not isinstance(html, str) or len(html.encode("utf-8")) > _MAX_FEED_BYTES:
        raise ValueError("COMPANY_STRUCTURED_HTML_SIZE_INVALID")
    page_origin = _structured_https_origin(page_url)
    if page_origin is None:
        raise ValueError("COMPANY_STRUCTURED_HTML_ORIGIN_INVALID")
    from services.company_discovery.application_links import _jsonld_postings
    from services.company_discovery.resolution import normalize_company_name
    from services.company_discovery.sources import _url

    postings = _jsonld_postings(html)
    if not postings:
        raise ValueError("COMPANY_STRUCTURED_HTML_INVALID")

    expected_name = normalize_company_name(company_name)
    if not expected_name or len(postings) > _MAX_STRUCTURED_HTML_JOBS:
        raise ValueError("COMPANY_STRUCTURED_HTML_JOB_LIMIT")

    def finite(value):
        if isinstance(value, float):
            return math.isfinite(value)
        if isinstance(value, dict):
            return all(finite(child) for child in value.values())
        if isinstance(value, list):
            return all(finite(child) for child in value)
        return True

    def one_text(value, code, maximum):
        if not isinstance(value, str):
            raise ValueError(code)
        result = " ".join(value.split())
        if not result or len(result) > maximum:
            raise ValueError(code)
        return result

    def location_text(value):
        if isinstance(value, list):
            parts = [location_text(item) for item in value]
            return ", ".join(item for item in parts if item)
        if not isinstance(value, dict):
            return ""
        address = value.get("address")
        if isinstance(address, dict):
            parts = [address.get(key) for key in (
                "addressLocality", "addressRegion", "postalCode", "addressCountry")]
            return ", ".join(" ".join(part.split()) for part in parts
                              if isinstance(part, str) and part.strip())[:1000]
        return ""

    items = []
    by_identity = {}
    by_detail_url = {}
    for posting in postings:
        if not isinstance(posting, dict) or not finite(posting):
            raise ValueError("COMPANY_STRUCTURED_HTML_INVALID")
        title = one_text(posting.get("title"), "COMPANY_STRUCTURED_HTML_INVALID", 500)
        raw_url = one_text(posting.get("url"), "COMPANY_STRUCTURED_HTML_INVALID", 2000)
        detail_url = _url(urljoin(page_url, raw_url), "JOB_URL", required=True)
        if _structured_https_origin(detail_url) != page_origin:
            raise ValueError("COMPANY_STRUCTURED_HTML_CROSS_ORIGIN")

        organization = posting.get("hiringOrganization")
        if not isinstance(organization, dict):
            raise ValueError("COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID")
        organization_name = normalize_company_name(organization.get("name"))
        if not organization_name or organization_name != expected_name:
            raise ValueError("COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID")
        organization_url = organization.get("url")
        if organization_url is not None:
            if not isinstance(organization_url, str):
                raise ValueError("COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID")
            canonical_organization_url = _url(
                urljoin(page_url, organization_url), "EMPLOYER_URL", required=True)
            if _structured_https_origin(canonical_organization_url) != page_origin:
                raise ValueError("COMPANY_STRUCTURED_HTML_EMPLOYER_INVALID")

        # JobPosting.url identifies the detail page, not an application route.
        # Only an explicit ApplyAction target may become application_url in the
        # existing canonical importer; routeless detail-only rows are excluded.
        actions = posting.get("potentialAction")
        if isinstance(actions, dict):
            actions = [actions]
        if not isinstance(actions, list):
            raise ValueError("COMPANY_STRUCTURED_HTML_APPLY_ROUTE_REQUIRED")
        targets = []
        for action in actions:
            if not isinstance(action, dict):
                continue
            action_type = action.get("@type")
            if not isinstance(action_type, str) or action_type not in {
                    "ApplyAction", "https://schema.org/ApplyAction", "http://schema.org/ApplyAction"}:
                continue
            target_value = action.get("target")
            if isinstance(target_value, str) and target_value.strip():
                targets.append(target_value.strip())
        if len(targets) != 1:
            raise ValueError("COMPANY_STRUCTURED_HTML_APPLY_ROUTE_REQUIRED")
        application_url = _url(urljoin(detail_url, targets[0]), "APPLICATION_URL", required=True)
        if _structured_https_origin(application_url) != page_origin:
            raise ValueError("COMPANY_STRUCTURED_HTML_APPLY_ROUTE_INVALID")

        identifier = posting.get("identifier")
        if isinstance(identifier, dict):
            identifier = identifier.get("value")
        if identifier is None:
            identifier = detail_url
        elif isinstance(identifier, bool) or not isinstance(identifier, (str, int)):
            raise ValueError("COMPANY_STRUCTURED_HTML_ID_INVALID")
        external_id = str(identifier).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", external_id):
            raise ValueError("COMPANY_STRUCTURED_HTML_ID_INVALID")

        description = posting.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("COMPANY_STRUCTURED_HTML_INVALID")
        published = posting.get("datePosted")
        if published is not None and (not isinstance(published, str) or len(published) > 100):
            raise ValueError("COMPANY_STRUCTURED_HTML_INVALID")
        item = {
            "id": external_id,
            "link": application_url,
            "detail_url": detail_url,
            "title": title,
            "content_text": description or "",
            "location": location_text(posting.get("jobLocation")) or "Unknown",
            # Keep the complete untrusted source assertion alongside the
            # narrow compatibility fields consumed by canonical ingestion.
            "raw_structured_html": posting,
        }
        if published:
            item["date_published"] = published
        encoded = json.dumps(item, sort_keys=True, ensure_ascii=False, allow_nan=False)
        prior = by_identity.get(external_id)
        prior_url = by_detail_url.get(detail_url)
        if (prior is not None and prior != encoded) or (prior_url is not None and prior_url != encoded):
            raise ValueError("COMPANY_STRUCTURED_HTML_IDENTITY_CONFLICT")
        if prior is None and prior_url is None:
            by_identity[external_id] = encoded
            by_detail_url[detail_url] = encoded
            items.append(item)
    return items


def structured_employer_observations(postings, page_url, company_name):
    """Project validated JobPosting employer assertions without source payloads."""
    page_origin = _structured_https_origin(page_url)
    if page_origin is None:
        return []
    from services.company_discovery.resolution import normalize_company_name
    from services.company_discovery.sources import _url

    expected_name = normalize_company_name(company_name)
    if not expected_name:
        return []
    observations = []
    for item in postings:
        raw = item.get("raw_structured_html") if isinstance(item, dict) else None
        organization = raw.get("hiringOrganization") if isinstance(raw, dict) else None
        if not isinstance(organization, dict):
            continue
        name = organization.get("name")
        if (not isinstance(name, str) or len(name) > 500
                or normalize_company_name(name) != expected_name):
            continue
        observation = {
            "posting_id": item.get("id"),
            "hiring_organization_name": " ".join(name.split()),
        }
        organization_url = organization.get("url")
        if organization_url is not None:
            if not isinstance(organization_url, str):
                continue
            try:
                canonical_url = _url(urljoin(page_url, organization_url), "EMPLOYER_URL", required=True)
            except ValueError:
                continue
            if _structured_https_origin(canonical_url) != page_origin:
                continue
            observation["hiring_organization_url"] = canonical_url
        posted = raw.get("datePosted")
        if isinstance(posted, str) and len(posted) <= 100:
            # Preserve the publisher's literal; no timestamp or version is inferred.
            observation["date_posted"] = posted
        observations.append(observation)
    return observations
