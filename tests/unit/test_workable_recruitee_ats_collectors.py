"""Synthetic endpoint, precedence and normalization tests for Workable/Recruitee."""
import copy
import json
from pathlib import Path
import tempfile

import httpx
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.ats_detection.board_links import (
    recruitee_board_tenants, workable_board_tenants,
)
from services.ai.prompt_provenance import capture_parser, resolve_provenance
from services.ats_detection.detector import detect_ats
from services.company_discovery.ats_enrollment import _endpoint
from services.company_discovery.ats_provider_contracts import (
    public_ats_provider_contract,
)
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.flywheel import (
    _career_feed_candidates, _public_ats_api_preferred,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.recruitee import Recruitee, endpoint as recruitee_endpoint
from services.discovery.sources.workable import Workable, endpoint as workable_endpoint
from services.discovery.sources.workable import _salary_number as workable_salary_number
from services.discovery.sources.recruitee import _salary_number as recruitee_salary_number
from tests.integration.test_spine import PROFILE


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ats_endpoints"


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_board_links_extract_exact_workable_and_recruitee_tenants():
    assert workable_board_tenants(
        "https://careers.acme.example/jobs",
        '<a href="https://apply.workable.com/Acme/">Jobs</a>'
        '<script src="https://jobs.workable.com/acme/widget.js"></script>',
    ) == {"acme"}
    assert recruitee_board_tenants(
        "https://careers.acme.example/jobs",
        '<a href="https://Acme.recruitee.com/o/platform-engineer">Jobs</a>',
    ) == {"acme"}
    assert workable_board_tenants(
        "https://careers.acme.example/jobs",
        '<a href="https://apply.workable.com/acme/j/ABC123/apply">Apply</a>',
    ) == {"acme"}
    assert recruitee_board_tenants(
        "https://careers.acme.example/jobs",
        '<a href="https://acme.recruitee.com/o/platform-engineer/c/new">Apply</a>',
    ) == {"acme"}

    for html in (
        '<a href="https://apply.workable.com/www">Jobs</a>',
        '<a href="https://apply.workable.com/bad!">Jobs</a>',
    ):
        with pytest.raises(ValueError):
            workable_board_tenants("https://careers.acme.example/jobs", html)
    for html in (
        '<a href="https://apply.workable.com/acme/extra">Jobs</a>',
        '<a href="https://acme.workable.com.evil.example/">Jobs</a>',
        '<a href="http://apply.workable.com/acme">Jobs</a>',
    ):
        assert workable_board_tenants("https://careers.acme.example/jobs", html) == set()

    assert recruitee_board_tenants(
        "https://careers.acme.example/jobs",
        '<a href="https://acme.recruitee.com/other/path">Jobs</a>'
        '<a href="https://acme.recruitee.com.evil.example/">Jobs</a>'
        '<a href="http://acme.recruitee.com/">Jobs</a>',
    ) == set()
    with pytest.raises(ValueError):
        recruitee_board_tenants(
            "https://careers.acme.example/jobs",
            '<a href="https://www.recruitee.com/">Jobs</a>')


def test_endpoint_builders_and_tenant_validation():
    assert workable_endpoint("AcMe") == (
        "https://apply.workable.com/api/v1/widget/accounts/acme")
    assert recruitee_endpoint("AcMe") == (
        "https://acme.recruitee.com/api/offers")
    assert _endpoint("AcMe", "workable") == workable_endpoint("acme")
    assert _endpoint("AcMe", "recruitee") == recruitee_endpoint("acme")
    assert recruitee_endpoint("acme") == "https://acme.recruitee.com/api/offers"
    for provider, invalid in (("workable", ""), ("workable", "../x"),
                              ("workable", "www"), ("recruitee", ""),
                              ("recruitee", "a.b"), ("recruitee", "www")):
        with pytest.raises(PublicFetchError):
            _endpoint(invalid, provider)


@pytest.mark.parametrize("salary_number", [
    workable_salary_number, recruitee_salary_number,
])
def test_salary_number_handles_huge_json_integers_and_strings_without_overflow(
        salary_number):
    assert salary_number(10 ** 10000) is None
    assert salary_number("9" * 10000) is None
    assert salary_number(70000) == 70000
    assert salary_number("70000") == 70000.0


def test_workable_and_recruitee_normalize_ignore_oversized_salary_ints():
    workable = _fixture("workable/account.json")["jobs"][0]
    workable["salary"] = {"min": 10 ** 10000, "max": 10 ** 10000, "currency": "GBP"}
    assert Workable("acme").normalize(workable)["attributes"]["salary_min"] is None
    recruitee = _fixture("recruitee/offers.json")["offers"][0]
    recruitee["salary"] = {"min": 10 ** 10000, "max": 10 ** 10000, "currency": "GBP"}
    assert Recruitee("acme").normalize(recruitee)["attributes"]["salary_min"] is None


def test_provenance_covers_workable_and_recruitee_parser_definitions():
    for adapter in (Workable("acme"), Recruitee("acme")):
        snapshot = capture_parser(adapter)
        provider_module = type(adapter).__module__
        resolved = resolve_provenance(snapshot)
        assert resolved["definitions"][0]["entrypoint"] == (
            provider_module + "." + type(adapter).__name__ + ".normalize")
        helper_modules = [helper["module"] for helper in resolved["helpers"]]
        assert helper_modules[:2] == [
            provider_module, "services.discovery.sources.greenhouse"]
        assert "services.discovery.search_semantics" in helper_modules
        assert "PRIVATE" not in json.dumps(resolved)


@pytest.mark.parametrize("provider,tenant,fixture_name,raw_key", [
    ("workable", "acme", "workable/account.json", "jobs"),
    ("recruitee", "acme", "recruitee/offers.json", "offers"),
])
def test_collectors_search_and_normalize_synthetic_public_feeds(
        provider, tenant, fixture_name, raw_key):
    payload = _fixture(fixture_name)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    adapter = (Workable(tenant) if provider == "workable" else Recruitee(tenant))
    adapter.transport = httpx.MockTransport(respond)
    batch = adapter.search()
    assert batch.complete_inventory is True
    assert batch.source_company.identity_parts == (provider, tenant)
    assert batch.source_company.name == "Acme Systems"
    assert len(batch.items) == 1
    assert requests and all(r.method == "GET" for r in requests)
    if provider == "workable":
        assert requests[0].url.params.get("details") == "true"
        assert str(requests[0].url.copy_with(params=None)) == (
            "https://apply.workable.com/api/v1/widget/accounts/acme")
    else:
        assert str(requests[0].url) == "https://acme.recruitee.com/api/offers/"
    normalized = adapter.normalize(batch.items[0].raw)
    assert normalized["requisition"] == (
        "abc123" if provider == "workable" else "platform-engineer")
    assert normalized["title"] == "Platform Engineer"
    assert "Build Python systems." in normalized["description"]
    assert "<p>" not in normalized["description"]
    assert "privateAttack" not in normalized["description"]
    assert normalized["remote_type"] == "REMOTE"
    assert normalized["location"]
    assert normalized["attributes"]["provider"] == provider
    assert normalized["attributes"]["tenant"] == tenant
    assert normalized["attributes"]["employment_type"] == "FULL_TIME"
    assert normalized["attributes"]["salary_min"] == 70000
    assert normalized["attributes"]["salary_max"] == 90000
    assert normalized["attributes"]["salary_period"] == "YEAR"
    assert normalized["attributes"]["salary_currency"] == "GBP"
    assert normalized["attributes"]["reported_posted_at"] == "2026-10-20T12:00:00+00:00"
    assert normalized["attributes"]["application_url_status"] == "PROVIDER_SUPPLIED"
    assert normalized["application_url"] == (
        "https://apply.workable.com/acme/j/abc123"
        if provider == "workable"
        else "https://acme.recruitee.com/o/platform-engineer")


def test_workable_collector_rejects_malformed_cross_tenant_and_duplicates():
    payload = _fixture("workable/account.json")
    row = payload["jobs"][0]
    adapter = Workable("acme")
    for malformed in (
        {**row, "title": ""},
        {**row, "shortcode": "x"},
        {**row, "telecommuting": "yes"},
        {**row, "url": "https://attacker.example/j/ABC123"},
        {**row, "url": "https://apply.workable.com/other/j/ABC123"},
        {**row, "application_url": "https://apply.workable.com/j/OTHER1/apply"},
    ):
        with pytest.raises(SourceError):
            adapter.normalize(malformed)

    duplicate = copy.deepcopy(payload)
    duplicate["jobs"].append(copy.deepcopy(row))
    adapter.transport = httpx.MockTransport(lambda request: httpx.Response(200, json=duplicate))
    with pytest.raises(SourceError, match="SOURCE_DUPLICATE_JOB_ID"):
        adapter.search()

    adapter.transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"name": "Acme", "jobs": "bad"}))
    with pytest.raises(SourceError, match="SOURCE_INVALID_FORMAT"):
        adapter.search()


