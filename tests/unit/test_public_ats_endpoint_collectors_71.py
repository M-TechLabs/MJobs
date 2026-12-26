"""Synthetic public endpoint contracts for the recorded MJ-REQ-070 provider scope."""
import json
from pathlib import Path
import tempfile

import httpx
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.ats_detection.board_links import smartrecruiters_board_tenants
from services.company_discovery.ats_enrollment import _endpoint
from services.company_discovery.ats_provider_contracts import (
    PUBLIC_ATS_PROVIDER_REGISTRY,
    public_ats_provider_contract,
)
from services.company_discovery.monitoring import (
    _board_endpoint,
    _board_tenant,
    _validate_board_api_payload,
)
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.quality import record_observation, source_quality
from services.company_discovery.source_failure import FIRST_PARTY_PROVIDERS
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from services.discovery.sources.smartrecruiters import SmartRecruiters
from tests.integration.test_spine import PROFILE


RECORDED_ENDPOINTS = {
    "greenhouse": (
        "AcMe", "https://boards-api.greenhouse.io/v1/boards/acme/jobs"),
    "lever": (
        "GLOBAL:AcMe", "https://api.lever.co/v0/postings/acme"),
    "recruitee": (
        "AcMe", "https://acme.recruitee.com/api/offers"),
    "workable": (
        "AcMe", "https://apply.workable.com/api/v1/widget/accounts/acme"),
    "smartrecruiters": (
        "AcMe", "https://api.smartrecruiters.com/v1/companies/acme/postings"),
}


def _summary(identifier="12345", *, tenant="acme", name="Platform Engineer"):
    return {"id": identifier, "name": name,
            "company": {"identifier": tenant, "name": tenant.title()}}


def _detail(identifier="12345", *, tenant="acme", name="Platform Engineer"):
    return {
        **_summary(identifier, tenant=tenant, name=name),
        "releasedDate": "2026-12-01T10:00:00Z",
        "applyUrl": f"https://jobs.smartrecruiters.com/{tenant}/{identifier}-platform-engineer",
        "location": {"city": "Chicago", "region": "IL", "country": "US"},
        "jobAd": {"sections": {"jobDescription": {"text": "Build reliable systems."}}},
    }


def _list_response(rows, *, total=None, offset=0, limit=50):
    return httpx.Response(200, json={
        "limit": limit, "offset": offset,
        "totalFound": len(rows) if total is None else total,
        "content": rows,
    })


