"""Fail-closed contracts for assessed third-party job aggregators.

This module describes provider access decisions; it does not collect jobs or
authorize network requests. A future source adapter needs a separately reviewed
stable path and explicit capability record before collection can be enabled.
"""
from __future__ import annotations

from urllib.parse import urlsplit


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
