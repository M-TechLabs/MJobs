"""Remote Rocketship evaluation: fictional sandbox preview only, no live scraping."""

import json
from pathlib import Path
import socket

import pytest

from services.discovery.sources import remoterocketship as module
from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapability,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    source_adapter,
)
from services.discovery.sources.remoterocketship import SANDBOX_URL


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/remoterocketship_source_assessment.json"
EVIDENCE_PATH = (
    ROOT / "docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json"
)
DOC_PATH = ROOT / "docs/sources/REMOTEROCKETSHIP.md"
AREA_PATH = ROOT / "services/discovery/sources/AREA.md"
SOURCE_PATH = ROOT / "services/discovery/sources/remoterocketship.py"
POLICY_URLS = {
    "https://www.remoterocketship.com/terms/",
    "https://www.remoterocketship.com/developers/",
    "https://www.remoterocketship.com/openclaw/docs/",
}


@pytest.fixture(autouse=True)
def deny_real_sockets(monkeypatch):
    """The assessment suite is synthetic and must never contact a provider."""
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real network access is forbidden in this synthetic suite")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield
    assert attempts == [], "synthetic suite attempted a real socket connection"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_registered_provider_requires_explicit_sandbox_preview_without_credentials():
    assert "remoterocketship" in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    with pytest.raises(SourceError) as missing:
        source_adapter({"provider": "remoterocketship", "tenant": "default"})
    assert missing.value.code == "SOURCE_PREVIEW_NOT_ENABLED"

    with pytest.raises(SourceError) as credentials:
        source_adapter({
            "provider": "remoterocketship",
            "tenant": "default",
            "sandbox_preview": True,
            "api_key": "synthetic-secret",
        })
    assert credentials.value.code == "SOURCE_CREDENTIALS_UNSUPPORTED"

    adapter = source_adapter({
        "provider": "remoterocketship",
        "tenant": "default",
        "sandbox_preview": True,
    })
    capabilities = adapter.capabilities()
    assert capabilities.strategy is CollectionStrategy.MANUAL
    assert capabilities.features == frozenset({SourceCapability.DISCOVERY})
    assert not capabilities.supports(SourceCapability.JOB_DETAIL)
    assert not capabilities.supports(SourceCapability.APPLICATION_REDIRECT)
    for call in (lambda: adapter.fetch("123"), lambda: adapter.normalize({})):
        with pytest.raises(SourceError) as unsupported:
            call()
        assert unsupported.value.code == "SOURCE_UNSUPPORTED"


def test_module_exposes_only_fixed_sandbox_route_without_live_or_scraping_path():
    assert SANDBOX_URL == "https://www.remoterocketship.com/api/openclaw/sandbox/"
    assert module.SANDBOX_URL == SANDBOX_URL
    source = SOURCE_PATH.read_text(encoding="utf-8")
    assert "api/openclaw/jobs" not in source
    assert "beautifulsoup" not in source.casefold()
    assert "playwright" not in source.casefold()
    assert "selenium" not in source.casefold()
    assert "HTMLParser" not in source
    assert "authorization" not in source.casefold()


def test_deterministic_fixture_declares_preview_only_capabilities_and_terms_boundary():
    fixture = _load(FIXTURE_PATH)
    capabilities = {capability.value for capability in SourceCapability}

    assert fixture["fixture_only"] is True
    assert fixture["provider"] == "remoterocketship"
    assert fixture["registration"] == {
        "registered": True,
        "requires_explicit_sandbox_preview": True,
        "credentials_accepted": False,
        "collection_strategy": "MANUAL",
        "health_state": "SANDBOX_PREVIEW_ONLY",
    }
    assert set(fixture["capabilities"]) == capabilities
    assert fixture["capabilities"] == {
        "DISCOVERY": True,
        "JOB_DETAIL": False,
        "SALARY": False,
        "REMOTE_METADATA": False,
        "APPLICATION_REDIRECT": False,
        "DIRECT_APPLICATION": False,
        "APPLICATION_STATUS": False,
    }
    assert fixture["expected_errors"] == {
        "without_sandbox_preview": "SOURCE_PREVIEW_NOT_ENABLED",
        "with_credentials": "SOURCE_CREDENTIALS_UNSUPPORTED",
        "fetch": "SOURCE_UNSUPPORTED",
        "normalize": "SOURCE_UNSUPPORTED",
    }
    policy = fixture["policy"]
    assert policy["terms_url"] in POLICY_URLS
    assert policy["developer_docs_url"] in POLICY_URLS
    assert policy["api_docs_url"] in POLICY_URLS
    assert policy["sandbox_url"] == SANDBOX_URL
    assert policy["terms_last_updated"] == "July 28, 2026"
    assert policy["live_api_requires_active_paid_subscription"] is True
    assert policy["live_api_requires_personal_bearer_key"] is True
    assert policy["sandbox_is_fictional"] is True
    assert policy["sandbox_requires_key"] is False
    assert policy["scraping_prohibited"] is True
    assert policy["automated_browser_sessions_prohibited"] is True
    assert policy["request_bursts_mimicking_scraping_prohibited"] is True
    assert policy["max_response_cache_hours"] == 24
    assert policy["historical_archiving_prohibited"] is True
    assert policy["bulk_exports_prohibited"] is True
    assert policy["dataset_resale_prohibited"] is True
    assert policy["live_provider_calls_attempted"] is False
    assert policy["paid_features_enabled"] is False
    assert policy["live_scraping_adapter_implemented"] is False
    assert policy["circumvention_attempted"] is False

    adapter = source_adapter({
        "provider": "remoterocketship",
        "tenant": "default",
        "sandbox_preview": True,
    })
    declaration = adapter.capabilities()
    assert declaration.strategy.value == fixture["registration"]["collection_strategy"]
    for capability in SourceCapability:
        assert declaration.supports(capability) is fixture["capabilities"][capability.value]


