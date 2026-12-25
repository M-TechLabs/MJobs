"""Typed verified-fetch observations for dynamic public ATS page endpoints.

Evidence is accepted only from an already-completed response of an authorized
bounded public fetch. Observations stay minimal and advisory: they never store
response bodies, URLs, query strings, headers or credentials and never grant
enrollment, fetch or application authority.
"""
from __future__ import annotations

from collections.abc import Mapping
import re
from urllib.parse import urlsplit

from services.ats_detection.detector import (
    ATSDetectionAdvisory,
    ATSDetectionResult,
    KNOWN_ATS_PROVIDERS,
    detect_ats,
    fetched_url_advisory,
    project_verified_fetch_advisory,
)


OBSERVATION_KEYS = frozenset({
    "version", "role", "company_source_id", "company_id", "profile_id",
    "operation_id", "source_version", "monitoring_revision", "provider",
    "signal", "advisory",
})
ROLE_CAREER_PAGE = "VERIFY_CAREER_PAGE"
ROLE_JOB_FEED_ENDPOINT = "VERIFY_JOB_FEED"
ROLE_REFRESH_JOB_FEED = "REFRESH_JOB_FEED"
ROLE_DISCOVERY_JOB_FEED = "DISCOVERY_JOB_FEED"
VERIFY_OBSERVATION_ROLES = frozenset({ROLE_CAREER_PAGE, ROLE_JOB_FEED_ENDPOINT})
OBSERVATION_ROLES = frozenset({
    ROLE_CAREER_PAGE, ROLE_JOB_FEED_ENDPOINT,
    ROLE_REFRESH_JOB_FEED, ROLE_DISCOVERY_JOB_FEED,
})
OBSERVED_ENDPOINT_SIGNAL = "FETCHED_URL"
MAX_OBSERVED_REDIRECTS = 3
_MAX_URL_LENGTH = 4096
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_BINDING_FIELDS = frozenset({
    "company_source_id", "company_id", "profile_id", "operation_id",
    "source_version", "monitoring_revision",
})


def _identifier(value, limit=512):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value == value.strip()
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _valid_monitoring_revision(role, value):
    if role == ROLE_DISCOVERY_JOB_FEED:
        return value is None or (type(value) is int and value >= 1)
    return type(value) is int and value >= 1


def endpoint_url_provider(url):
    """Return the URL-only detector provider for an authorized endpoint, or None."""
    try:
        advisory = fetched_url_advisory(detect_ats(str(url or "")))
    except (TypeError, ValueError, RecursionError):
        return None
    return advisory.provider if advisory is not None else None


def _origin(url):
    """Return a canonical public HTTPS origin, or None for an unsafe URL."""
    if (not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH
            or url != url.strip() or any(char.isspace() for char in url)
            or any(ord(char) < 32 or ord(char) == 127 for char in url)):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme.casefold() != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or "\\" in parsed.netloc):
            return None
        port = parsed.port
        if port is not None and port != 443:
            # Bounded public transports use only the scheme's default port.
            return None
        host = parsed.hostname.casefold().rstrip(".")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None
        if (not host or host in {"localhost", "localhost.localdomain"}
                or host.endswith((".local", ".localhost", ".internal"))):
            return None
        return "https", host, port or 443
    except (TypeError, ValueError):
        return None


def _redirect_history(response):
    history = getattr(response, "history", ()) or ()
    if not isinstance(history, (list, tuple)) or len(history) > MAX_OBSERVED_REDIRECTS:
        return None
    urls = []
    for item in history:
        status = getattr(item, "status_code", None)
        if type(status) is not int or not 300 <= status < 400:
            return None
        urls.append(str(getattr(item, "url", "") or ""))
    return urls


def produce_endpoint_observation(*, role, page_detection, response, authorized_url,
                                 source_id, company_id, profile_id, operation_id,
                                 source_version, monitoring_revision):
    """Project one minimal observation from an actual completed fetch response.

    Returns None unless every binding value is valid, the response is a
    successful same-origin completion of the authorized URL with a bounded
    same-origin redirect history, and exact URL-only detector evidence agrees
    with the independent career-page classification. Static markup declarations
    never enter this function.
    """
    if role not in OBSERVATION_ROLES:
        return None
    if (not isinstance(page_detection, ATSDetectionResult)
            or page_detection.status != "MATCH"
            or page_detection.provider not in KNOWN_ATS_PROVIDERS
            or not page_detection.evidence):
        return None
    if (not _identifier(source_id) or not _identifier(company_id)
            or not _identifier(profile_id, 128) or not _identifier(operation_id)
            or not isinstance(source_version, str) or not _SHA256_RE.fullmatch(source_version)
            or not _valid_monitoring_revision(role, monitoring_revision)):
        return None
    authorized_origin = _origin(authorized_url)
    if authorized_origin is None:
        return None
    status = getattr(response, "status_code", None)
    if type(status) is not int or not 200 <= status < 300:
        return None
    final_url = str(getattr(response, "url", "") or "")
    if _origin(final_url) != authorized_origin:
        return None
    redirects = _redirect_history(response)
    if redirects is None or any(_origin(item) != authorized_origin for item in redirects):
        return None
    endpoint_detection = detect_ats(final_url, redirect_chain=redirects)
    advisory = fetched_url_advisory(endpoint_detection)
    if (advisory is None or advisory.provider not in KNOWN_ATS_PROVIDERS
            or advisory.provider != page_detection.provider
            or advisory.signal != OBSERVED_ENDPOINT_SIGNAL
            or advisory.advisory is not True):
        return None
    observation = {
        "version": 1,
        "role": role,
        "company_source_id": source_id,
        "company_id": company_id,
        "profile_id": profile_id,
        "operation_id": operation_id,
        "source_version": source_version,
        "monitoring_revision": monitoring_revision,
        "provider": advisory.provider,
        "signal": advisory.signal,
        "advisory": advisory.advisory,
    }
    if consume_verify_observation_advisory(observation, endpoint_detection, expected_role=role) is None:
        return None
    return observation


