"""YubHub adapter contract tests; all HTTP requests use synthetic fixtures."""
from copy import deepcopy
import json
import socket

import httpx
import pytest

from services.discovery.sources.contract import CollectionStrategy, SourceCapability
from services.discovery.sources.errors import SourceError
from services.discovery.sources.yubhub import (
    API_URL, MAX_DETAIL_ITEMS, MAX_DETAIL_RESPONSE_BYTES, MAX_PAGE_ITEMS,
    MAX_RESPONSE_BYTES, YubHub, company_identity,
    listing_url,
)


@pytest.fixture
def deny_real_network(monkeypatch):
    """All adapter tests are synthetic; fail closed on socket use or DNS resolution."""
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real network and DNS are forbidden in YubHub unit tests")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield
    assert attempts == [], "YubHub unit test attempted real network or DNS"


def row(**overrides):
    result = {
        "id": "job_325efb42-19c",
        "title": "Backend Engineer",
        "company": "Stripe",
        "location": "Remote, United States",
        "salary_range": "$180,000–$220,000 USD per year",
        "work_arrangement": "remote",
        "experience_level": "senior",
        "category": "Technology",
        "industry": "Financial Services",
        "source_url": "https://job-boards.greenhouse.io/stripe/jobs/6042172",
        "enriched_at": "2026-12-01T12:00:00Z",
        "company_logo_url": "https://cdn.yubhub.co/stripe.png",
        "rank_tier": "high",
    }
    result.update(overrides)
    return result


def detail_for(source_row, **overrides):
    detail = {
        key: source_row[key] for key in ("id", "company", "title", "source_url")
    }
    detail.update({
        "description": "Build reliable backend services using Python and PostgreSQL.",
        "required_skills": ["Python", "PostgreSQL"],
        "preferred_skills": ["Kubernetes"],
    })
    detail.update(overrides)
    return {"data": {"job": detail}}


def detail_transport(rows, requests, *, detail_mutations=None, detail_status=None):
    detail_mutations = detail_mutations or {}
    detail_status = detail_status or {}

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json={"data": {"jobs": rows}})
        native_id = request.url.path.rsplit("/", 1)[-1]
        if native_id in detail_status:
            return httpx.Response(detail_status[native_id])
        source_row = next(item for item in rows if item["id"] == native_id)
        return httpx.Response(200, json=detail_for(source_row, **detail_mutations.get(native_id, {})))

    return httpx.MockTransport(respond)


def adapter_for(payload, requests=None, **kwargs):
    requests = [] if requests is None else requests

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    return YubHub(transport=httpx.MockTransport(respond), **kwargs)


def test_search_makes_one_fixed_get_and_preserves_raw_provider_rows():
    payload = {"data": {"jobs": [row()]}, "links": {"next": "http://127.0.0.1/"}}
    original = deepcopy(payload)
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json=payload)
        return httpx.Response(200, json=detail_for(payload["data"]["jobs"][0]))

    adapter = YubHub(transport=httpx.MockTransport(respond))

    batch = adapter.search()

    assert len(requests) == 2
    assert requests[0].method == "GET"
    assert str(requests[0].url) == API_URL
    assert requests[1].method == "GET"
    assert str(requests[1].url) == "https://api.yubhub.co/stats/job/job_325efb42-19c"
    assert all(request.url.host == "api.yubhub.co" for request in requests)
    assert requests[0].headers["accept"] == "application/json"
    assert "authorization" not in requests[0].headers
    assert batch.endpoint == API_URL
    assert batch.complete_inventory is False
    assert batch.source_company is None
    assert {key: batch.items[0].raw[key] for key in original["data"]["jobs"][0]} == original["data"]["jobs"][0]
    assert batch.items[0].raw["yubhub_detail"]["id"] == original["data"]["jobs"][0]["id"]
    assert payload == original
    assert adapter.health() == "HEALTHY"


