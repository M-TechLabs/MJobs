"""Indeed source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/indeed_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-f02-indeed-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/INDEED.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://www.indeed.com/legal",
    "https://www.indeed.com/robots.txt",
    "https://www.indeed.com/legal?hl=en_US",
    "https://bh.indeed.com/legal?hl=en",
    "https://docs.indeed.com/mcp",
    "https://docs.indeed.com/",
}
EVIDENCE_URLS = {
    "https://www.indeed.com/legal",
    "https://www.indeed.com/robots.txt",
    "https://docs.indeed.com/",
    "https://docs.indeed.com/mcp",
    "https://github.com/M-TechLabs/MJobs/issues/312",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_indeed_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "indeed" not in providers
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "indeed", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "indeed",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "indeed"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "scraping_prohibited": True,
        "robots_conditional_crawl_only": True,
        "official_public_api_or_feed_contract_found": False,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "terms_page_http_status": 200,
        "robots_txt_http_status": 200,
        "docs_mcp_http_status": 403,
        "docs_home_http_status": 403,
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.F02"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 312
    assert evidence["provider"] == "indeed"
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
    assert findings["terms_url"] == "https://www.indeed.com/legal"
    assert findings["terms_direct_fetch_http_status"] == expected["terms_page_http_status"] == 200
    assert findings["scraping_prohibited"] is True
    assert fixture["policy"]["scraping_prohibited"] is True
    assert "Use any automated system" in findings["license_quote"]
    assert "robots.txt" in findings["license_quote"]
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert findings["robots_conditional_crawl_only"] is True
    assert findings["docs_http_status"] == 403
    assert expected["docs_mcp_http_status"] == expected["docs_home_http_status"] == 403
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
    assert review["request_count"] == len(review["requests"]) == len(REVIEW_URLS)
    assert {item["url"] for item in review["requests"]} == REVIEW_URLS
    statuses = {item["url"]: item["http_status"] for item in review["requests"]}
    assert statuses == {
        "https://www.indeed.com/legal": 200,
        "https://www.indeed.com/robots.txt": 200,
        "https://www.indeed.com/legal?hl=en_US": 200,
        "https://bh.indeed.com/legal?hl=en": 200,
        "https://docs.indeed.com/mcp": 403,
        "https://docs.indeed.com/": 403,
    }

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "Use any automated system" in document
    assert "robots.txt" in document
    assert "Security Check" in document
    assert "No `indeed` source is registered" in document
    assert "No jobs or API endpoint was requested" in document
    assert "Re-evaluate only after Indeed publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-f02-indeed-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "Indeed blocked evaluation — MJ-REQ-017.F02" in area
    assert "tests/fixtures/indeed_source_assessment.json" in area
    assert "tests/unit/test_indeed_source.py" in area
