"""Working Nomads source evaluation remains blocked: no adapter or capability support."""

import json
from pathlib import Path

import pytest

from services.company_discovery.capabilities import company_source_capabilities
from services.discovery.sources.contract import SourceCapability
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    source_adapter,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/workingnomads_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-s05-workingnomads-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/WORKINGNOMADS.md"
POLICY_URLS = {
    "https://www.workingnomads.com/terms-and-conditions",
    "https://www.workingnomads.com/robots.txt",
    "https://www.workingnomads.com/faq",
    "https://www.workingnomads.com/about-us",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_workingnomads_is_unregistered_and_unsupported_for_collection():
    assert "workingnomads" not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "workingnomads", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "workingnomads",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "workingnomads"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_last_updated": "11 March 2025",
        "restricted_use_section": "3.1(d)",
        "official_api_or_feed_contract_found": False,
    }


def test_evidence_records_blocked_terms_and_bounded_policy_reads_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    check = evidence["bounded_live_check"]
    expected_response = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.S05"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 306
    assert evidence["provider"] == "workingnomads"
    assert evidence["result"] == "BLOCKED"
    assert evidence["adapter"] == {
        "registered": False,
        "enabled": False,
        "collection_strategy": "DISABLED",
        "health_state": "DISABLED",
        "normalization_state": "NOT_IMPLEMENTED",
        "raw_provenance_state": "NOT_COLLECTED",
    }
    assert set(evidence["capabilities"]) == capabilities
    assert all(value is False for value in evidence["capabilities"].values())

    findings = evidence["policy_findings"]
    assert findings["terms_url"] in POLICY_URLS
    assert findings["terms_last_updated"] == fixture["policy"]["terms_last_updated"]
    assert findings["restricted_use_section"] == fixture["policy"]["restricted_use_section"]
    assert "competitive product or service" in findings["restricted_use_text"]
    assert findings["official_api_or_feed_contract_found"] is False
    assert fixture["policy"]["official_api_or_feed_contract_found"] is False
    assert findings["footer_api_link"] == "https://www.workingnomads.com/api/exposed_jobs/"
    assert findings["footer_api_link_documented"] is False

    assert check["request_count"] == len(check["requests"]) == 4
    assert check["method"] == "GET"
    assert check["authentication"] == "none"
    assert check["cookies_sent"] is False
    assert check["custom_headers_sent"] is False
    assert check["follow_redirects"] is False
    assert check["timeout_seconds"] == 6
    assert check["retry_count"] == fixture["policy"]["max_retries"] == 0
    assert check["circumvention_attempted"] is False
    assert check["job_endpoint_attempted"] is False
    assert {item["url"] for item in check["requests"]} == POLICY_URLS
    assert all(item["url"] != findings["footer_api_link"] for item in check["requests"])
    assert expected_response["synthetic"] is True
    for item in check["requests"]:
        assert item["http_status"] == expected_response["http_status"] == 200
        assert item["server"] == expected_response["server"]
        assert item["content_type"]

    assert {entry["url"] for entry in evidence["evidence"]} == POLICY_URLS | {
        "https://github.com/M-TechLabs/MJobs/issues/306"
    }
    assert all(entry["finding"].strip() for entry in evidence["evidence"])


def test_document_records_blocker_and_reevaluation_condition():
    document = DOC_PATH.read_text(encoding="utf-8")
    assert "blocked; no adapter or capabilities declared" in document
    assert "3.1(d)" in document
    assert "2.2" in document
    assert "https://www.workingnomads.com/api/exposed_jobs/" in document
    assert "No jobs/API endpoint was" in document
    assert "No `workingnomads` source is registered" in document