def test_sample_normalizes_truthfully_with_manual_submission_and_attribution():
    raw = row()
    normalized = YubHub().normalize(raw)
    attrs = normalized["attributes"]

    assert normalized["requisition"] == raw["id"]
    assert normalized["title"] == "Backend Engineer"
    assert normalized["application_url"] == raw["source_url"]
    assert normalized["location"] == raw["location"]
    assert normalized["description"] == (
        "Employer: Stripe. Location: Remote, United States. Work arrangement: remote. "
        "Experience level: senior. Salary range: $180,000–$220,000 USD per year. "
        "Category: Technology. Industry: Financial Services"
    )
    assert attrs["description_scope"] == "provider_listing_metadata_summary"
    assert attrs["provider_listing_url"] == "https://api.yubhub.co/stats/job/job_325efb42-19c"
    assert attrs["source_attribution"] == {
        "name": "Data by YubHub",
        "url": "https://yubhub.co",
        "license": "CC BY 4.0",
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
    }
    assert attrs["submission_capability"] == "MANUAL_ONLY"
    assert attrs["fictional"] is False
    assert attrs["salary_min"] == 180000
    assert attrs["salary_max"] == 220000


def test_optional_full_description_is_cleaned_and_marked_as_full():
    result = YubHub().normalize(row(description="<p>Build <b>safe</b> APIs.</p>"))
    assert result["description"] == "Build safe APIs."
    assert result["attributes"]["description_scope"] == "provider_full_description"


def test_search_enriches_all_safe_application_hosts_within_ten_detail_cap():
    hosts = [
        "job-boards.greenhouse.io", "www.lifeatspotify.com", "clickhouse.com",
        "careers.example.org", "jobs.example.net", "hiring.example.com",
        "apply.example.org", "talent.example.net", "work.example.com",
        "jobs.example.org",
    ]
    rows = [row(
        id=f"job_row-{index}",
        title=f"Backend Engineer {index}",
        source_url=f"https://{host}/company/jobs/{6000 + index}",
    ) for index, host in enumerate(hosts, start=1)]
    originals = deepcopy(rows)
    requests = []
    adapter = YubHub(transport=detail_transport(rows, requests))

    batch = adapter.search()

    assert MAX_DETAIL_ITEMS == 10
    assert len(requests) == MAX_DETAIL_ITEMS + 1
    assert all(request.url.host == "api.yubhub.co" for request in requests)
    assert [request.url.path for request in requests] == [
        "/search", *(f"/stats/job/{item['id']}" for item in originals),
    ]
    assert [item.raw["id"] for item in batch.items] == [item["id"] for item in originals]
    for index in range(MAX_DETAIL_ITEMS):
        item = batch.items[index]
        detail = item.raw["yubhub_detail"]
        assert {key: item.raw[key] for key in originals[index]} == originals[index]
        assert {key: detail[key] for key in ("id", "company", "title", "source_url")} == {
            key: originals[index][key] for key in ("id", "company", "title", "source_url")
        }
        normalized = adapter.normalize(item.raw)
        assert normalized["description"] == detail["description"]
        assert normalized["skills"] == ["Python", "PostgreSQL", "Kubernetes"]
        assert normalized["attributes"]["required_skills"] == ["Python", "PostgreSQL"]
        assert normalized["attributes"]["preferred_skills"] == ["Kubernetes"]
        assert normalized["attributes"]["description_scope"] == "provider_detail_description"
        assert normalized["attributes"]["reported_posted_at"] is None
    assert rows == originals


def test_mismatched_detail_keeps_qualified_search_summary():
    source_row = row(id="job_gh-1")
    requests = []
    transport = detail_transport([source_row], requests, detail_mutations={
        source_row["id"]: {"title": "Different title"},
    })
    adapter = YubHub(transport=transport)

    item = adapter.search().items[0]
    normalized = adapter.normalize(item.raw)

    assert item.raw["yubhub_detail"] == {
        "scope": "search_metadata_only",
        "status": "UNAVAILABLE_OR_UNVERIFIED",
    }
    assert normalized["title"] == source_row["title"]
    assert normalized["skills"] == []
    assert normalized["attributes"]["description_scope"] == "provider_listing_metadata_summary"
    assert [request.url.path for request in requests] == [
        "/search", "/stats/job/job_gh-1",
    ]


def test_failed_detail_request_keeps_summary_and_does_not_retry():
    source_rows = [row(id="job_gh-1"), row(id="job_gh-2")]
    requests = []
    adapter = YubHub(transport=detail_transport(
        source_rows, requests, detail_status={source_rows[0]["id"]: 429},
    ))
    items = adapter.search().items

    assert items[0].raw["yubhub_detail"]["scope"] == "search_metadata_only"
    assert "yubhub_detail" not in items[1].raw
    assert [request.url.path for request in requests] == [
        "/search", "/stats/job/job_gh-1",
    ]


