"""Synthetic public endpoint contracts for Ashby and SmartRecruiters (#71)."""
import httpx
import pytest
import json

from services.ats_detection.board_links import (
    ashby_board_tenants, smartrecruiters_board_tenants,
)
from services.company_discovery.ats_enrollment import _endpoint
from services.company_discovery.monitoring import _validate_board_api_payload
from services.discovery.sources.ashby import Ashby
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from services.discovery.sources.smartrecruiters import SmartRecruiters


def test_public_endpoint_contracts_and_tenant_evidence():
    assert _endpoint("Acme", "ashby") == (
        "https://api.ashbyhq.com/posting-api/job-board/acme")
    assert _endpoint("Acme", "smartrecruiters") == (
        "https://api.smartrecruiters.com/v1/companies/acme/postings")
    assert {"ashby", "smartrecruiters"}.issubset(
        DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    assert ashby_board_tenants(
        "https://acme.example/careers",
        '<a href="https://jobs.ashbyhq.com/Acme">Jobs</a>') == {"acme"}
    assert smartrecruiters_board_tenants(
        "https://acme.example/careers",
        '<a href="https://jobs.smartrecruiters.com/Acme/123-job">Jobs</a>') == {"acme"}
    assert ashby_board_tenants(
        "https://acme.example/careers",
        '<a href="https://jobs.ashbyhq.com.evil.test/acme">Jobs</a>') == set()
    assert smartrecruiters_board_tenants(
        "https://acme.example/careers",
        '<a href="http://jobs.smartrecruiters.com/acme/123-job">Jobs</a>') == set()


def test_ashby_collects_only_listed_jobs_from_public_get():
    calls = []
    payload = {
        "apiVersion": "1",
        "jobs": [
            {"title": "Platform Engineer", "location": "Remote", "isListed": True,
             "descriptionPlain": "Build reliable systems.",
             "jobUrl": "https://jobs.ashbyhq.com/acme/platform-engineer",
             "applyUrl": "https://jobs.ashbyhq.com/acme/platform-engineer/application"},
            {"title": "Private draft", "location": "Remote", "isListed": False,
             "jobUrl": "https://jobs.ashbyhq.com/acme/private-draft",
             "applyUrl": "https://jobs.ashbyhq.com/acme/private-draft/application"},
        ],
    }

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload)

    adapter = Ashby("Acme", transport=httpx.MockTransport(respond))
    batch = adapter.search()
    normalized = adapter.normalize(batch.items[0].raw)
    assert len(batch.items) == 1
    assert batch.complete_inventory is True
    assert batch.source_company.identity_parts == ("ashby", "acme")
    assert normalized["requisition"] == "platform-engineer"
    assert normalized["attributes"]["provider"] == "ashby"
    assert normalized["application_url"] == (
        "https://jobs.ashbyhq.com/acme/platform-engineer/application")
    assert len(calls) == 1 and calls[0].method == "GET"
    assert str(calls[0].url) == "https://api.ashbyhq.com/posting-api/job-board/acme"


def test_ashby_accepts_published_root_level_job_and_apply_url_shape():
    raw = {"title": "Product Manager", "location": "Houston, TX", "isListed": True,
           "descriptionHtml": "<p>Join our team</p>",
           "jobUrl": "https://jobs.ashbyhq.com/example_job",
           "applyUrl": "https://jobs.ashbyhq.com/example/apply"}
    normalized = Ashby("acme").normalize(raw)
    assert normalized["requisition"] == "example_job"
    assert normalized["application_url"] == "https://jobs.ashbyhq.com/example/apply"


