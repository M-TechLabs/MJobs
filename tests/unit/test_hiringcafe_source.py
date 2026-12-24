"""HiringCafe source evaluation remains blocked: no adapter or capability support."""

import json
from pathlib import Path

import pytest

from packages.persistence.store import Store
from services.company_discovery.capabilities import company_source_capabilities
from services.discovery.sources.collect import configure_source
from services.discovery.sources.contract import SourceCapability
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
    source_adapter,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/hiringcafe_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/HIRINGCAFE.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
REVIEW_URLS = {
    "https://hiringcafe.com/robots.txt",
    "https://hiringcafe.com/private-policy",
    "https://hiringcafe.com/terms-and-conditions",
    "https://hiringcafe.com/documentation/hiringcafe-claude-connector",
    "https://hiringcafe.com/about",
    "https://hiringcafe.com/",
}
EVIDENCE_URLS = {
    "https://hiringcafe.com/robots.txt",
    "https://hiringcafe.com/private-policy",
    "https://hiringcafe.com/terms-and-conditions",
    "https://hiringcafe.com/documentation/hiringcafe-claude-connector",
    "https://github.com/M-TechLabs/MJobs/issues/305",
    "https://github.com/M-TechLabs/MJobs/issues/18",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_hiringcafe_is_unregistered_and_unsupported_for_collection():
    providers = DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert "hiringcafe" not in providers
    assert "hiring_cafe" not in providers
    for provider in ("hiringcafe", "hiring_cafe"):
        with pytest.raises(SourceError) as failure:
            source_adapter({"provider": provider, "tenant": "default"})
        assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "hiringcafe",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "hiringcafe"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
        "terms_effective_date": "August 28, 2024",
        "personal_use_only": True,
        "official_public_api_or_feed_contract_found": False,
        "third_party_collection_grant_found": False,
    }
    assert fixture["policy_responses"] == {
        "synthetic": True,
        "robots_txt_http_status": 200,
        "privacy_policy_http_status": 200,
        "terms_page_http_status": 403,
        "connector_documentation_http_status": 403,
    }


def test_evidence_records_blocked_terms_and_policy_review_without_scraping():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    review = evidence["policy_review"]
    expected = fixture["policy_responses"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.S04"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 305
    assert evidence["provider"] == "hiringcafe"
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
    assert findings["terms_url"] == "https://hiringcafe.com/terms-and-conditions"
    assert findings["terms_effective_date"] == fixture["policy"]["terms_effective_date"]
    assert findings["personal_use_only"] is True
    assert fixture["policy"]["personal_use_only"] is True
    assert "own personal use" in findings["license_quote"]
    assert {
        "Republish material from HiringCafe",
        "Sell, rent, or sub-license material from HiringCafe",
        "Reproduce, duplicate, or copy material from HiringCafe",
        "Redistribute content from HiringCafe",
    }.issubset(set(findings["prohibited_actions"]))
    assert findings["terms_direct_fetch_http_status"] == expected["terms_page_http_status"] == 403
    assert findings["robots_txt_http_status"] == expected["robots_txt_http_status"] == 200
    assert findings["robots_txt_grants_collection_rights"] is False
    assert findings["privacy_policy_last_updated"] == "November 13, 2026"
    assert findings["privacy_policy_http_status"] == expected["privacy_policy_http_status"] == 200
    assert "HiringCafe Job Search Claude Connector" in findings["consumer_assistant_integrations"]
    assert "HiringCafe Job Search app for ChatGPT" in findings["consumer_assistant_integrations"]
    assert findings["third_party_collection_grant_found"] is False
    assert findings["connector_documentation_http_status"] == expected["connector_documentation_http_status"] == 403
    assert findings["official_public_api_or_feed_contract_found"] is False
    assert fixture["policy"]["official_public_api_or_feed_contract_found"] is False
    assert fixture["policy"]["third_party_collection_grant_found"] is False

    assert review["live_provider_job_requests"] == 0
    assert review["job_endpoint_attempted"] is False
    assert review["circumvention_attempted"] is False
    assert review["failure_retry_count"] == fixture["policy"]["max_retries"] == 0
    assert review["authentication"] == "none"
    assert review["follow_redirects"] is False
    assert expected["synthetic"] is True
    assert review["request_count"] == len(review["requests"]) == len(REVIEW_URLS)
    assert {item["url"] for item in review["requests"]} == REVIEW_URLS
    statuses = {item["url"]: item["http_status"] for item in review["requests"]}
    assert statuses == {
        "https://hiringcafe.com/robots.txt": expected["robots_txt_http_status"],
        "https://hiringcafe.com/private-policy": expected["privacy_policy_http_status"],
        "https://hiringcafe.com/terms-and-conditions": expected["terms_page_http_status"],
        "https://hiringcafe.com/documentation/hiringcafe-claude-connector": expected["connector_documentation_http_status"],
        "https://hiringcafe.com/about": 403,
        "https://hiringcafe.com/": 403,
    }

    assert {entry["url"] for entry in evidence["evidence"]} == EVIDENCE_URLS
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    assert len(evidence["criteria"]) == 5
    assert all(item["status"] == "PASS" for item in evidence["criteria"])
    assert evidence["limitations"]


def test_document_records_blocker_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    assert "blocked; no adapter or capabilities declared" in document
    assert "August 28, 2024" in document
    assert "own personal use" in document
    assert "republishing material from HiringCafe" in document
    assert "redistributing content from HiringCafe" in document
    assert "No `hiringcafe` source is registered" in document
    assert "No jobs/API endpoint was requested" in document
    assert "HiringCafe Job Search Claude Connector" in document
    assert "Re-evaluate only after HiringCafe publishes" in document
    assert "docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json" in document

    area = AREA_PATH.read_text(encoding="utf-8")
    assert "HiringCafe blocked evaluation — MJ-REQ-017.S04" in area
    assert "tests/fixtures/hiringcafe_source_assessment.json" in area
    assert "tests/unit/test_hiringcafe_source.py" in area


@pytest.mark.parametrize("provider", ("hiringcafe", "hiring_cafe"))
def test_deployment_extension_cannot_register_hiringcafe(provider):
    calls = []

    def factory(source, **kwargs):
        calls.append(source)
        return object()

    with pytest.raises(ValueError, match="^SOURCE_ADAPTER_ID_RESERVED$"):
        SourceAdapterRegistry([(provider, factory)])
    assert calls == []


@pytest.mark.parametrize("provider", ("hiringcafe", "hiring_cafe"))
def test_configure_source_refuses_hiringcafe_without_persisting(tmp_path, provider):
    store = Store(f"sqlite:///{(tmp_path / 'sources.db').as_posix()}")
    store.migrate()
    try:
        with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
            configure_source(store, "default", provider=provider)
        assert store.count("job_sources") == 0
    finally:
        store.engine.dispose()
