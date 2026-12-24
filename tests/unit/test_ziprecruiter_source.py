"""ZipRecruiter source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/ziprecruiter_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-f03-ziprecruiter-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/ZIPRECRUITER.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://www.ziprecruiter.com/terms",
    "https://www.ziprecruiter.com/robots.txt",
    "https://www.ziprecruiter.com/terms-of-use",
    "https://www.ziprecruiter.global/en/terms",
    "https://www.ziprecruiter.com/llms.txt",
    "https://www.ziprecruiter.com/partner/documentation/mcp-connector/",
    "https://www.ziprecruiter.com/partner/documentation/job-api/",
    "https://www.ziprecruiter.com/partner/",
    "https://www.ziprecruiter.com/terms-and-conditions",
}
EVIDENCE_URLS = {
    "https://www.ziprecruiter.com/terms",
    "https://www.ziprecruiter.com/robots.txt",
    "https://www.ziprecruiter.com/llms.txt",
    "https://www.ziprecruiter.com/partner/documentation/mcp-connector/",
    "https://www.ziprecruiter.com/partner/documentation/job-api/",
    "https://github.com/M-TechLabs/MJobs/issues/313",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_ziprecruiter_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "ziprecruiter" not in providers
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "ziprecruiter", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "ziprecruiter",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "ziprecruiter"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_effective_date": "August 11, 2026",
        "scraping_prohibited": True,
        "official_public_mcp_documented": True,
        "direct_mcp_access_established": False,
        "prior_mcp_initialize_http_status": 403,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "terms_com_http_status": 403,
        "terms_global_http_status": 200,
        "robots_txt_http_status": 200,
        "llms_txt_http_status": 200,
        "partner_docs_http_status": 403,
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.F03"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 313
    assert evidence["provider"] == "ziprecruiter"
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
    assert findings["terms_url"] == "https://www.ziprecruiter.com/terms"
    assert findings["terms_com_http_status"] == expected["terms_com_http_status"] == 403
    assert findings["terms_global_http_status"] == expected["terms_global_http_status"] == 200
    assert findings["terms_effective_date"] == fixture["policy"]["terms_effective_date"] == "August 11, 2026"
    assert findings["scraping_prohibited"] is True
    assert fixture["policy"]["scraping_prohibited"] is True
    assert "crawling" in findings["license_quote"]
    assert "scraping" in findings["license_quote"]
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert "Bingbot/MSNbot disallow /jobs/ and /jobs-search" in findings["robots_txt_notes"]
    assert "Googlebot may access /jobs/" in findings["robots_txt_notes"]
    assert findings["llms_txt_http_status"] == expected["llms_txt_http_status"] == 200
    assert findings["official_public_mcp_documented"] is fixture["policy"]["official_public_mcp_documented"] is True
    assert findings["direct_mcp_access_established"] is fixture["policy"]["direct_mcp_access_established"] is False
    assert findings["prior_mcp_initialize_probe_http_status"] == fixture["policy"]["prior_mcp_initialize_http_status"] == 403
    assert findings["third_party_collection_grant_found"] is False
    assert fixture["policy"]["third_party_collection_grant_found"] is False

    assert review["live_provider_job_requests"] == 0
    assert review["job_endpoint_attempted"] is False
    assert review["api_endpoint_called"] is False
    assert review["prior_mcp_probe_reused_not_repeated"] is True
    assert review["circumvention_attempted"] is False
    assert review["failure_retry_count"] == fixture["policy"]["max_retries"] == 0
    assert review["authentication"] == "none"
    assert expected["synthetic"] is True
    assert review["request_count"] == len(review["requests"]) == len(REVIEW_URLS)
    assert {item["url"] for item in review["requests"]} == REVIEW_URLS
    statuses = {item["url"]: item["http_status"] for item in review["requests"]}
    assert statuses == {
        "https://www.ziprecruiter.com/terms": 403,
        "https://www.ziprecruiter.com/robots.txt": 200,
        "https://www.ziprecruiter.com/terms-of-use": 403,
        "https://www.ziprecruiter.global/en/terms": 200,
        "https://www.ziprecruiter.com/llms.txt": 200,
        "https://www.ziprecruiter.com/partner/documentation/mcp-connector/": 403,
        "https://www.ziprecruiter.com/partner/documentation/job-api/": 403,
        "https://www.ziprecruiter.com/partner/": 403,
        "https://www.ziprecruiter.com/terms-and-conditions": 403,
    }

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "August 11, 2026" in document
    assert "crawling" in document
    assert "scraping" in document
    assert "deny-by-default" in document
    assert "Bingbot/MSNbot disallow `/jobs/` and `/jobs-search`" in document
    assert "Googlebot may access `/jobs/`" in document
    assert "https://api.ziprecruiter.com/mcp" in document
    assert "HTTP 403" in document
    assert "No `ziprecruiter` source is registered" in document
    assert "No jobs or API endpoint was requested" in document
    assert "Re-evaluate only after ZipRecruiter publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-f03-ziprecruiter-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "ZipRecruiter blocked evaluation — MJ-REQ-017.F03" in area
    assert "tests/fixtures/ziprecruiter_source_assessment.json" in area
    assert "tests/unit/test_ziprecruiter_source.py" in area
