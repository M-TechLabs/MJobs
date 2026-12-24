"""Built In source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/builtin_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/BUILTIN.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
POLICY_URLS = {
    "https://builtin.com/robots.txt",
    "https://builtin.com/terms-use",
    "https://builtin.com/legal/community-terms-of-use",
    "https://knowledgebase.builtin.com/s/article/Setting-up-your-job-sync-with-Built-In-s-standard-feed-options",
}
EVIDENCE_URLS = POLICY_URLS | {
    "https://github.com/M-TechLabs/MJobs/issues/310",
    "https://github.com/M-TechLabs/MJobs/pull/1123",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_builtin_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "builtin" not in providers
    assert "built_in" not in providers
    for provider in ("builtin", "built_in"):
        with pytest.raises(SourceError) as failure:
            source_adapter({"provider": provider, "tenant": "default"})
        assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "builtin",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "builtin"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_failure_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "business_terms_updated": "April 15, 2026",
        "community_terms_updated": "May 23, 2025",
        "prohibited_automation_section": "3(f)",
        "official_api_or_feed_contract_found": False,
        "inbound_job_sync_feed_found": True,
    }


def test_evidence_records_blocked_terms_and_bounded_policy_reads_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    check = evidence["bounded_live_check"]
    expected_response = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.S09"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 310
    assert evidence["provider"] == "builtin"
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
    assert findings["business_terms_url"] == "https://builtin.com/terms-use"
    assert findings["business_terms_updated"] == fixture["policy"]["business_terms_updated"]
    assert findings["community_terms_url"] == "https://builtin.com/legal/community-terms-of-use"
    assert findings["community_terms_updated"] == fixture["policy"]["community_terms_updated"]
    assert findings["prohibited_automation_section"] == fixture["policy"]["prohibited_automation_section"]
    assert "bots, spiders, scrapers, web crawlers, indexing agents" in findings["prohibited_automation_text"]
    assert "automated devices or mechanisms" in findings["prohibited_automation_text"]
    assert findings["official_api_or_feed_contract_found"] is False
    assert fixture["policy"]["official_api_or_feed_contract_found"] is False
    assert fixture["policy"]["inbound_job_sync_feed_found"] is True
    assert findings["inbound_job_sync_article_url"] in POLICY_URLS
    assert findings["inbound_job_sync_direction"] == "employer/ATS to Built In"
    assert findings["robots_txt_grants_collection_rights"] is False
    assert "403" in findings["prior_check"]
    assert "1123" in findings["prior_check"]

    assert check["total_requests"] == 10
    assert check["unique_urls"] == 4
    assert check["method"] == "GET"
    assert check["authentication"] == "none"
    assert check["cookies_sent"] is False
    assert check["custom_headers_sent"] is False
    assert check["follow_redirects"] is False
    assert check["timeout_seconds"] == 6
    assert check["failure_retry_count"] == fixture["policy"]["max_failure_retries"] == 0
    assert check["circumvention_attempted"] is False
    assert check["job_endpoint_attempted"] is False

    passes = check["passes"]
    assert [item["purpose"] for item in passes] == [
        "status_and_headers", "policy_text_extraction", "clause_confirmation",
    ]
    assert [item["request_count"] for item in passes] == [4, 4, 2]
    assert all(item["request_count"] == len(item["requests"]) for item in passes)
    assert sum(item["request_count"] for item in passes) == check["total_requests"]
    all_requests = [request for item in passes for request in item["requests"]]
    assert {request["url"] for request in all_requests} == POLICY_URLS
    assert len({request["url"] for request in all_requests}) == check["unique_urls"]
    assert expected_response["synthetic"] is True
    for request in all_requests:
        assert request["http_status"] == expected_response["http_status"] == 200
        assert request["url"] in POLICY_URLS
    for item in passes:
        assert item["all_http_status"] == expected_response["http_status"] == 200
    for request in passes[0]["requests"]:
        assert request["server"] == expected_response["server"]
        assert request["content_type"]
        assert request["response_bytes"] > 0
        assert len(request["sha256_prefix"]) == 16

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = DOC_PATH.read_text(encoding="utf-8")
    assert "blocked; no adapter or capabilities declared" in document
    assert "clause (f)" in document
    assert "3(f)" in document
    assert "May 23, 2025" in document
    assert "April 15, 2026" in document
    assert "bots, spiders, scrapers, web crawlers, indexing agents" in document
    assert "No `builtin` source is registered" in document
    assert "No jobs/API endpoint" in document
    assert "Re-evaluate only after Built In publishes first-party documentation" in document
    assert "docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "Built In blocked evaluation — MJ-REQ-017.S09" in area
    assert "tests/fixtures/builtin_source_assessment.json" in area
    assert "tests/unit/test_builtin_source.py" in area
