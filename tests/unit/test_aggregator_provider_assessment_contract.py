"""MJ-REF-035 literal Google Jobs and Glassdoor assessment contract.

Synthetic only: reads the committed audit record and mutates in-memory copies.
No provider, network, credential, browser or Docker execution is involved.
"""
import copy
import json
from pathlib import Path

import pytest

from services.company_discovery.aggregator_assessment import validate_provider_assessment


ROOT = Path(__file__).resolve().parents[2]
AUDIT_PATH = ROOT / "docs/evidence/2026-12-06-aggregator-source-breadth.json"

GOOGLE_CLAIM = "Neither documents a retrieval API for Google Jobs search results."
GOOGLE_INDEXING_FINDING = "does not return Google Jobs listings"
GLASSDOOR_CLAIMS = (
    "No MJobs approval, current API specification, or credentials are available, so collection remains disabled.",
    "Public page access does not authorize scraping.",
)
GLASSDOOR_TERMS_URL = "https://www.glassdoor.com/crs/api/glassdoor-public-api-terms.pdf"


def _load_provider(provider_id):
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    matches = [record for record in audit["providers"] if record["provider_id"] == provider_id]
    assert len(matches) == 1, provider_id
    return matches[0]


def _collection_violations(record):
    """Synthetic contract: a provider recorded as not collectable must show no collection signal."""
    violations = []
    if record["stable_mjobs_collection_path"] is not False:
        violations.append("stable_mjobs_collection_path")
    if record["adapter"]["enabled"] is not False:
        violations.append("adapter.enabled")
    if record["adapter"]["collection_strategy"] != "DISABLED":
        violations.append("adapter.collection_strategy")
    if record["adapter"]["health_state"] != "DISABLED":
        violations.append("adapter.health_state")
    if any(record["capabilities"].values()):
        violations.append("capabilities")
    return violations


def test_google_jobs_literal_assessment_and_indexing_evidence_are_recorded():
    record = _load_provider("google_jobs")

    assert record["classification"] == "NO_PUBLIC_RETRIEVAL_PATH"
    assert GOOGLE_CLAIM in record["assessment"]
    indexing = [item for item in record["evidence"] if item["title"] == "Using the Indexing API"]
    assert len(indexing) == 1
    assert GOOGLE_INDEXING_FINDING in indexing[0]["finding"]
    assert _collection_violations(record) == []


def test_glassdoor_literal_assessment_keeps_collection_disabled_without_approval():
    record = _load_provider("glassdoor")

    assert record["classification"] == "ACCEPTED_SITE_APPROVAL_REQUIRED"
    for claim in GLASSDOOR_CLAIMS:
        assert claim in record["assessment"]
    assert any(item["url"] == GLASSDOOR_TERMS_URL for item in record["evidence"])
    assert _collection_violations(record) == []


def test_synthetic_google_record_granting_retrieval_is_rejected():
    synthetic = copy.deepcopy(_load_provider("google_jobs"))
    synthetic["adapter"]["enabled"] = True
    synthetic["adapter"]["collection_strategy"] = "API"
    synthetic["capabilities"]["DISCOVERY"] = True

    assert _collection_violations(synthetic) == [
        "adapter.enabled",
        "adapter.collection_strategy",
        "capabilities",
    ]


def test_synthetic_glassdoor_enablement_without_approval_is_rejected():
    synthetic = copy.deepcopy(_load_provider("glassdoor"))
    synthetic["stable_mjobs_collection_path"] = True
    synthetic["adapter"]["enabled"] = True
    synthetic["adapter"]["health_state"] = "HEALTHY"
    synthetic["capabilities"]["JOB_DETAIL"] = True

    assert _collection_violations(synthetic) == [
        "stable_mjobs_collection_path",
        "adapter.enabled",
        "adapter.health_state",
        "capabilities",
    ]


@pytest.mark.parametrize("provider_id", ["google_jobs", "indeed", "linkedin", "ziprecruiter", "glassdoor"])
def test_assessment_contract_exposes_only_disabled_capabilities(provider_id):
    record = validate_provider_assessment(_load_provider(provider_id))

    assert record["provider_id"] == provider_id
    assert record["stable_mjobs_collection_path"] is False
    assert all(value is False for value in record["capabilities"].values())
    assert record["adapter"]["collection_strategy"] == "DISABLED"


@pytest.mark.parametrize("mutation,expected", [
    (lambda row: row.update(stable_mjobs_collection_path=True), "AGGREGATOR_COLLECTION_PATH_UNAPPROVED"),
    (lambda row: row["capabilities"].update(DISCOVERY=True), "AGGREGATOR_CAPABILITIES_UNSUPPORTED"),
    (lambda row: row["evidence"].__setitem__(0, {"url": "http://example.invalid"}), "AGGREGATOR_EVIDENCE_INVALID"),
])
def test_synthetic_unsupported_path_and_capability_mutations_fail_closed(mutation, expected):
    record = copy.deepcopy(_load_provider("google_jobs"))
    mutation(record)

    with pytest.raises(ValueError, match=expected):
        validate_provider_assessment(record)