def test_detail_cancellation_propagates_and_stops_later_reads():
    class Cancelled(RuntimeError):
        pass

    rows = [row(id=f"job_gh-{index}") for index in (1, 2)]
    requests = []
    cancelled = [False]

    def check():
        if cancelled[0]:
            raise Cancelled("operation cancelled")

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json={"data": {"jobs": rows}})
        native_id = request.url.path.rsplit("/", 1)[-1]
        cancelled[0] = True
        source_row = next(item for item in rows if item["id"] == native_id)
        return httpx.Response(200, json=detail_for(source_row))

    with pytest.raises(Cancelled, match="operation cancelled"):
        YubHub(transport=httpx.MockTransport(respond), check=check).search()
    assert [request.url.path for request in requests] == [
        "/search", "/stats/job/job_gh-1",
    ]


def test_identity_uses_publisher_name_and_never_claims_official_company_domain():
    original = company_identity(row())
    changed_domain = company_identity(row(company_logo_url="https://elsewhere.example/logo.png"))
    renamed = company_identity(row(company="Stripe, Inc."))
    assert original.identity_parts == changed_domain.identity_parts
    assert original.identity_parts == ("yubhub", "stripe")
    assert original.name == "Stripe"
    assert original.domain == "yubhub.co"
    assert original.identity_parts != renamed.identity_parts


def test_listing_url_requires_provider_native_id():
    assert listing_url(row()) == "https://api.yubhub.co/stats/job/job_325efb42-19c"
    with pytest.raises(SourceError, match="^SOURCE_INVALID_JOB$"):
        listing_url(row(id="../private"))


def test_only_discovery_is_advertised_and_fetch_is_unsupported():
    adapter = YubHub()
    assert adapter.capabilities().strategy == CollectionStrategy.PUBLIC_JSON
    assert adapter.capabilities().features == frozenset({SourceCapability.DISCOVERY})
    with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
        adapter.fetch("job_325efb42-19c")


def test_builtin_registry_exposes_yubhub_with_published_rate_limit():
    from services.discovery.sources.registry import source_adapter

    selected = source_adapter({"provider": "yubhub"}, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": {"jobs": []}}),
    ))
    assert isinstance(selected, YubHub)
    assert selected.rate_limit == 30


def test_api_source_input_defaults_yubhub_rate_to_provider_limit_and_rejects_higher():
    from pydantic import ValidationError

    from apps.api.main import SourceInput

    assert SourceInput(provider="yubhub", tenant="default").rate_limit == 30
    with pytest.raises(ValidationError):
        SourceInput(provider="yubhub", tenant="default", rate_limit=31)


@pytest.mark.parametrize(("name", "value", "code"), [
    ("tenant", "customer-1", "TENANT"),
    ("request_timeout", True, "REQUEST_TIMEOUT"),
    ("request_timeout", 1, "REQUEST_TIMEOUT"),
    ("rate_limit", 31, "RATE_LIMIT"),
    ("rate_limit", 0, "RATE_LIMIT"),
    ("concurrency", 9, "CONCURRENCY"),
])
def test_invalid_configuration_fails_closed(name, value, code):
    with pytest.raises(ValueError, match=f"^SOURCE_INVALID_{code}$"):
        YubHub(**{name: value})


@pytest.mark.parametrize("url", [
    "http://job-boards.greenhouse.io/stripe/jobs/6042172",
    "https://user@job-boards.greenhouse.io/stripe/jobs/6042172",
    "https://127.0.0.1/admin",
    "https://localhost/apply",
    "https://job-boards.greenhouse.io:443/stripe/jobs/6042172",
    "https://job-boards.greenhouse.io/stripe/jobs/6042172#fragment",
    "https://job-boards.greenhouse.io\\@evil.example/stripe/jobs/6042172",
])
def test_unsafe_application_url_is_rejected(url):
    with pytest.raises(SourceError, match="^SOURCE_INVALID_JOB$"):
        YubHub().normalize(row(source_url=url))


def test_invalid_row_identity_fails_the_batch_instead_of_dropping_the_row():
    adapter = adapter_for({"data": {"jobs": [row(), row(company=" ")]}})
    with pytest.raises(SourceError, match="^SOURCE_INVALID_JOB$"):
        adapter.search()
    assert adapter.health() == "SOURCE_INVALID_JOB"