@pytest.mark.parametrize("change", [
    {"jobUrl": "https://jobs.ashbyhq.com/other/platform-engineer"},
    {"applyUrl": "https://jobs.ashbyhq.com.evil.test/acme/platform-engineer"},
    {"applyUrl": "https://jobs.ashbyhq.com/other/platform-engineer/apply"},
    {"applyUrl": "https://jobs.ashbyhq.com/acme/another-job/application"},
    {"isListed": "true"},
])
def test_ashby_rejects_invalid_tenant_urls_or_listing_state(change):
    raw = {"title": "Platform Engineer", "location": "Remote", "isListed": True,
           "jobUrl": "https://jobs.ashbyhq.com/acme/platform-engineer",
           "applyUrl": "https://jobs.ashbyhq.com/acme/platform-engineer/application",
           **change}
    with pytest.raises(SourceError):
        Ashby("acme").normalize(raw)


def test_smartrecruiters_pages_public_list_and_reads_matching_detail():
    calls = []
    summary = {"id": "12345", "name": "Platform Engineer",
               "company": {"identifier": "acme", "name": "Acme"}}
    detail = {
        **summary, "releasedDate": "2026-12-01T10:00:00Z",
        "applyUrl": "https://jobs.smartrecruiters.com/acme/12345-platform-engineer",
        "location": {"city": "Chicago", "region": "IL", "country": "US"},
        "jobAd": {"sections": {"jobDescription": {"text": "Build reliable systems."}}},
    }

    def respond(request):
        calls.append(request)
        if request.url.path.endswith("/postings/12345"):
            return httpx.Response(200, json=detail)
        return httpx.Response(200, json={"limit": 50, "offset": 0,
                                         "totalFound": 1, "content": [summary]})

    adapter = SmartRecruiters("Acme", transport=httpx.MockTransport(respond))
    batch = adapter.search()
    normalized = adapter.normalize(batch.items[0].raw)
    assert batch.complete_inventory is True
    assert batch.source_company.identity_parts == ("smartrecruiters", "acme")
    assert normalized["requisition"] == "12345"
    assert normalized["title"] == "Platform Engineer"
    assert "Build reliable systems." in normalized["description"]
    assert normalized["attributes"]["provider"] == "smartrecruiters"
    assert normalized["application_url"].startswith("https://jobs.smartrecruiters.com/acme/")
    assert [request.method for request in calls] == ["GET", "GET"]
    assert calls[0].url.params["limit"] == "50"
    assert calls[1].url.path.endswith("/postings/12345")


def test_smartrecruiters_refuses_cross_tenant_detail_identity():
    adapter = SmartRecruiters("acme")
    raw = {"id": "12345", "name": "Platform Engineer",
           "company": {"identifier": "other"}, "location": {}, "jobAd": {"sections": {}}}
    with pytest.raises(SourceError, match="COMPANY_ATS_JOB_TENANT_MISMATCH"):
        adapter.normalize(raw)


def test_smartrecruiters_accepts_its_documented_public_apply_host():
    adapter = SmartRecruiters("acme")
    raw = {"id": "12345", "name": "Platform Engineer",
           "company": {"identifier": "acme"},
           "applyUrl": "https://www.smartrecruiters.com/acme/12345-platform-engineer",
           "location": {}, "jobAd": {"sections": {}}}
    assert adapter.normalize(raw)["application_url"] == (
        "https://jobs.smartrecruiters.com/acme/12345-platform-engineer")


@pytest.mark.parametrize("provider,payload", [
    ("ashby", {"apiVersion": "1", "jobs": [{
        "title": "Engineer", "isListed": True,
        "jobUrl": "https://jobs.ashbyhq.com/acme/engineer",
        "applyUrl": "https://jobs.ashbyhq.com/acme/engineer/application",
    }]}),
    ("smartrecruiters", {"limit": 50, "offset": 0, "totalFound": 1, "content": [{
        "id": "12345", "name": "Engineer", "company": {"identifier": "acme"},
    }]}),
])
def test_monitoring_accepts_provider_native_public_inventory_shape(provider, payload):
    response = type("Response", (), {"text": json.dumps(payload)})()
    _validate_board_api_payload(response, {"provider": provider, "tenant": "acme"})
