"""Fail-closed contracts for assessed third-party job aggregators.

This module describes provider access decisions; it does not collect jobs or
authorize network requests. A future source adapter needs a separately reviewed
stable path and explicit capability record before collection can be enabled.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from urllib.parse import urlsplit

from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapabilities,
    SourceCapability,
)
from services.normalization.jobs import canonical_job_view


PROVIDER_CLASSIFICATIONS = {
    "google_jobs": "NO_PUBLIC_RETRIEVAL_PATH",
    "indeed": "BETA_CLIENT_RESTRICTED",
    "linkedin": "POSTING_ONLY_PARTNER_RESTRICTED",
    "ziprecruiter": "DIRECT_MCP_ACCESS_BLOCKED",
    "glassdoor": "ACCEPTED_SITE_APPROVAL_REQUIRED",
}
ASSESSED_AGGREGATOR_PROVIDER_IDS = frozenset(PROVIDER_CLASSIFICATIONS)
CAPABILITIES = frozenset(capability.value for capability in SourceCapability)
CIRCUMVENTION_MECHANISMS = frozenset({
    "anti_bot_bypass",
    "captcha_solving",
    "stealth",
    "fingerprint_spoofing",
    "proxy_rotation",
    "rate_limit_bypass",
    "access_control_bypass",
    "mfa_bypass",
})
TRANSPORT_POLICY_KEYS = frozenset({
    "rate_limit_per_minute",
    "request_timeout_seconds",
    "max_retries",
    "backoff_seconds",
    "circumvention",
})
_EVIDENCE_KEYS = frozenset({"title", "url", "finding"})
_RESULT_KEYS = frozenset({
    "provider_id", "canonical_job", "job_url", "application_url",
    "collection_state", "source_health", "raw_provenance",
})
_PROVENANCE_KEYS = frozenset({
    "kind", "provider_id", "assessment_classification",
    "stable_mjobs_collection_path", "sha256", "raw_content_retained",
    "provider_collected",
})
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")
_DISABLED_ADAPTER = {
    "enabled": False,
    "collection_strategy": "DISABLED",
    "health_state": "DISABLED",
    "normalization_state": "NOT_IMPLEMENTED",
    "raw_provenance_state": "NOT_COLLECTED",
}
_CANONICAL_KEYS = frozenset(canonical_job_view({
    "id": "synthetic:reference:0",
    "company_id": None,
    "title": "reference",
    "company": "reference",
    "location": "reference",
    "description": "",
    "remote_type": "UNKNOWN",
    "skills": [],
    "attributes": {"synthetic_fixture_only": True},
}))


def _valid_https_url(value: object, *, maximum: int = 2000) -> bool:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > maximum
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
        return (parsed.scheme == "https" and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and (port is None or 1 <= port <= 65535))
    except ValueError:
        return False


def _valid_evidence(item: object) -> bool:
    if not isinstance(item, dict) or set(item) != _EVIDENCE_KEYS:
        return False
    for name in ("title", "finding"):
        value = item[name]
        if (not isinstance(value, str) or not value.strip() or len(value) > 1000
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            return False
    return _valid_https_url(item["url"])


def _finite_number(value: object, *, minimum: float, maximum: float,
                   minimum_inclusive: bool) -> bool:
    if type(value) not in (int, float) or not math.isfinite(value):
        return False
    if value > maximum:
        return False
    return value >= minimum if minimum_inclusive else value > minimum


def validate_provider_assessment(record: object) -> dict:
    """Return a defensive copy of a valid assessment, otherwise fail closed.

    These five known aggregators currently have no established MJobs retrieval
    path. Public pages, search visibility, and partner posting APIs do not grant
    collection permission. This contract deliberately has no network client.
    """
    if not isinstance(record, dict):
        raise ValueError("AGGREGATOR_ASSESSMENT_INVALID")
    provider = record.get("provider_id")
    if (not isinstance(provider, str) or provider not in PROVIDER_CLASSIFICATIONS
            or record.get("classification") != PROVIDER_CLASSIFICATIONS[provider]
            or record.get("stable_mjobs_collection_path") is not False):
        raise ValueError("AGGREGATOR_COLLECTION_PATH_UNAPPROVED")
    adapter = record.get("adapter")
    if adapter != _DISABLED_ADAPTER:
        raise ValueError("AGGREGATOR_ADAPTER_MUST_REMAIN_DISABLED")
    capabilities = record.get("capabilities")
    if (not isinstance(capabilities, dict) or set(capabilities) != CAPABILITIES
            or any(value is not False for value in capabilities.values())):
        raise ValueError("AGGREGATOR_CAPABILITIES_UNSUPPORTED")
    evidence = record.get("evidence")
    if (not isinstance(evidence, list) or not evidence
            or any(not _valid_evidence(item) for item in evidence)):
        raise ValueError("AGGREGATOR_EVIDENCE_INVALID")
    return {
        "provider_id": provider,
        "classification": record["classification"],
        "stable_mjobs_collection_path": False,
        "adapter": dict(_DISABLED_ADAPTER),
        "capabilities": {name: False for name in sorted(CAPABILITIES)},
        "evidence": [
            {name: item[name] for name in sorted(_EVIDENCE_KEYS)}
            for item in evidence
        ],
    }


def validate_assessment_catalog(records: object) -> tuple[dict, ...]:
    """Validate that a complete, duplicate-free set of five assessments is supplied."""
    if not isinstance(records, (list, tuple)) or len(records) != len(PROVIDER_CLASSIFICATIONS):
        raise ValueError("AGGREGATOR_CATALOG_INCOMPLETE")
    validated = {}
    for record in records:
        checked = validate_provider_assessment(record)
        provider = checked["provider_id"]
        if provider in validated:
            raise ValueError("AGGREGATOR_CATALOG_DUPLICATE")
        validated[provider] = checked
    if set(validated) != set(PROVIDER_CLASSIFICATIONS):
        raise ValueError("AGGREGATOR_CATALOG_INCOMPLETE")
    return tuple(validated[provider] for provider in sorted(validated))


def source_capability_contract(assessment: object) -> SourceCapabilities:
    """Project a valid assessment into the production disabled capability contract."""
    validate_provider_assessment(assessment)
    return SourceCapabilities(CollectionStrategy.DISABLED, frozenset())


def validate_collection_transport_policy(policy: object) -> dict:
    """Validate fail-closed guardrails required for any future admitted provider.

    This does not admit a provider. It defines the bounded rate limit, request
    timeout, retry/backoff and anti-circumvention declaration that a separately
    reviewed adapter path would need before network collection could be enabled.
    """
    if not isinstance(policy, dict) or set(policy) != TRANSPORT_POLICY_KEYS:
        raise ValueError("AGGREGATOR_TRANSPORT_POLICY_INVALID")
    rate = policy["rate_limit_per_minute"]
    timeout = policy["request_timeout_seconds"]
    retries = policy["max_retries"]
    backoff = policy["backoff_seconds"]
    if type(rate) is not int or not 1 <= rate <= 60:
        raise ValueError("AGGREGATOR_RATE_LIMIT_INVALID")
    if not _finite_number(timeout, minimum=0, maximum=60, minimum_inclusive=False):
        raise ValueError("AGGREGATOR_REQUEST_TIMEOUT_INVALID")
    if type(retries) is not int or not 0 <= retries <= 5:
        raise ValueError("AGGREGATOR_RETRY_POLICY_INVALID")
    if not _finite_number(backoff, minimum=0, maximum=300, minimum_inclusive=False):
        raise ValueError("AGGREGATOR_BACKOFF_INVALID")
    circumvention = policy["circumvention"]
    if (not isinstance(circumvention, dict) or set(circumvention) != CIRCUMVENTION_MECHANISMS
            or any(value is not False for value in circumvention.values())):
        raise ValueError("AGGREGATOR_CIRCUMVENTION_FORBIDDEN")
    return {
        "rate_limit_per_minute": rate,
        "request_timeout_seconds": timeout,
        "max_retries": retries,
        "backoff_seconds": backoff,
        "circumvention": {name: False for name in sorted(CIRCUMVENTION_MECHANISMS)},
    }


def validate_offline_fixture_result(result: object) -> dict:
    """Validate a synthetic fixture result and return a defensive copy.

    The result must retain only digest provenance and must never claim provider
    collection, healthy production state or retained raw content.
    """
    if not isinstance(result, dict) or set(result) != _RESULT_KEYS:
        raise ValueError("AGGREGATOR_FIXTURE_RESULT_INVALID")
    provider = result.get("provider_id")
    if (not isinstance(provider, str) or provider not in PROVIDER_CLASSIFICATIONS
            or result.get("collection_state") != "SYNTHETIC_FIXTURE_ONLY"
            or result.get("source_health") != "NOT_RUN"
            or not _valid_https_url(result.get("job_url"))
            or not _valid_https_url(result.get("application_url"))):
        raise ValueError("AGGREGATOR_FIXTURE_RESULT_INVALID")
    provenance = result.get("raw_provenance")
    if (not isinstance(provenance, dict) or set(provenance) != _PROVENANCE_KEYS
            or provenance.get("kind") != "SYNTHETIC_FIXTURE"
            or provenance.get("provider_id") != provider
            or provenance.get("assessment_classification") != PROVIDER_CLASSIFICATIONS[provider]
            or provenance.get("stable_mjobs_collection_path") is not False
            or provenance.get("raw_content_retained") is not False
            or provenance.get("provider_collected") is not False
            or not isinstance(provenance.get("sha256"), str)
            or not _SHA256_HEX.fullmatch(provenance["sha256"])):
        raise ValueError("AGGREGATOR_FIXTURE_PROVENANCE_INVALID")
    canonical = result.get("canonical_job")
    digest = provenance["sha256"]
    if (not isinstance(canonical, dict) or set(canonical) != _CANONICAL_KEYS
            or canonical.get("canonical_job_id") != f"synthetic:{provider}:{digest[:16]}"
            or canonical.get("company_id") is not None
            or canonical.get("description_text") != ""
            or canonical.get("description_html") is not None
            or canonical.get("remote_type") != "UNKNOWN"
            or canonical.get("skills") != []
            or canonical.get("attributes") != {"synthetic_fixture_only": True}
            or not isinstance(canonical.get("title"), str) or not canonical["title"].strip()
            or not isinstance(canonical.get("company_name"), str)
            or not canonical["company_name"].strip()
            or not isinstance(canonical.get("location_text"), str)
            or not canonical["location_text"].strip()):
        raise ValueError("AGGREGATOR_FIXTURE_RESULT_INVALID")
    return copy.deepcopy(result)


def normalize_offline_fixture(assessment: object, fixture: object) -> dict:
    """Map an explicitly synthetic posting fixture with digest-only provenance.

    This exercises the future normalization boundary without enabling provider
    access, treating fixture values as collected jobs, or retaining raw content.
    """
    checked = validate_provider_assessment(assessment)
    if not isinstance(fixture, dict) or fixture.get("fixture_only") is not True:
        raise ValueError("AGGREGATOR_FIXTURE_MARKER_REQUIRED")
    if set(fixture) != {"fixture_only", "provider_id", "raw_payload"}:
        raise ValueError("AGGREGATOR_FIXTURE_ENVELOPE_INVALID")
    if fixture.get("provider_id") != checked["provider_id"]:
        raise ValueError("AGGREGATOR_FIXTURE_PROVIDER_MISMATCH")
    raw = fixture.get("raw_payload")
    if not isinstance(raw, dict):
        raise ValueError("AGGREGATOR_FIXTURE_PAYLOAD_INVALID")
    try:
        serialized = json.dumps(raw, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("AGGREGATOR_FIXTURE_PAYLOAD_INVALID") from exc
    if len(serialized) > 65536:
        raise ValueError("AGGREGATOR_FIXTURE_PAYLOAD_TOO_LARGE")

    fields = {}
    for name in ("title", "company", "location"):
        value = raw.get(name)
        if (not isinstance(value, str) or not value.strip() or len(value) > 500
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise ValueError("AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID")
        fields[name] = value.strip()
    for name in ("job_url", "application_url"):
        value = raw.get(name)
        if not _valid_https_url(value):
            raise ValueError("AGGREGATOR_FIXTURE_URL_INVALID")
        fields[name] = value

    digest = hashlib.sha256(serialized).hexdigest()
    canonical = canonical_job_view({
        "id": f"synthetic:{checked['provider_id']}:{digest[:16]}",
        "company_id": None,
        "title": fields["title"],
        "company": fields["company"],
        "location": fields["location"],
        "description": "",
        "remote_type": "UNKNOWN",
        "skills": [],
        "attributes": {"synthetic_fixture_only": True},
    })
    return validate_offline_fixture_result({
        "provider_id": checked["provider_id"],
        "canonical_job": canonical,
        "job_url": fields["job_url"],
        "application_url": fields["application_url"],
        "collection_state": "SYNTHETIC_FIXTURE_ONLY",
        "source_health": "NOT_RUN",
        "raw_provenance": {
            "kind": "SYNTHETIC_FIXTURE",
            "provider_id": checked["provider_id"],
            "assessment_classification": checked["classification"],
            "stable_mjobs_collection_path": False,
            "sha256": digest,
            "raw_content_retained": False,
            "provider_collected": False,
        },
    })