def test_evidence_records_terms_boundary_and_not_run_live_validation():
    evidence = _load(EVIDENCE_PATH)
    fixture = _load(FIXTURE_PATH)
    policy = fixture["policy"]
    capabilities = {capability.value for capability in SourceCapability}

    assert evidence["requirement_id"] == "MJ-REQ-017.S06"
    assert evidence["parent_requirement"] == "MJ-REQ-017"
    assert evidence["issue"] == 307
    assert evidence["provider"] == "remoterocketship"
    assert evidence["result"] == "PARTIAL"
    assert evidence["adapter"] == {
        "registered": True,
        "provider_id": "remoterocketship",
        "requires_explicit_sandbox_preview": True,
        "credentials_accepted": False,
        "collection_strategy": "MANUAL",
        "health_state": "SANDBOX_PREVIEW_ONLY",
        "normalization_state": "NOT_IMPLEMENTED",
        "raw_provenance_state": "NOT_COLLECTED",
        "live_collection_enabled": False,
    }
    assert set(evidence["capabilities"]) == capabilities
    assert evidence["capabilities"] == fixture["capabilities"]

    findings = evidence["policy_findings"]
    for key in (
        "terms_url", "terms_last_updated", "developer_docs_url", "api_docs_url",
        "live_api_url", "live_api_requires_active_paid_subscription",
        "live_api_requires_personal_bearer_key", "sandbox_url", "sandbox_documented",
        "sandbox_is_fictional", "sandbox_requires_key", "sandbox_consumes_quota",
        "scraping_prohibited", "automated_browser_sessions_prohibited",
        "request_bursts_mimicking_scraping_prohibited", "max_response_cache_hours",
        "historical_archiving_prohibited", "bulk_exports_prohibited",
        "dataset_resale_prohibited", "scraping_purchase_voids_refund_rights",
        "live_provider_calls_attempted", "paid_features_enabled",
        "live_scraping_adapter_implemented", "circumvention_attempted",
    ):
        assert findings[key] == policy[key]
    assert "Scraping the Platform" in findings["prohibited_automation_text"]
    assert "active paid plan" in findings["paid_api_text"]
    assert "24 hours" in findings["retention_text"]

    check = evidence["bounded_live_check"]
    assert check["performed"] is False
    assert check["status"] == "NOT_RUN"
    assert check["live_provider_calls_made"] == 0
    assert check["job_endpoint_attempted"] is False
    assert check["paid_credentials_used"] is False
    assert check["circumvention_attempted"] is False
    assert "live provider calls" in check["reason"].lower()
    assert evidence["verification"]["live_source"].startswith("NOT_RUN")

    urls = {entry["url"] for entry in evidence["evidence"]}
    assert POLICY_URLS <= urls
    assert "https://github.com/M-TechLabs/MJobs/issues/307" in urls
    assert all(entry["finding"].strip() for entry in evidence["evidence"])
    criteria = {entry["criterion"]: entry["status"] for entry in evidence["criteria"]}
    assert len(criteria) == 5
    assert criteria["Declare exact capabilities supported rather than implying unsupported behavior."] == "PASS"
    assert criteria["Add deterministic fixtures/contract tests."] == "PASS"
    assert criteria["Perform bounded live read-only validation where appropriate and safe."] == "NOT_RUN"
    assert criteria["Record limitations and last-tested evidence."] == "PASS"
    assert criteria["Never add anti-bot/access-control circumvention to make the integration appear supported."] == "PASS"
    assert evidence["limitations"]


def test_document_and_area_record_capabilities_terms_and_reevaluation_condition():
    document = " ".join(DOC_PATH.read_text(encoding="utf-8").split())
    area = AREA_PATH.read_text(encoding="utf-8")

    assert "PARTIAL" in document
    assert "explicit fictional sandbox preview only" in document
    assert "July 28, 2026" in document
    assert "Scraping the Platform" in document
    assert "automated browser sessions" in document
    assert "request bursts" in document
    assert "active paid plan" in document
    assert "24 hours" in document
    assert "Historical archiving" in document
    assert "bulk exports" in document
    assert "resale" in document
    assert "SOURCE_CREDENTIALS_UNSUPPORTED" in document
    assert "SOURCE_PREVIEW_NOT_ENABLED" in document
    assert "docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json" in document
    assert "tests/fixtures/remoterocketship_source_assessment.json" in document
    assert "tests/unit/test_remoterocketship_source_evaluation.py" in document
    assert "NOT_RUN" in document
    assert "Re-evaluate only after" in document
    assert "Do not add scraping" in document

    assert "Remote Rocketship sandbox preview and terms boundary — MJ-REQ-017.S06" in area
    assert "tests/fixtures/remoterocketship_source_assessment.json" in area
    assert "tests/unit/test_remoterocketship_source_evaluation.py" in area
    assert "docs/sources/REMOTEROCKETSHIP.md" in area
