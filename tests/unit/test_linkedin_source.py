"""LinkedIn source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/linkedin_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-f01-linkedin-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/LINKEDIN.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://www.linkedin.com/legal/user-agreement",
    "https://www.linkedin.com/robots.txt",
    "https://www.linkedin.com/legal/crawling-terms",
    "https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions?lang=en",
    "https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/overview",
}
EVIDENCE_URLS = {
    "https://www.linkedin.com/legal/user-agreement",
    "https://www.linkedin.com/robots.txt",
    "https://www.linkedin.com/legal/crawling-terms",
    "https://www.linkedin.com/help/linkedin/answer/a1341387/prohibited-software-and-extensions?lang=en",
    "https://learn.microsoft.com/en-us/linkedin/talent/job-postings/api/overview",
    "https://github.com/M-TechLabs/MJobs/issues/311",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_linkedin_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "linkedin" not in providers
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "linkedin", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "linkedin",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "linkedin"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_effective_date": "November 3, 2025",
        "crawling_terms_last_revised": "May 25, 2017",
        "scraping_prohibited": True,
        "official_public_api_or_feed_contract_found": False,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "terms_page_http_status": 200,
        "robots_txt_http_status": 200,
        "crawling_terms_http_status": 200,
        "help_prohibited_software_http_status": 200,
        "official_partner_api_http_status": 200,
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.F01"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 311
    assert evidence["provider"] == "linkedin"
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
    assert findings["user_agreement_url"] == "https://www.linkedin.com/legal/user-agreement"
    assert findings["user_agreement_http_status"] == expected["terms_page_http_status"] == 200
    assert findings["user_agreement_effective_date"] == fixture["policy"]["terms_effective_date"]
    assert findings["crawling_terms_http_status"] == expected["crawling_terms_http_status"] == 200
    assert findings["crawling_terms_last_revised"] == fixture["policy"]["crawling_terms_last_revised"]
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert "without the express permission" in findings["robots_txt_notice"]
    assert findings["scraping_prohibited"] is True
    assert "to scrape or copy the Services" in findings["license_quote"]
    assert findings["help_prohibited_software_http_status"] == expected["help_prohibited_software_http_status"] == 200
    assert findings["crawling_terms_express_permission_required"] is True
    assert findings["crawling_terms_use_confined_to_public_search_indexing"] is True
    assert findings["official_partner_api_http_status"] == expected["official_partner_api_http_status"] == 200
    assert findings["official_partner_api_new_partnerships_open"] is False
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
    assert all(item["http_status"] == 200 for item in review["requests"])

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "November 3, 2025" in document
    assert "May 25, 2017" in document
    assert "to scrape or copy the Services" in document
    assert "without the express permission" in document
    assert "No `linkedin` source is registered" in document
    assert "No jobs or API endpoint was requested" in document
    assert "not accepting new partnerships" in document
    assert "Re-evaluate only after LinkedIn publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-f01-linkedin-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "LinkedIn blocked evaluation — MJ-REQ-017.F01" in area
    assert "tests/fixtures/linkedin_source_assessment.json" in area
    assert "tests/unit/test_linkedin_source.py" in area
