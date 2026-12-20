"""MJ-REF-035 literal Google Jobs and Glassdoor assessment contract.

Synthetic only: reads the committed audit record and mutates in-memory copies.
No provider, network, credential, browser or Docker execution is involved.
"""
import copy
import json
from pathlib import Path

import pytest

from services.company_discovery.aggregator_assessment import (
    normalize_offline_fixture,
    validate_provider_assessment,
)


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


def _fixture(*, provider_id="google_jobs", **overrides):
    raw = {
        "title": "Synthetic Platform Engineer",
        "company": "Example Systems",
        "location": "Remote",
        "job_url": "https://jobs.example.invalid/posting/42",
        "application_url": "https://careers.example.invalid/apply/42",
    }
    raw.update(overrides)
    return {"fixture_only": True, "provider_id": provider_id, "raw_payload": raw}


def test_offline_fixture_maps_canonical_fields_and_digest_only_provenance():
    result = normalize_offline_fixture(_load_provider("google_jobs"), _fixture())

    assert result["provider_id"] == "google_jobs"
    assert result["canonical_job"]["title"] == "Synthetic Platform Engineer"
    assert result["canonical_job"]["company_name"] == "Example Systems"
    assert result["canonical_job"]["normalized_company_name"] == "example systems"
    assert result["canonical_job"]["location_text"] == "Remote"
    assert result["canonical_job"]["attributes"]["synthetic_fixture_only"] is True
    assert result["collection_state"] == "SYNTHETIC_FIXTURE_ONLY"
    assert result["source_health"] == "NOT_RUN"
    assert result["raw_provenance"]["kind"] == "SYNTHETIC_FIXTURE"
    assert result["raw_provenance"]["provider_id"] == "google_jobs"
    assert result["raw_provenance"]["assessment_classification"] == "NO_PUBLIC_RETRIEVAL_PATH"
    assert result["raw_provenance"]["stable_mjobs_collection_path"] is False
    assert len(result["raw_provenance"]["sha256"]) == 64
    assert result["raw_provenance"]["raw_content_retained"] is False
    assert result["raw_provenance"]["provider_collected"] is False
    assert "raw_payload" not in result


def test_offline_fixture_digest_is_stable_for_mapping_order_and_tracks_raw_change():
    assessment = _load_provider("indeed")
    original = _fixture(provider_id="indeed")
    reordered = {"fixture_only": True, "provider_id": "indeed",
                 "raw_payload": dict(reversed(list(original["raw_payload"].items())))}
    changed = _fixture(provider_id="indeed", title="Synthetic Staff Platform Engineer")

    first = normalize_offline_fixture(assessment, original)
    second = normalize_offline_fixture(assessment, reordered)
    third = normalize_offline_fixture(assessment, changed)

    assert first["raw_provenance"]["sha256"] == second["raw_provenance"]["sha256"]
    assert first["raw_provenance"]["sha256"] != third["raw_provenance"]["sha256"]


@pytest.mark.parametrize("fixture,expected", [
    ({"raw_payload": {}}, "AGGREGATOR_FIXTURE_MARKER_REQUIRED"),
    (_fixture(job_url="http://jobs.example.invalid/posting/42"), "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(application_url="https://user:pass@careers.example.invalid/apply/42"), "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(title="  "), "AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID"),
    ({"fixture_only": True, "provider_id": "google_jobs",
      "raw_payload": {"content": "x" * 65537}}, "AGGREGATOR_FIXTURE_PAYLOAD_TOO_LARGE"),
])
def test_offline_fixture_rejects_missing_marker_malformed_values_and_unbounded_payload(fixture, expected):
    with pytest.raises(ValueError, match=expected):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


def test_offline_fixture_rejects_assessment_provider_mismatch_and_extra_envelope_fields():
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_PROVIDER_MISMATCH"):
        normalize_offline_fixture(_load_provider("google_jobs"), _fixture(provider_id="indeed"))

    malformed = _fixture()
    malformed["provider_claim"] = "untrusted"
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_ENVELOPE_INVALID"):
        normalize_offline_fixture(_load_provider("google_jobs"), malformed)


def test_offline_fixture_rejects_non_object_payload():
    fixture = {"fixture_only": True, "provider_id": "google_jobs", "raw_payload": []}
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_PAYLOAD_INVALID"):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


def test_offline_fixture_rejects_assessment_that_claims_provider_enablement():
    assessment = copy.deepcopy(_load_provider("google_jobs"))
    assessment["adapter"]["enabled"] = True

    with pytest.raises(ValueError, match="AGGREGATOR_ADAPTER_MUST_REMAIN_DISABLED"):
        normalize_offline_fixture(assessment, _fixture())
