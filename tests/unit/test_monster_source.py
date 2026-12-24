"""Monster source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/monster_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-f05-monster-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/MONSTER.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://www.monster.com/robots.txt",
    "https://www.monster.com/terms-of-use",
    "https://www.monster.com/about/terms-of-use",
    "https://www.monster.com/terms",
    "https://www.monster.com/inside/terms-of-use",
    "https://www.monster.com/inside/terms-of-use?intcid=inside20_Mobile_Footer_Terms_of_Use",
    "https://partner.monster.com/job-search/",
    "https://hiring.monster.com/solutions/api-guides/",
}
EVIDENCE_URLS = {
    "https://www.monster.com/inside/terms-of-use",
    "https://www.monster.com/robots.txt",
    "https://partner.monster.com/job-search/",
    "https://hiring.monster.com/solutions/api-guides/",
    "https://github.com/M-TechLabs/MJobs/issues/315",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_monster_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "monster" not in providers
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "monster", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "monster",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "monster"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_last_updated": "July 27, 2026",
        "scraping_prohibited": True,
        "partner_api_credentials_required": True,
        "official_public_api_or_feed_contract_found": False,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "terms_page_http_status": 200,
        "robots_txt_http_status": 200,
        "missing_terms_alias_http_status": 404,
        "partner_api_docs_http_status": 200,
        "partner_api_guide_http_status": 200,
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.F05"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 315
    assert evidence["provider"] == "monster"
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
    assert findings["terms_url"] == "https://www.monster.com/inside/terms-of-use"
    assert findings["terms_direct_fetch_http_status"] == expected["terms_page_http_status"] == 200
    assert findings["terms_last_updated"] == fixture["policy"]["terms_last_updated"] == "July 27, 2026"
    assert findings["scraping_prohibited"] is True
    assert fixture["policy"]["scraping_prohibited"] is True
    assert "data mining, robots, spiders" in findings["license_quote"]
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert findings["partner_api_http_status"] == expected["partner_api_docs_http_status"] == 200
    assert "AppId/AppSecret" in findings["partner_api_authentication"]
    assert findings["partner_api_public_unauthenticated"] is False
    assert findings["partner_api_credentials_required"] is fixture["policy"]["partner_api_credentials_required"] is True
    assert findings["partner_api_guide_http_status"] == expected["partner_api_guide_http_status"] == 200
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
        "https://www.monster.com/robots.txt": 200,
        "https://www.monster.com/terms-of-use": 404,
        "https://www.monster.com/about/terms-of-use": 404,
        "https://www.monster.com/terms": 404,
        "https://www.monster.com/inside/terms-of-use": 200,
        "https://www.monster.com/inside/terms-of-use?intcid=inside20_Mobile_Footer_Terms_of_Use": 200,
        "https://partner.monster.com/job-search/": 200,
        "https://hiring.monster.com/solutions/api-guides/": 200,
    }
    assert expected["missing_terms_alias_http_status"] == 404

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "July 27, 2026" in document
    assert "data mining, robots, spiders" in document
    assert "AppId and AppSecret" in document
    assert "No `monster` source is registered" in document
    assert "No jobs or API endpoint was requested" in document
    assert "Re-evaluate only after Monster publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-f05-monster-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "Monster blocked evaluation — MJ-REQ-017.F05" in area
    assert "tests/fixtures/monster_source_assessment.json" in area
    assert "tests/unit/test_monster_source.py" in area