def test_recruitee_collector_rejects_malformed_cross_tenant_and_duplicates():
    payload = _fixture("recruitee/offers.json")
    row = payload["offers"][0]
    adapter = Recruitee("acme")
    for malformed in (
        {**row, "title": ""},
        {**row, "slug": "../escape"},
        {**row, "id": "101"},
        {**row, "status": "draft"},
        {**row, "careers_url": "https://other.recruitee.com/o/platform-engineer"},
        {**row, "careers_apply_url": "https://acme.recruitee.com/o/other/c/new"},
    ):
        with pytest.raises(SourceError):
            adapter.normalize(malformed)

    duplicate = copy.deepcopy(payload)
    duplicate["offers"].append(copy.deepcopy(row))
    adapter.transport = httpx.MockTransport(lambda request: httpx.Response(200, json=duplicate))
    with pytest.raises(SourceError, match="SOURCE_DUPLICATE_JOB_ID"):
        adapter.search()

    adapter.transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"offers": "bad"}))
    with pytest.raises(SourceError, match="SOURCE_INVALID_FORMAT"):
        adapter.search()


@pytest.mark.parametrize("provider,board_url,tenant", [
    ("workable", "https://apply.workable.com/acme", "acme"),
    ("recruitee", "https://acme.recruitee.com/o/platform-engineer", "acme"),
])
def test_registered_public_ats_api_precedes_advertised_feed(
        provider, board_url, tenant):
    careers = "https://employer.example/careers"
    html = (
        '<link rel="alternate" type="application/feed+json" title="Jobs" href="/jobs.json">'
        f'<a href="{board_url}">Apply</a>'
    )
    detected = detect_ats(careers, html)
    assert detected.status == "MATCH"
    assert detected.provider == provider
    assert detected.tenant == tenant
    assert detected.authoritative_enrollment is True
    assert _public_ats_api_preferred(detected) is True
    assert _career_feed_candidates(
        type("Page", (), {"url": careers, "text": html})(), careers,
        require_explicit_job_feed=True)
    contract = public_ats_provider_contract(provider)
    assert contract is not None
    assert contract.tenant_candidates(careers, html) == (tenant,)


@pytest.mark.parametrize("provider,fixture_name", [
    ("workable", "workable/account.json"),
    ("recruitee", "recruitee/offers.json"),
])
def test_collect_source_persists_synthetic_workable_and_recruitee_inventory(
        provider, fixture_name):
    payload = _fixture(fixture_name)
    with tempfile.TemporaryDirectory() as temporary_directory:
        store = Store(
            f"sqlite:///{(Path(temporary_directory) / 'collectors.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(PROFILE)
        try:
            source_id = configure_source(store, "acme", provider=provider)
            result = collect_source(
                store, source_id, "fixture",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=payload)),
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
            assert len(candidates) == 1
            assert candidates[0]["attributes"]["provider"] == provider
            assert candidates[0]["title"] == "Platform Engineer"
            assert len(company_sources) == 1
            assert company_sources[0]["collection_strategy"] == "API"
        finally:
            store.engine.dispose()
