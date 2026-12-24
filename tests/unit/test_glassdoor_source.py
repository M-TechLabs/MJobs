"""Glassdoor source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/glassdoor_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-f04-glassdoor-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/GLASSDOOR.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://www.glassdoor.com/robots.txt",
    "https://www.glassdoor.com/about/terms/",
    "https://www.glassdoor.com/terms/",
    "https://www.glassdoor.com/about/terms-2024-02-17/",
    "https://www.glassdoor.com/crs/api/glassdoor-public-api-terms.pdf",
    "https://www.glassdoor.com/about/terms-history/",
}
EVIDENCE_URLS = {
    "https://www.glassdoor.com/about/terms/",
    "https://www.glassdoor.com/about/terms-2024-02-17/",
    "https://www.glassdoor.com/robots.txt",
    "https://www.glassdoor.com/crs/api/glassdoor-public-api-terms.pdf",
    "https://github.com/M-TechLabs/MJobs/issues/314",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_glassdoor_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "glassdoor" not in providers
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "glassdoor", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "glassdoor",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "glassdoor"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_revision_date": "February 17, 2024",
        "scraping_prohibited": True,
        "public_api_approval_required": True,
        "official_public_api_or_feed_contract_found": False,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "robots_txt_http_status": 200,
        "terms_page_http_status": 403,
        "terms_history_http_status": 403,
        "public_api_terms_fetch_status": "UNSUPPORTED_CONTENT_TYPE",
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.F04"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 314
    assert evidence["provider"] == "glassdoor"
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
    assert findings["terms_url"] == "https://www.glassdoor.com/about/terms/"
    assert findings["terms_direct_fetch_http_status"] == expected["terms_page_http_status"] == 403
    assert findings["terms_revision_date"] == fixture["policy"]["terms_revision_date"] == "February 17, 2024"
    assert findings["scraping_prohibited"] is True
    assert fixture["policy"]["scraping_prohibited"] is True
    assert "scrape, strip, or mine data" in findings["license_quote"]
    assert "express written permission" in findings["license_quote"]
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert findings["public_api_approval_required"] is fixture["policy"]["public_api_approval_required"] is True
    assert findings["official_public_api_or_feed_contract_found"] is False
    assert fixture["policy"]["official_public_api_or_feed_contract_found"] is False
    assert findings["third_party_collection_grant_found"] is False
    assert fixture["policy"]["third_party_collection_grant_found"] is False

    assert review["live_provider_job_requests"] == 0
    assert review["job_endpoint_attempted"] is False
    assert review["circumvention_attempted"] is False
    assert review["failure_retry_count"] == fixture["policy"]["max_retries"] == 0
    assert review["authentication"] == "none"
    assert expected["synthetic"] is True
    assert review["request_count"] == len(review["requests"]) == 7
    assert {item["url"] for item in review["requests"]} == REVIEW_URLS
    assert review["unique_policy_urls"] == len(REVIEW_URLS) == 6
    statuses = [(item["url"], item["http_status"]) for item in review["requests"]]
    assert statuses == [
        ("https://www.glassdoor.com/robots.txt", 200),
        ("https://www.glassdoor.com/about/terms/", 403),
        ("https://www.glassdoor.com/terms/", 403),
        ("https://www.glassdoor.com/about/terms-2024-02-17/", 403),
        ("https://www.glassdoor.com/crs/api/glassdoor-public-api-terms.pdf", None),
        ("https://www.glassdoor.com/about/terms-history/", 403),
        ("https://www.glassdoor.com/about/terms-2024-02-17/", 403),
    ]
    assert expected["terms_history_http_status"] == 403
    assert expected["public_api_terms_fetch_status"] == "UNSUPPORTED_CONTENT_TYPE"

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "February 17, 2024" in document
    assert "scrape, strip, or mine data" in document
    assert "Humans only" in document
    assert "No `glassdoor` source is registered" in document
    assert "No jobs or API endpoint was requested" in document
    assert "ACCEPTED_SITE_APPROVAL_REQUIRED" in document
    assert "Re-evaluate only after Glassdoor publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-f04-glassdoor-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "Glassdoor blocked evaluation — MJ-REQ-017.F04" in area
    assert "tests/fixtures/glassdoor_source_assessment.json" in area
    assert "tests/unit/test_glassdoor_source.py" in area
