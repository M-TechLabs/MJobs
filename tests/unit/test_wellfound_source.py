"""Wellfound source evaluation remains blocked: no adapter or capability support."""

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
FIXTURE_PATH = ROOT / "tests/fixtures/wellfound_source_assessment.json"
EVIDENCE_PATH = ROOT / "docs/evidence/2026-12-23-mj-req-017-s03-wellfound-evaluation.json"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_wellfound_is_unregistered_and_unsupported_for_collection():
    assert "wellfound" not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    with pytest.raises(SourceError) as failure:
        source_adapter({"provider": "wellfound", "tenant": "default"})
    assert failure.value.code == "SOURCE_UNSUPPORTED"

    capabilities = company_source_capabilities({
        "provider": "wellfound",
        "tenant": "default",
        "collection_strategy": "DISABLED",
    })
    assert capabilities.strategy.value == "DISABLED"
    assert capabilities.features == frozenset()


def test_deterministic_fixture_declares_no_capabilities_or_collection():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "wellfound"
    assert fixture["expected_registration"] is False
    assert fixture["expected_error_code"] == "SOURCE_UNSUPPORTED"
    assert fixture["collection_strategy"] == "DISABLED"
    assert set(fixture["capabilities"]) == capabilities
    assert all(value is False for value in fixture["capabilities"].values())
    assert fixture["policy"] == {
        "max_retries": 0,
        "circumvention_attempted": False,
        "job_endpoint_attempted": False,
    }


def test_evidence_records_blocked_bounded_reads_without_circumvention():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    check = evidence["bounded_live_check"]
    expected_block = fixture["blocked_response"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.S03"
    assert evidence["provider"] == "wellfound"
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

    assert check["request_count"] == len(check["requests"]) == 2
    assert check["method"] == "GET"
    assert check["authentication"] == "none"
    assert check["cookies_sent"] is False
    assert check["custom_headers_sent"] is False
    assert check["follow_redirects"] is False
    assert check["timeout_seconds"] == 6
    assert check["retry_count"] == fixture["policy"]["max_retries"] == 0
    assert check["circumvention_attempted"] is False
    assert check["job_endpoint_attempted"] is False
    assert {item["url"] for item in check["requests"]} == {
        "https://wellfound.com/robots.txt",
        "https://wellfound.com/terms",
    }
    assert expected_block["synthetic"] is True
    for item in check["requests"]:
        assert item["http_status"] == expected_block["http_status"] == 403
        assert item["content_type"] == expected_block["content_type"]
        assert item["server"] == expected_block["server"]
        assert item["page_title"] == expected_block["page_title"]
        assert item["robots_meta"] == expected_block["robots_meta"]

    assert {entry["url"] for entry in evidence["evidence"]} == {
        "https://wellfound.com/terms",
        "https://wellfound.com/robots.txt",
        "https://github.com/M-TechLabs/MJobs/issues/304",
    }
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
