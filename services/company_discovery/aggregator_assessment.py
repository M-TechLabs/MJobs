"""Fail-closed contracts for assessed third-party job aggregators.

This module describes provider access decisions; it does not collect jobs or
authorize network requests. A future source adapter needs a separately reviewed
stable path and explicit capability record before collection can be enabled.
"""
from __future__ import annotations

import hashlib
import json
from urllib.parse import urlsplit

from services.normalization.jobs import canonical_job_view


PROVIDER_CLASSIFICATIONS = {
    "google_jobs": "NO_PUBLIC_RETRIEVAL_PATH",
    "indeed": "BETA_CLIENT_RESTRICTED",
    "linkedin": "POSTING_ONLY_PARTNER_RESTRICTED",
    "ziprecruiter": "DIRECT_MCP_ACCESS_BLOCKED",
    "glassdoor": "ACCEPTED_SITE_APPROVAL_REQUIRED",
}
CAPABILITIES = frozenset({
    "DISCOVERY", "JOB_DETAIL", "SALARY", "REMOTE_METADATA",
    "APPLICATION_REDIRECT", "DIRECT_APPLICATION", "APPLICATION_STATUS",
})
_DISABLED_ADAPTER = {
    "enabled": False,
    "collection_strategy": "DISABLED",
    "health_state": "DISABLED",
    "normalization_state": "NOT_IMPLEMENTED",
    "raw_provenance_state": "NOT_COLLECTED",
}


def validate_provider_assessment(record: object) -> dict:
    """Return a defensive copy of a valid assessment, otherwise fail closed.

    These five known aggregators currently have no established MJobs retrieval
    path. Public pages, search visibility, and partner posting APIs do not grant
    collection permission. This contract deliberately has no network client.
    """
    if not isinstance(record, dict):
        raise ValueError("AGGREGATOR_ASSESSMENT_INVALID")
    provider = record.get("provider_id")
    if (provider not in PROVIDER_CLASSIFICATIONS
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
            or any(not isinstance(item, dict) or not isinstance(item.get("url"), str)
                   or urlsplit(item["url"]).scheme != "https"
                   or not urlsplit(item["url"]).hostname for item in evidence)):
        raise ValueError("AGGREGATOR_EVIDENCE_INVALID")
    return {
        "provider_id": provider,
        "classification": record["classification"],
        "stable_mjobs_collection_path": False,
        "adapter": dict(_DISABLED_ADAPTER),
        "capabilities": {name: False for name in sorted(CAPABILITIES)},
        "evidence": [dict(item) for item in evidence],
    }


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
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise ValueError("AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID")
        fields[name] = value.strip()
    for name in ("job_url", "application_url"):
        value = raw.get(name)
        try:
            parsed = urlsplit(value) if isinstance(value, str) else None
            valid = (parsed is not None and parsed.scheme == "https" and bool(parsed.hostname)
                     and parsed.username is None and parsed.password is None)
        except ValueError:
            valid = False
        if not valid or len(value) > 2000:
            raise ValueError("AGGREGATOR_FIXTURE_URL_INVALID")
        fields[name] = value

    canonical = canonical_job_view({
        "id": f"synthetic:{checked['provider_id']}:{hashlib.sha256(serialized).hexdigest()[:16]}",
        "company_id": None,
        "title": fields["title"],
        "company": fields["company"],
        "location": fields["location"],
        "description": "",
        "remote_type": "UNKNOWN",
        "skills": [],
        "attributes": {"synthetic_fixture_only": True},
    })
    return {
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
            "sha256": hashlib.sha256(serialized).hexdigest(),
            "raw_content_retained": False,
            "provider_collected": False,
        },
    }