@pytest.mark.parametrize("payload", [
    {},
    {"data": {"jobs": "not-a-list"}},
    {"data": {"jobs": [row()] * (MAX_PAGE_ITEMS + 1)}},
])
def test_malformed_or_oversized_page_is_rejected(payload):
    adapter = adapter_for(payload)
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        adapter.search()
    assert adapter.health() == "SOURCE_PAYLOAD_INVALID"


@pytest.mark.parametrize(("status", "headers", "code"), [
    (302, {"location": "http://127.0.0.1/"}, "SOURCE_REDIRECT_BLOCKED"),
    (429, {"retry-after": "90"}, "SOURCE_RATE_LIMITED"),
    (503, {}, "SOURCE_SERVER_ERROR"),
    (403, {}, "SOURCE_UNAVAILABLE"),
])
def test_http_redirect_and_failures_are_bounded(status, headers, code):
    requests = []
    transport = httpx.MockTransport(lambda request: (
        requests.append(request) or httpx.Response(status, headers=headers)
    ))
    adapter = YubHub(transport=transport)
    with pytest.raises(SourceError, match=f"^{code}$"):
        adapter.search()
    assert len(requests) == 1
    assert adapter.health() == code


def test_response_size_and_content_type_are_checked():
    oversized = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, content=b" " * (MAX_RESPONSE_BYTES + 1)))
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_LIMIT$"):
        YubHub(transport=oversized).search()
    html = httpx.MockTransport(lambda request: httpx.Response(200, text="{}"))
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        YubHub(transport=html).search()


def test_detail_response_is_limited_to_256_kib_and_stops_further_attempts():
    rows = [row(id="job_gh-1"), row(id="job_gh-2")]
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json={"data": {"jobs": rows}})
        return httpx.Response(200, json=detail_for(rows[0], description="x" * MAX_DETAIL_RESPONSE_BYTES))

    items = YubHub(transport=httpx.MockTransport(respond)).search().items
    assert requests[0].url.path == "/search"
    assert requests[1].url.path == "/stats/job/job_gh-1"
    assert len(requests) == 2
    assert items[0].raw["yubhub_detail"]["scope"] == "search_metadata_only"
    assert "yubhub_detail" not in items[1].raw


def test_bad_json_is_rejected():
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, content=b'{"data":{"jobs":[]},"x":NaN}'))
    with pytest.raises(SourceError, match="^SOURCE_PAYLOAD_INVALID$"):
        YubHub(transport=transport).search()


def test_timeout_and_cancellation_are_reported_without_retry():
    timeout = httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("private")))
    with pytest.raises(SourceError, match="^SOURCE_TIMEOUT$"):
        YubHub(transport=timeout).search()
    with pytest.raises(RuntimeError, match="cancelled"):
        YubHub(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
            "data": {"jobs": [row()]},
        })), check=lambda: (_ for _ in ()).throw(RuntimeError("cancelled"))).search()


def test_cancelled_transport_releases_request_slot_and_does_not_retry(deny_real_network):
    requests = []
    cancelled = [False]

    def check():
        if cancelled[0]:
            raise RuntimeError("cancelled")

    def respond(request):
        requests.append(request)
        cancelled[0] = True
        raise httpx.ReadTimeout("private transport diagnostic")

    adapter = YubHub(transport=httpx.MockTransport(respond), check=check)
    with pytest.raises(RuntimeError, match="cancelled"):
        adapter.search()
    assert len(requests) == 1
    assert adapter.health() == "NOT_CHECKED"
    adapter.check = lambda: None
    adapter.transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, json={"data": {"jobs": []}}))
    assert adapter.search().items == ()


def test_expired_operation_budget_dispatches_no_request_and_releases_slot(deny_real_network):
    class Check:
        def __call__(self):
            pass

        def remaining_seconds(self):
            return 0

    requests = []
    adapter = YubHub(transport=httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(200, json={"data": {"jobs": []}})),
        check=Check())
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        adapter.search()
    assert requests == []
    assert adapter._request_slots.acquire(blocking=False)
    adapter._request_slots.release()


def test_raw_row_is_not_mutated_by_normalization():
    raw = row()
    original = deepcopy(raw)
    YubHub().normalize(raw)
    assert raw == original
