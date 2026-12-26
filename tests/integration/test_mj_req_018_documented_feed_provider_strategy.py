"""MJ-REQ-018 (#19): documented-feed admission and provider strategy matrix.

All endpoints, media types, payloads and transports are synthetic fixtures.
No network, browser construction, provider call or OCR runtime is used.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.endpoints import machine_readable_job_endpoints
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import HTTPStatusError, PublicFetchError
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.contract import (
    CollectionStrategy,
    collection_precedence_order,
    collection_precedence_tier,
)
from services.discovery.sources.dice import capabilities as dice_capabilities
from tests.integration.test_spine import PROFILE


DESCRIPTION = "<p>Build Python services with SQL.</p>"
POSTED = "2026-12-20T12:00:00+00:00"
LEVER_ID = "12345678-1234-1234-1234-123456789abc"


def _fixture_store(tmp_path, name):
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(PROFILE)
    return store


def _forbid_browser(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise AssertionError("BrowserCollection must not be constructed for structured sources")

    monkeypatch.setattr("services.discovery.sources.browser.BrowserCollection", _fail)
    monkeypatch.setattr("services.discovery.sources.registry._browser_factory", _fail)


def _provider_response(provider, request):
    assert request.method == "GET"
    assert request.url.scheme == "https"
    if provider == "greenhouse":
        raw = {
            "id": 1801,
            "title": "Platform Engineer",
            "content": DESCRIPTION,
            "first_published_at": POSTED,
            "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1801",
        }
        payload = {"jobs": [raw]} if request.url.path.endswith("/jobs") else {"name": "Example"}
        return httpx.Response(200, json=payload, request=request)
    if provider == "lever":
        raw = {
            "id": LEVER_ID,
            "text": "Platform Engineer",
            "hostedUrl": f"https://jobs.lever.co/example/{LEVER_ID}",
            "descriptionPlain": "Build Python services with SQL.",
            "categories": {"location": "Remote"},
            "createdAt": 1790000000000,
        }
        return httpx.Response(200, json=[raw], request=request)
    if provider == "remotive":
        raw = {
            "id": 1801,
            "title": "Platform Engineer",
            "company_name": "Example",
            "description": DESCRIPTION,
            "url": "https://remotive.com/remote-jobs/software-dev/platform-engineer-1801",
            "publication_date": POSTED,
            "candidate_required_location": "Worldwide",
        }
        return httpx.Response(200, json={"jobs": [raw]}, request=request)
    if provider == "remoteok":
        raw = {
            "id": "1801",
            "position": "Platform Engineer",
            "company": "Example",
            "description": DESCRIPTION,
            "url": "https://remoteok.com/remote-jobs/platform-engineer-example-1801",
            "apply_url": "https://remoteok.com/remote-jobs/platform-engineer-example-1801",
            "date": POSTED,
            "location": "Worldwide",
        }
        return httpx.Response(200, json=[raw], request=request)
    if provider == "arbeitnow":
        raw = {
            "slug": "platform-engineer-1801",
            "company_name": "Example",
            "title": "Platform Engineer",
            "description": DESCRIPTION,
            "created_at": int(datetime.fromisoformat(POSTED).timestamp()),
            "url": "https://www.arbeitnow.com/jobs/companies/example/platform-engineer-1801",
        }
        return httpx.Response(200, json={"data": [raw]}, request=request)
    if provider == "usajobs":
        identity = {
            "usajobsControlNumber": 1801,
            "hiringAgencyCode": "ZZ01",
            "hiringDepartmentCode": "ZZ",
            "positionOpenDate": datetime.now(timezone.utc).date().isoformat(),
            "announcementNumber": "SYNTH-1801",
        }
        if request.url.path.endswith("/announcementtext"):
            payload = {"data": [{**identity, "summary": DESCRIPTION}]}
        else:
            payload = {"data": [{**identity, "positionTitle": "Platform Engineer",
                                 "jobcategories": [{"series": "2210"}]}]}
        return httpx.Response(200, json=payload, request=request)
    if provider == "yubhub":
        raw = {
            "id": "job_1801",
            "company": "Example",
            "title": "Platform Engineer",
            "description": DESCRIPTION,
            "source_url": "https://example.invalid/jobs/1801",
        }
        payload = ({"data": {"jobs": [raw]}} if request.url.path == "/search"
                   else {"data": {"job": raw}})
        return httpx.Response(200, json=payload, request=request)
    if provider == "testedrecruits":
        body = (
            "<html><head><title>Example Jobs &amp; Careers</title></head><body>"
            "<p>Current Job Postings: 1</p><table><tr>"
            '<td class="job-title"><a href="https://app.testedrecruits.com/posting/1801">'
            "Platform Engineer</a></td>"
            '<td class="job-description">Build Python services with SQL.</td>'
            '<td class="job-apply-btn"><a href="https://app.testedrecruits.com/posting/1801">'
            "Apply</a></td></tr></table></body></html>"
        )
        return httpx.Response(200, content=body,
                              headers={"content-type": "text/html"}, request=request)
    if provider == "wwr":
        raw = {
            "title": "Example: Platform Engineer",
            "description": DESCRIPTION,
            "pubDate": "Tue, 20 Oct 2026 12:00:00 +0000",
            "guid": "https://weworkremotely.com/remote-jobs/example-platform-engineer",
            "link": "https://weworkremotely.com/remote-jobs/example-platform-engineer",
        }
        fields = "".join(
            f"<{key}>{escape(value)}</{key}>" for key, value in raw.items())
        return httpx.Response(
            200, content=f"<rss><channel><item>{fields}</item></channel></rss>",
            headers={"content-type": "application/rss+xml"}, request=request)
    raise AssertionError(f"unexpected provider fixture {provider!r}")


PROVIDER_STRATEGIES = [
    ("greenhouse", "example", CollectionStrategy.API, "DOCUMENTED_OFFICIAL_API", 1),
    ("lever", "global:example", CollectionStrategy.API, "DOCUMENTED_OFFICIAL_API", 1),
    ("wwr", "default", CollectionStrategy.FEED, "RSS_ATOM", 3),
    ("remotive", "default", CollectionStrategy.PUBLIC_JSON, "PUBLIC_STRUCTURED_JSON", 4),
    ("remoteok", "default", CollectionStrategy.PUBLIC_JSON, "PUBLIC_STRUCTURED_JSON", 4),
    ("arbeitnow", "default", CollectionStrategy.PUBLIC_JSON, "PUBLIC_STRUCTURED_JSON", 4),
    ("usajobs", "default", CollectionStrategy.PUBLIC_JSON, "PUBLIC_STRUCTURED_JSON", 4),
    ("yubhub", "default", CollectionStrategy.PUBLIC_JSON, "PUBLIC_STRUCTURED_JSON", 4),
    ("testedrecruits", "7/example-company", CollectionStrategy.PUBLIC_HTML, "STRUCTURED_HTML", 5),
]


@pytest.mark.parametrize(
    ("provider", "tenant", "expected_strategy", "expected_tier", "expected_order"),
    PROVIDER_STRATEGIES,
)
def test_provider_strategy_collection_uses_synthetic_fixture_without_browser(
    tmp_path, monkeypatch, provider, tenant, expected_strategy, expected_tier, expected_order
):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, f"provider-{provider}.db")
    try:
        source_id = configure_source(store, tenant, provider=provider)
        with store.engine.connect() as connection:
            configured = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id)).mappings().one()
        assert configured["strategy"] == expected_strategy.value
        assert collection_precedence_tier(expected_strategy) == expected_tier
        assert collection_precedence_order(expected_tier) == expected_order

        result = collect_source(
            store, source_id, "fixture", refresh_matches=False,
            transport=httpx.MockTransport(lambda request: _provider_response(provider, request)),
        )
        assert result["strategy"] == expected_strategy.value
        assert result["jobs_seen"] >= 1
        assert result["rejected"] == 0
        assert store.count("canonical_jobs") >= 1
        with store.engine.connect() as connection:
            after = connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == source_id)).mappings().one()
        assert after["strategy"] == expected_strategy.value
        assert after["health_status"] == "HEALTHY"
    finally:
        store.engine.dispose()


def test_provider_strategy_matrix_keeps_manual_and_browser_rungs_honest():
    dice = dice_capabilities()
    assert dice.strategy == CollectionStrategy.MANUAL
    assert collection_precedence_tier(dice.strategy) is None
    assert collection_precedence_tier(CollectionStrategy.ASSISTED) is None
    assert collection_precedence_tier(CollectionStrategy.DISABLED) is None

    from services.discovery.sources.browser import BrowserCollection

    declaration = BrowserCollection.capabilities(object())
    assert declaration.strategy == CollectionStrategy.BROWSER
    assert collection_precedence_tier(declaration.strategy) == "BROWSER_RENDERING"
    assert collection_precedence_order("BROWSER_RENDERING") == 6


class _OfflineClient:
    bounded_redirects = True
    fixture_only = True

    def __init__(self, pages, media_types=None, statuses=None):
        self.pages = pages
        self.media_types = dict(media_types or {})
        self.statuses = dict(statuses or {})
        self.requests = []

    def allowed(self, url):
        return url.startswith("https://employer.example/")

    def get(self, url):
        self.requests.append(url)
        if url in self.statuses:
            raise HTTPStatusError(self.statuses[url], final_url=url)
        if url not in self.pages:
            raise HTTPStatusError(404, final_url=url)
        headers = ({"content-type": self.media_types[url]}
                   if url in self.media_types else None)
        return SimpleNamespace(url=url, text=self.pages[url], headers=headers)


def _documented_feed_pages(media_type):
    origin = "https://employer.example"
    return {
        f"{origin}/": "<html><body><a href='/careers'>Careers</a></body></html>",
        f"{origin}/careers": (
            "<html><head>"
            f"<link rel='alternate' type='{media_type}' title='Jobs feed' href='/jobs.json'>"
            "<link rel='documentation' href='https://developers.greenhouse.io/job-board.html'>"
            "</head><body><h1>Careers</h1></body></html>"
        ),
        f"{origin}/jobs.json": json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "items": [{
                "id": "admitted-1",
                "title": "Platform Engineer",
                "url": f"{origin}/jobs/admitted-1",
                "content_text": "Build Python services.",
            }],
        }),
        f"{origin}/jobs/admitted-1": (
            '<script type="application/ld+json">' + json.dumps({
                "@context": "https://schema.org",
                "@type": "JobPosting",
                "identifier": {"@type": "PropertyValue", "value": "admitted-1"},
                "title": "Platform Engineer",
                "url": f"{origin}/jobs/admitted-1",
            }) + "</script>"
        ),
    }


def test_verified_documented_feed_is_persisted_after_database_reopen(tmp_path, monkeypatch):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    documentation_url = "https://developers.greenhouse.io/job-board.html"
    fetched_docs = []
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        lambda url, _check: (fetched_docs.append(url) or SimpleNamespace(
            url=url,
            text=f'<html><a href="{origin}/jobs.json">Employer public JSON feed</a></html>',
        )),
    )
    store = _fixture_store(tmp_path, "documented-feed-verified.db")
    try:
        client = _OfflineClient(
            _documented_feed_pages("application/feed+json"),
            media_types={f"{origin}/jobs.json": "application/feed+json; charset=utf-8"},
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == f"{origin}/jobs.json"
        assert result["jobs_imported"] == 1
        assert client.requests == [
            f"{origin}/", f"{origin}/careers", f"{origin}/jobs.json",
        ]
        assert fetched_docs == [documentation_url]
    finally:
        store.engine.dispose()

    reopened = Store(str(store.engine.url))
    try:
        with reopened.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).scalars().all()
        audit = next(row for row in audits if row.get("endpoint") == f"{origin}/jobs.json")
        declaration = audit["feed_declaration"]
        assert declaration["page_url"] == f"{origin}/careers"
        assert declaration["media_type"] == "application/feed+json"
        assert declaration["basis"] == "EXPLICIT_JSON_FEED"
        assert declaration["endpoint_documentation_verified"] is True
        assert declaration["same_origin_declaration_verified"] is True
        assert declaration["external_documentation_verified"] is True
        assert declaration["external_documentation_url"] == documentation_url
        assert declaration["verification"] == {
            "status": "VERIFIED",
            "basis": "SAME_ORIGIN_EXTERNAL_DOCUMENTATION_AND_OBSERVED_FORMAT",
            "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
            "precedence_order": 2,
            "observed_media_type": "JSON_FEED",
            "observed_format": "JSON_FEED",
            "external_documentation_url": documentation_url,
            "external_documentation_basis": "EXACT_ENDPOINT_REFERENCE",
            "external_documentation_redirect_chain": [documentation_url, documentation_url],
            "reasons": [],
        }
    finally:
        reopened.engine.dispose()


def test_mislabeled_documented_feed_is_admitted_only_at_lower_structured_json_tier(
    tmp_path, monkeypatch
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    documentation_url = "https://developers.greenhouse.io/job-board.html"
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        lambda url, _check: SimpleNamespace(
            url=url,
            text=f'<html><a href="{origin}/jobs.json">Employer public JSON feed</a></html>',
        ),
    )
    store = _fixture_store(tmp_path, "documented-feed-unverified.db")
    try:
        client = _OfflineClient(
            _documented_feed_pages("application/feed+json"),
            media_types={f"{origin}/jobs.json": "text/html; charset=utf-8"},
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["jobs_imported"] == 1
        with store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).scalars().all()
        audit = next(row for row in audits if row.get("endpoint") == f"{origin}/jobs.json")
        declaration = audit["feed_declaration"]
        assert declaration["endpoint_documentation_verified"] is False
        assert declaration["same_origin_declaration_verified"] is False
        assert declaration["verification"]["status"] == "UNVERIFIED"
        assert declaration["verification"]["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
        assert declaration["verification"]["precedence_order"] == 4
        assert declaration["verification"]["observed_media_type"] == "OTHER"
        assert declaration["verification"]["reasons"] == ["RESPONSE_MEDIA_TYPE_MISMATCH"]
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "documentation_failure",
    [PublicFetchError("ROBOTS_DENIED"), ValueError("COMPANY_DISCOVERY_URL_BLOCKED")],
    ids=["public_fetch_error", "url_policy_error"],
)
def test_discovery_downgrades_when_external_documentation_fetch_fails(
    tmp_path, monkeypatch, documentation_failure
):
    _forbid_browser(monkeypatch)
    origin = "https://employer.example"
    documentation_url = "https://developers.greenhouse.io/job-board.html"
    attempted = []

    def fail_documentation(url, _check):
        attempted.append(url)
        raise documentation_failure

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fail_documentation,
    )
    store = _fixture_store(
        tmp_path, f"documented-feed-doc-failure-{type(documentation_failure).__name__}.db"
    )
    try:
        client = _OfflineClient(
            _documented_feed_pages("application/feed+json"),
            media_types={f"{origin}/jobs.json": "application/feed+json; charset=utf-8"},
        )
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": f"{origin}/"},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == f"{origin}/jobs.json"
        assert result["jobs_imported"] == 1
        assert attempted == [documentation_url]
        with store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).scalars().all()
        audit = next(row for row in audits if row.get("endpoint") == f"{origin}/jobs.json")
        declaration = audit["feed_declaration"]
        assert declaration["endpoint_documentation_verified"] is False
        assert declaration["same_origin_declaration_verified"] is True
        assert declaration["external_documentation_verified"] is False
        assert declaration["external_documentation_url"] == documentation_url
        assert declaration["verification"]["status"] == "COMPANY_DECLARED"
        assert declaration["verification"]["precedence_tier"] == "PUBLIC_STRUCTURED_JSON"
        assert declaration["verification"]["precedence_order"] == 4
        assert declaration["verification"]["reasons"] == ["EXTERNAL_DOCUMENTATION_UNVERIFIED"]
    finally:
        store.engine.dispose()


def test_machine_readable_endpoint_declarations_remain_unverified_until_fetched():
    origin = "https://employer.example"
    feeds = machine_readable_job_endpoints(
        f"{origin}/careers",
        '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        '<link rel="alternate" type="application/feed+json" href="/jobs.json">',
        include_provenance=True,
    )
    assert [feed["strategy"] for feed in feeds] == ["PUBLIC_JSON", "RSS"]
    for feed in feeds:
        assert feed["declaration"]["endpoint_documentation_verified"] is False
        assert "verification" not in feed["declaration"]