def test_public_endpoint_contracts_and_tenant_evidence():
    assert _endpoint("Acme", "smartrecruiters") == (
        "https://api.smartrecruiters.com/v1/companies/acme/postings")
    contract = public_ats_provider_contract("smartrecruiters")
    assert contract is not None
    assert contract.tenant_candidates("https://acme.example/careers", (
        '<a href="https://jobs.smartrecruiters.com/Acme/123-job">Jobs</a>')) == ("acme",)
    assert contract.build_endpoint("AcMe", DEFAULT_SOURCE_ADAPTER_REGISTRY) == (
        "https://api.smartrecruiters.com/v1/companies/acme/postings")
    assert _board_tenant("smartrecruiters", "AcMe") == "acme"
    assert _board_endpoint("smartrecruiters", "AcMe") == (
        "https://api.smartrecruiters.com/v1/companies/acme/postings")
    assert set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts) == set(RECORDED_ENDPOINTS)
    assert FIRST_PARTY_PROVIDERS == set(RECORDED_ENDPOINTS)
    assert {"smartrecruiters"}.issubset(
        DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    assert "ashby" not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    assert smartrecruiters_board_tenants(
        "https://acme.example/careers",
        '<a href="https://jobs.smartrecruiters.com/Acme/123-job">Jobs</a>') == {"acme"}
    assert smartrecruiters_board_tenants(
        "https://acme.example/careers",
        '<script src="https://jobs.smartrecruiters.com/acme/123-job"></script>') == {"acme"}


@pytest.mark.parametrize("html", [
    '<a href="http://jobs.smartrecruiters.com/acme/123-job">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com.evil.example/acme/123-job">Jobs</a>',
    '<a href="https://other.smartrecruiters.com/acme/123-job">Jobs</a>',
    '<a href="https://user:pass@jobs.smartrecruiters.com/acme/123-job">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com:8443/acme/123-job">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com/acme/123-job?utm_source=x">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com/acme/123-job#frag">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com/acme/../other/123-job">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com/acme//123-job">Jobs</a>',
    '<a href="https://jobs.smartrecruiters.com/">Jobs</a>',
])
def test_smartrecruiters_board_tenants_refuse_noncanonical_evidence(html):
    assert smartrecruiters_board_tenants(
        "https://acme.example/careers", html) == set()


@pytest.mark.parametrize("tenant", ["", "../escape", " bad ", "a.b"])
def test_smartrecruiters_rejects_invalid_tenant_identifiers(tenant):
    with pytest.raises(ValueError, match="SOURCE_INVALID_TENANT"):
        SmartRecruiters(tenant)
    with pytest.raises(PublicFetchError, match="COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
        _endpoint(tenant, "smartrecruiters")


def test_smartrecruiters_pages_public_list_and_reads_matching_detail():
    calls = []
    summary = _summary()
    detail = _detail()

    def respond(request):
        calls.append(request)
        if request.url.path.endswith("/postings/12345"):
            return httpx.Response(200, json=detail)
        return _list_response([summary])

    adapter = SmartRecruiters("Acme", transport=httpx.MockTransport(respond))
    batch = adapter.search()
    normalized = adapter.normalize(batch.items[0].raw)
    assert batch.complete_inventory is True
    assert batch.source_company.identity_parts == ("smartrecruiters", "acme")
    assert batch.endpoint == _endpoint("acme", "smartrecruiters")
    assert normalized["requisition"] == "12345"
    assert normalized["title"] == "Platform Engineer"
    assert "Build reliable systems." in normalized["description"]
    assert normalized["attributes"]["provider"] == "smartrecruiters"
    assert normalized["attributes"]["tenant"] == "acme"
    assert normalized["application_url"].startswith("https://jobs.smartrecruiters.com/acme/")
    assert normalized["attributes"]["application_url_status"] == "PROVIDER_SUPPLIED"
    assert [request.method for request in calls] == ["GET", "GET"]
    assert calls[0].url.params["limit"] == "50"
    assert calls[1].url.path.endswith("/postings/12345")


def test_smartrecruiters_search_paginates_and_reads_each_detail():
    calls = []
    details = {"1001": _detail("1001", name="First"),
               "1002": _detail("1002", name="Second")}

    def respond(request):
        calls.append(request)
        if request.url.path.endswith("/postings"):
            offset = int(request.url.params["offset"])
            identifier = "1001" if offset == 0 else "1002"
            return _list_response(
                [_summary(identifier, name=details[identifier]["name"])],
                total=2, offset=offset)
        identifier = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=details[identifier])

    batch = SmartRecruiters("acme", transport=httpx.MockTransport(respond)).search()
    assert [item.raw["id"] for item in batch.items] == ["1001", "1002"]
    assert [request.url.params.get("offset") for request in calls
            if request.url.path.endswith("/postings")] == ["0", "1"]
    assert [request.url.path.rsplit("/", 1)[-1] for request in calls
            if not request.url.path.endswith("/postings")] == ["1001", "1002"]


def test_smartrecruiters_search_refuses_malformed_bounds_duplicates_and_mismatch():
    def code_for(handler):
        adapter = SmartRecruiters("acme", transport=httpx.MockTransport(handler))
        with pytest.raises(SourceError) as raised:
            adapter.search()
        return raised.value.code

    assert code_for(lambda request: _list_response([_summary()], total=51)) == (
        "SOURCE_JOB_LIMIT")
    assert code_for(lambda request: httpx.Response(200, json={
        "limit": 50, "offset": 0, "totalFound": True, "content": []})) == (
        "SOURCE_INVALID_FORMAT")
    assert code_for(lambda request: httpx.Response(200, json={
        "limit": 50, "offset": 0, "totalFound": 0, "content": "bad"})) == (
        "SOURCE_INVALID_FORMAT")
    assert code_for(lambda request: httpx.Response(200, json={
        "limit": 50, "offset": 1, "totalFound": 0, "content": []})) == (
        "SOURCE_INVALID_FORMAT")
    assert code_for(lambda request: _list_response([], total=1)) == (
        "SOURCE_INVALID_FORMAT")
    assert code_for(lambda request: httpx.Response(200, json={
        "limit": 50, "offset": 0, "totalFound": 1,
        "content": [{"id": 12345, "name": "Engineer"}]})) == "SOURCE_INVALID_JOB"
    assert code_for(lambda request: _list_response([_summary()])) == (
        "SOURCE_JOB_ID_MISMATCH")

    def changed_total(request):
        if request.url.path.endswith("/postings"):
            offset = int(request.url.params["offset"])
            identifier = "1001" if offset == 0 else "1002"
            return _list_response([_summary(identifier)],
                                  total=2 if offset == 0 else 1, offset=offset)
        return httpx.Response(200, json=_detail(request.url.path.rsplit("/", 1)[-1]))

    assert code_for(changed_total) == "SOURCE_INVENTORY_CHANGED"

    def duplicate(request):
        if request.url.path.endswith("/postings"):
            return _list_response([_summary("1001"), _summary("1001")])
        return httpx.Response(200, json=_detail("1001"))

    assert code_for(duplicate) == "SOURCE_DUPLICATE_JOB_ID"

    def cross_tenant_detail(request):
        if request.url.path.endswith("/postings"):
            return _list_response([_summary("1001")])
        return httpx.Response(200, json=_detail("1001", tenant="other"))

    assert code_for(cross_tenant_detail) == "COMPANY_ATS_JOB_TENANT_MISMATCH"

    def malformed_detail(request):
        if request.url.path.endswith("/postings"):
            return _list_response([_summary("1001")])
        return httpx.Response(200, json={**_detail("1001"), "location": ["bad"]})

    assert code_for(malformed_detail) == "SOURCE_INVALID_JOB_LOCATION"


def test_smartrecruiters_refuses_cross_tenant_detail_identity():
    adapter = SmartRecruiters("acme")
    raw = {"id": "12345", "name": "Platform Engineer",
           "company": {"identifier": "other"}, "location": {}, "jobAd": {"sections": {}}}
    with pytest.raises(SourceError, match="COMPANY_ATS_JOB_TENANT_MISMATCH"):
        adapter.normalize(raw)


def test_smartrecruiters_refuses_malformed_job_fields():
    adapter = SmartRecruiters("acme")
    base = {"id": "12345", "name": "Platform Engineer",
            "company": {"identifier": "acme"}, "location": {}, "jobAd": {"sections": {}}}
    for raw, code in (
        ({**base, "id": 12345}, "SOURCE_INVALID_JOB"),
        ({**base, "location": ["bad"]}, "SOURCE_INVALID_JOB_LOCATION"),
        ({**base, "jobAd": {"sections": ["bad"]}}, "SOURCE_INVALID_JOB"),
    ):
        with pytest.raises(SourceError, match=code):
            adapter.normalize(raw)


def test_smartrecruiters_accepts_its_documented_public_apply_host():
    adapter = SmartRecruiters("acme")
    raw = {"id": "12345", "name": "Platform Engineer",
           "company": {"identifier": "acme"},
           "applyUrl": "https://www.smartrecruiters.com/acme/12345-platform-engineer",
           "location": {}, "jobAd": {"sections": {}}}
    assert adapter.normalize(raw)["application_url"] == (
        "https://jobs.smartrecruiters.com/acme/12345-platform-engineer")


def test_smartrecruiters_sanitizes_cross_tenant_apply_url_and_uses_canonical_fallback():
    adapter = SmartRecruiters("acme")
    base = {"id": "12345", "name": "Platform Engineer",
            "company": {"identifier": "acme"}, "location": {}, "jobAd": {"sections": {}}}
    normalized = adapter.normalize({
        **base,
        "applyUrl": "https://jobs.smartrecruiters.com/other/12345-platform-engineer",
    })
    assert normalized["application_url"] == ""
    assert normalized["attributes"]["application_url_status"] == "UNAVAILABLE"
    fallback = adapter.normalize(base)
    assert fallback["application_url"] == (
        "https://jobs.smartrecruiters.com/acme/12345")
    assert fallback["attributes"]["application_url_status"] == "PROVIDER_SUPPLIED"


@pytest.mark.parametrize("provider,tenant,expected", [
    (provider, tenant, endpoint)
    for provider, (tenant, endpoint) in RECORDED_ENDPOINTS.items()
])
def test_recorded_provider_quality_endpoint_uses_tenant_contract(
        provider, tenant, expected):
    with tempfile.TemporaryDirectory() as temporary_directory:
        store = Store(
            f"sqlite:///{(Path(temporary_directory) / 'quality.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        try:
            source_id = configure_source(store, tenant, provider=provider)
            with store.engine.begin() as connection:
                record_observation(
                    connection, configured_source_id=source_id,
                    succeeded=True, available=True)
            with store.engine.connect() as connection:
                observation_endpoint = connection.execute(
                    select(m.source_quality_observations.c.source_endpoint)
                    .where(m.source_quality_observations.c.configured_source_id == source_id)
                ).scalar_one()
                quality = source_quality(connection, configured_source_id=source_id)
            assert observation_endpoint == expected
            assert quality["source_endpoint"] == expected
            assert quality["window"]["observation_count"] == 1
        finally:
            store.engine.dispose()


@pytest.mark.parametrize("provider,payload", [
    ("greenhouse", {"jobs": [{
        "id": 101, "title": "Engineer", "content": "Role",
        "location": {"name": "Remote"},
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/101",
    }]}),
    ("lever", [{
        "id": "00000000-0000-0000-0000-000000000101",
        "text": "Engineer", "description": "Role",
        "categories": {"location": "Remote"},
        "hostedUrl": "https://jobs.lever.co/acme/00000000-0000-0000-0000-000000000101",
        "applyUrl": (
            "https://jobs.lever.co/acme/00000000-0000-0000-0000-000000000101/apply"),
    }]),
    ("workable", {"name": "Acme", "jobs": [{
        "title": "Engineer", "shortcode": "ABC123", "description": "Role",
        "location": "Remote", "url": "https://apply.workable.com/j/ABC123",
    }]}),
    ("recruitee", {"offers": [{
        "id": 101, "slug": "platform-engineer", "status": "published",
        "title": "Engineer", "description": "Role", "company_name": "Acme",
        "location": "Remote",
        "careers_url": "https://acme.recruitee.com/o/platform-engineer",
    }]}),
    ("smartrecruiters", {"limit": 50, "offset": 0, "totalFound": 1,
                         "content": [_summary()]}),
])
def test_monitoring_accepts_recorded_provider_inventory_shapes(provider, payload):
    response = type("Response", (), {"text": json.dumps(payload)})()
    tenant = "global:acme" if provider == "lever" else "acme"
    _validate_board_api_payload(response, {"provider": provider, "tenant": tenant})


@pytest.mark.parametrize("provider,payload", [
    ("greenhouse", {"jobs": [{
        "id": 101, "title": "Engineer", "content": "Role",
        "location": {"name": "Remote"},
        "absolute_url": "https://job-boards.greenhouse.io/other/jobs/101",
    }]}),
    ("lever", [{
        "id": "00000000-0000-0000-0000-000000000101",
        "text": "Engineer", "description": "Role",
        "categories": {"location": "Remote"},
        "hostedUrl": "https://jobs.lever.co/other/00000000-0000-0000-0000-000000000101",
    }]),
    ("workable", {"name": "Acme", "jobs": [{
        "title": "Engineer", "shortcode": "ABC123", "description": "Role",
        "location": "Remote",
        "url": "https://apply.workable.com/other/j/ABC123",
    }]}),
    ("recruitee", {"offers": [{
        "id": 101, "slug": "platform-engineer", "status": "published",
        "title": "Engineer", "description": "Role", "company_name": "Acme",
        "location": "Remote",
        "careers_url": "https://other.recruitee.com/o/platform-engineer",
    }]}),
    ("smartrecruiters", {"limit": 50, "offset": 0, "totalFound": 1,
                         "content": [_summary(tenant="other")]}),
])
def test_monitoring_rejects_cross_tenant_recorded_provider_inventory(
        provider, payload):
    response = type("Response", (), {"text": json.dumps(payload)})()
    tenant = "global:acme" if provider == "lever" else "acme"
    with pytest.raises(PublicFetchError, match="MONITOR_ATS_TENANT_CHANGED"):
        _validate_board_api_payload(
            response, {"provider": provider, "tenant": tenant})


@pytest.mark.parametrize("payload,code", [
    ("not-json", "MONITOR_ATS_PARSER_CHANGED"),
    ({"limit": 50, "offset": 0, "totalFound": 1, "content": "bad"},
     "MONITOR_ATS_PARSER_CHANGED"),
    ({"limit": 50, "offset": 0, "totalFound": 1,
      "content": [_summary(tenant="other")]}, "MONITOR_ATS_TENANT_CHANGED"),
    ({"limit": 50, "offset": 0, "totalFound": 2,
      "content": [_summary(), _summary()]}, "MONITOR_ATS_PARSER_CHANGED"),
])
def test_monitoring_rejects_malformed_or_cross_tenant_smartrecruiters_inventory(
        payload, code):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    response = type("Response", (), {"text": text})()
    with pytest.raises(PublicFetchError, match=code):
        _validate_board_api_payload(
            response, {"provider": "smartrecruiters", "tenant": "acme"})


def test_collect_source_persists_smartrecruiters_inventory_and_endpoint_quality():
    payload = _detail()
    with tempfile.TemporaryDirectory() as temporary_directory:
        store = Store(
            f"sqlite:///{(Path(temporary_directory) / 'smartrecruiters.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(PROFILE)
        try:
            for invalid in ("", "../escape", " bad "):
                with pytest.raises(ValueError, match="SOURCE_INVALID_TENANT"):
                    configure_source(store, invalid, provider="smartrecruiters")
            source_id = configure_source(store, "AcMe", provider="smartrecruiters")

            def respond(request):
                if request.url.path.endswith("/postings"):
                    return _list_response([_summary(payload["id"])])
                return httpx.Response(200, json=payload)

            result = collect_source(
                store, source_id, "fixture",
                transport=httpx.MockTransport(respond),
                refresh_matches=False)
            assert result["jobs_seen"] == 1
            assert result["rejected"] == 0
            with store.engine.connect() as connection:
                candidates = list(connection.execute(
                    select(m.posting_value_candidates.c.normalized)
                    .join(m.company_sources, m.company_sources.c.id ==
                          m.posting_value_candidates.c.company_source_id)
                    .where(m.company_sources.c.collector_source_id == source_id)
                ).scalars())
                company_sources = connection.execute(
                    select(m.company_sources).where(
                        m.company_sources.c.collector_source_id == source_id)).mappings().all()
                observation_endpoint = connection.execute(
                    select(m.source_quality_observations.c.source_endpoint)
                    .where(m.source_quality_observations.c.configured_source_id == source_id)
                ).scalar_one()
                quality = source_quality(connection, configured_source_id=source_id)
            assert len(candidates) == 1
            assert candidates[0]["attributes"]["provider"] == "smartrecruiters"
            assert candidates[0]["attributes"]["tenant"] == "acme"
            assert candidates[0]["title"] == "Platform Engineer"
            assert len(company_sources) == 1
            assert company_sources[0]["collection_strategy"] == "API"
            assert company_sources[0]["provider"] == "smartrecruiters"
            assert company_sources[0]["tenant"] == "acme"
            assert company_sources[0]["endpoint"] == (
                "https://api.smartrecruiters.com/v1/companies/acme/postings")
            assert observation_endpoint == (
                "https://api.smartrecruiters.com/v1/companies/acme/postings")
            assert quality["source_endpoint"] == observation_endpoint
        finally:
            store.engine.dispose()
