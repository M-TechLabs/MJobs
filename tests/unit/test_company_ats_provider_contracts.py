"""Offline fail-closed validation for public ATS provider contracts."""
import httpx
import pytest

from services.company_discovery.ats_provider_contracts import (
    PUBLIC_ATS_PROVIDER_REGISTRY,
    PublicATSProviderContract,
    PublicATSProviderRegistry,
    public_ats_provider_contract,
)
from services.company_discovery.ats_enrollment import _endpoint
from services.company_discovery.flywheel import _career_feed_candidates, _public_ats_api_preferred
from services.company_discovery.public_client import PublicFetchError
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY, source_adapter
from services.ats_detection.detector import detect_ats


def contract(provider="synthetic"):
    return PublicATSProviderContract(
        provider_id=provider,
        tenant_evidence="tests.fixtures.synthetic.tenant_evidence",
        endpoint_builder="tests.fixtures.synthetic.endpoint",
        parser_adapter="tests.fixtures.synthetic.Parser",
        collector_key=provider,
    )


def test_registered_public_ats_contracts_bind_evidence_endpoint_parser_and_collector():
    assert set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts) == {
        "greenhouse", "lever", "recruitee", "smartrecruiters", "workable"}
    assert set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts).issubset(
        DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    for provider in ("greenhouse", "lever", "recruitee", "smartrecruiters", "workable"):
        selected = public_ats_provider_contract(provider)
        assert selected is not None
        assert selected.tenant_evidence.startswith("services.ats_detection.board_links.")
        assert selected.endpoint_builder.startswith("services.company_discovery.ats_enrollment.")
        assert selected.parser_adapter.startswith("services.discovery.sources.")
        assert selected.collector_key == provider
    PUBLIC_ATS_PROVIDER_REGISTRY.validate_runtime(DEFAULT_SOURCE_ADAPTER_REGISTRY)


def test_contract_registry_is_immutable_and_unknown_vendors_are_not_enrolled():
    synthetic = PublicATSProviderRegistry((contract(),))
    assert synthetic.get("synthetic") == contract()
    assert public_ats_provider_contract("synthetic") is None
    assert _endpoint("example", "greenhouse") == (
        "https://boards-api.greenhouse.io/v1/boards/example/jobs")
    assert _endpoint("global:example", "lever") == "https://api.lever.co/v0/postings/example"
    assert _endpoint("example", "workable") == (
        "https://apply.workable.com/api/v1/widget/accounts/example")
    assert _endpoint("example", "recruitee") == (
        "https://example.recruitee.com/api/offers")
    assert _endpoint("example", "smartrecruiters") == (
        "https://api.smartrecruiters.com/v1/companies/example/postings")
    with pytest.raises(PublicFetchError, match="COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
        _endpoint("example", "synthetic")


@pytest.mark.parametrize("provider,tenant,endpoint", [
    ("greenhouse", "example", "https://boards-api.greenhouse.io/v1/boards/example/jobs"),
    ("lever", "global:example", "https://api.lever.co/v0/postings/example"),
    ("recruitee", "example", "https://example.recruitee.com/api/offers"),
    ("workable", "example", "https://apply.workable.com/api/v1/widget/accounts/example"),
    ("smartrecruiters", "example",
     "https://api.smartrecruiters.com/v1/companies/example/postings"),
])
def test_recorded_provider_endpoints_build_from_contracts(provider, tenant, endpoint):
    assert _endpoint(tenant, provider) == endpoint


SYNTHETIC_ATS_CASES = [
    (
        "greenhouse",
        '<a href="https://boards.greenhouse.io/acme">Jobs</a>',
        "acme",
        {"jobs": [{"id": 101, "title": "Engineer", "content": "Python role",
                   "location": {"name": "Remote"},
                   "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/101"}]},
    ),
    (
        "lever",
        '<a href="https://jobs.eu.lever.co/acme">Jobs</a>',
        "eu:acme",
        [{"id": "00000000-0000-0000-0000-000000000101", "text": "Engineer",
          "description": "Python role", "categories": {"location": "Remote"},
          "hostedUrl": "https://jobs.eu.lever.co/acme/00000000-0000-0000-0000-000000000101",
          "applyUrl": "https://jobs.eu.lever.co/acme/00000000-0000-0000-0000-000000000101/apply"}],
    ),
    (
        "workable",
        '<a href="https://apply.workable.com/acme">Jobs</a>',
        "acme",
        {"name": "Acme", "jobs": [{
            "title": "Engineer", "shortcode": "ABC123",
            "description": "Python role", "location": "Remote",
            "url": "https://apply.workable.com/j/ABC123"}]},
    ),
    (
        "recruitee",
        '<a href="https://acme.recruitee.com/o/platform-engineer">Jobs</a>',
        "acme",
        {"offers": [{
            "id": 101, "slug": "platform-engineer", "status": "published",
            "title": "Engineer", "description": "Python role",
            "company_name": "Acme", "location": "Remote",
            "careers_url": "https://acme.recruitee.com/o/platform-engineer"}]},
    ),
    (
        "smartrecruiters",
        '<a href="https://jobs.smartrecruiters.com/acme/12345-platform-engineer">Jobs</a>',
        "acme",
        {"id": "12345", "name": "Engineer",
         "company": {"identifier": "acme", "name": "Acme"},
         "releasedDate": "2026-12-01T10:00:00Z",
         "applyUrl": "https://jobs.smartrecruiters.com/acme/12345-engineer",
         "location": {"city": "Remote", "country": "US"},
         "jobAd": {"sections": {"jobDescription": {"text": "Python role"}}}},
    ),
]


@pytest.mark.parametrize("provider,html,tenant,job_payload", SYNTHETIC_ATS_CASES)
def test_contract_extracts_synthetic_tenant_and_collects_through_registered_adapter(
        provider, html, tenant, job_payload):
    contract = public_ats_provider_contract(provider)
    assert contract is not None
    tenants = contract.tenant_candidates("https://employer.example/careers", html)
    assert tenants == (tenant,)
    endpoint = contract.build_endpoint(tenant, DEFAULT_SOURCE_ADAPTER_REGISTRY)

    def respond(request):
        if provider == "greenhouse" and request.url.path == "/v1/boards/acme":
            return httpx.Response(200, json={"name": "Acme"})
        if provider == "smartrecruiters" and request.url.path.endswith("/postings"):
            job = job_payload
            return httpx.Response(200, json={
                "limit": 50, "offset": 0, "totalFound": 1,
                "content": [{"id": job["id"], "name": job["name"],
                             "company": job["company"]}]})
        return httpx.Response(200, json=job_payload)

    adapter = source_adapter(
        {"provider": contract.collector_key, "tenant": tenant},
        transport=httpx.MockTransport(respond),
    )
    batch = adapter.search()
    assert batch.complete_inventory is True
    assert batch.endpoint == endpoint
    assert len(batch.items) == 1
    job = adapter.normalize(batch.items[0].raw)
    assert job["attributes"]["provider"] == provider
    assert job["attributes"]["tenant"] == tenant


@pytest.mark.parametrize("provider,board_url", [
    ("greenhouse", "https://boards.greenhouse.io/acme"),
    ("lever", "https://jobs.eu.lever.co/acme"),
    ("workable", "https://apply.workable.com/acme"),
    ("recruitee", "https://acme.recruitee.com/o/platform-engineer"),
    ("smartrecruiters", "https://jobs.smartrecruiters.com/acme/12345-platform-engineer"),
])
def test_authoritative_registered_ats_api_precedes_an_advertised_job_feed(provider, board_url):
    careers = "https://employer.example/careers"
    html = (
        '<link rel="alternate" type="application/feed+json" title="Jobs" href="/jobs.json">'
        f'<a href="{board_url}">Apply</a>'
    )
    detected = detect_ats(careers, html)
    assert detected.provider == provider
    assert detected.authoritative_enrollment is True
    assert _career_feed_candidates(
        type("Page", (), {"url": careers, "text": html})(), careers,
        require_explicit_job_feed=True,
    )
    assert _public_ats_api_preferred(detected) is True


@pytest.mark.parametrize("changes", [
    {"provider_id": ""},
    {"tenant_evidence": ""},
    {"endpoint_builder": "not-a-reference"},
    {"parser_adapter": ""},
    {"collector_key": "different"},
])
def test_contract_validation_fails_closed_for_missing_or_invalid_fields(changes):
    values = {
        "provider_id": "synthetic",
        "tenant_evidence": "tests.fixtures.synthetic.tenant_evidence",
        "endpoint_builder": "tests.fixtures.synthetic.endpoint",
        "parser_adapter": "tests.fixtures.synthetic.Parser",
        "collector_key": "synthetic",
    }
    values.update(changes)
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_INVALID"):
        PublicATSProviderRegistry((PublicATSProviderContract(**values),))


def test_contract_registry_rejects_duplicate_provider_declarations():
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_DUPLICATE"):
        PublicATSProviderRegistry((contract(), contract()))


def test_runtime_validation_rejects_unresolved_evidence_and_parser_bindings():
    synthetic_collectors = type("SyntheticRegistry", (), {
        "providers": lambda self: ("synthetic",),
    })()
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_REFERENCE_INVALID"):
        contract().validate_runtime(synthetic_collectors)
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_COLLECTOR_UNAVAILABLE"):
        PublicATSProviderRegistry((contract(),)).validate_runtime(
            type("EmptyRegistry", (), {"providers": lambda self: ()})())