def produce_verify_observation(*, role, page_detection, response, authorized_url,
                               source_id, company_id, profile_id, operation_id,
                               source_version, monitoring_revision):
    """Backward-compatible entry point for the original Verify producer."""
    if role not in VERIFY_OBSERVATION_ROLES:
        return None
    return produce_endpoint_observation(
        role=role,
        page_detection=page_detection,
        response=response,
        authorized_url=authorized_url,
        source_id=source_id,
        company_id=company_id,
        profile_id=profile_id,
        operation_id=operation_id,
        source_version=source_version,
        monitoring_revision=monitoring_revision,
    )


def validate_endpoint_observation(value, *, expected_role, source_id, company_id,
                                  profile_id, operation_id, source_version,
                                  monitoring_revision):
    """Strictly validate one persisted observation against its exact scope."""
    if (not isinstance(value, Mapping) or set(value) != OBSERVATION_KEYS
            or expected_role not in OBSERVATION_ROLES
            or type(value.get("version")) is not int or value["version"] != 1
            or value.get("role") != expected_role
            or not _identifier(source_id) or not _identifier(company_id)
            or not _identifier(profile_id, 128) or not _identifier(operation_id)
            or not isinstance(source_version, str) or not _SHA256_RE.fullmatch(source_version)
            or not _valid_monitoring_revision(expected_role, monitoring_revision)
            or value.get("company_source_id") != source_id
            or value.get("company_id") != company_id
            or value.get("profile_id") != profile_id
            or value.get("operation_id") != operation_id
            or value.get("source_version") != source_version
            or value.get("monitoring_revision") != monitoring_revision
            or not _valid_monitoring_revision(expected_role, value.get("monitoring_revision"))
            or not isinstance(value.get("provider"), str)
            or value["provider"] not in KNOWN_ATS_PROVIDERS
            or value.get("signal") != OBSERVED_ENDPOINT_SIGNAL
            or value.get("advisory") is not True):
        return False
    return True


def validate_verify_observation(value, *, expected_role, source_id, company_id,
                                profile_id, operation_id, source_version,
                                monitoring_revision):
    """Validate one observation using the historical Verify entry point."""
    if expected_role not in VERIFY_OBSERVATION_ROLES:
        return False
    return validate_endpoint_observation(
        value,
        expected_role=expected_role,
        source_id=source_id,
        company_id=company_id,
        profile_id=profile_id,
        operation_id=operation_id,
        source_version=source_version,
        monitoring_revision=monitoring_revision,
    )


def _validate_observation_shape(value):
    if not isinstance(value, Mapping) or set(value) != OBSERVATION_KEYS:
        return None
    role = value.get("role")
    monitoring_revision = value.get("monitoring_revision")
    if (type(value.get("version")) is not int or value["version"] != 1
            or role not in OBSERVATION_ROLES
            or not _identifier(value.get("company_source_id"))
            or not _identifier(value.get("company_id"))
            or not _identifier(value.get("profile_id"), 128)
            or not _identifier(value.get("operation_id"))
            or not isinstance(value.get("source_version"), str)
            or not _SHA256_RE.fullmatch(value["source_version"])
            or not _valid_monitoring_revision(role, monitoring_revision)
            or not isinstance(value.get("provider"), str)
            or value["provider"] not in KNOWN_ATS_PROVIDERS
            or value.get("signal") != OBSERVED_ENDPOINT_SIGNAL
            or value.get("advisory") is not True):
        return None
    return value


def consume_verify_observation_advisory(observation, detection=None, *,
                                        expected_role=None, expected_binding=None):
    """Consume one typed verified-fetch observation as read-only advice.

    Validates the exact observation shape and optional scope binding, then
    projects it through the detector's typed advisory contract when a detection
    result is supplied. Raw hints, mappings, strings, tampered scopes and
    mismatched or ambiguous detections yield None. Detection classification,
    confidence, evidence, authority, enrollment and application capability are
    never changed.
    """
    value = _validate_observation_shape(observation)
    if value is None:
        return None
    if expected_role is not None and value["role"] != expected_role:
        return None
    if expected_binding is not None:
        if (not isinstance(expected_binding, Mapping) or not expected_binding
                or not set(expected_binding) <= _BINDING_FIELDS
                or any(value[key] != expected for key, expected in expected_binding.items())):
            return None
    observed = ATSDetectionAdvisory(provider=value["provider"])
    if detection is None:
        return observed
    return project_verified_fetch_advisory(detection, observed)
