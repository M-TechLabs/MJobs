"""MJ-REQ-018: documented structured endpoint versus browser fallback decision.

Uses a synthetic loopback employer origin, fake in-memory HTTP responses and a
fail-closed browser construction guard. No real site, browser, provider, OCR,
network socket or external submission is used.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import HTTPStatusError
from services.company_discovery.sources import list_company_job_sources
from services.discovery.sources.strategy_decision import (
    configured_browser_fallback,
    decide_source_collection,
)
from tests.integration.test_spine import PROFILE

ORIGIN = "http://127.0.0.1:8765"
HOME = f"{ORIGIN}/"
CAREERS = f"{ORIGIN}/careers"
RSS_URL = f"{ORIGIN}/jobs.xml"
JSON_FEED_URL = f"{ORIGIN}/z-jobs.json"
RSS_COMPARE_URL = f"{ORIGIN}/a-jobs.xml"
DOCUMENTATION_URL = "https://docs.github.com/en/rest/activity/feeds"
TENANT = "loopback-employer"

RSS_BODY = (
    "<rss version='2.0'><channel><item>"
    "<guid>loopback-rss-1</guid><title>Systems Engineer</title>"
    f"<link>{ORIGIN}/jobs/rss-1</link>"
    "<description>Build Python systems.</description>"
    "</item></channel></rss>"
)
JSON_FEED_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "loopback-json-1",
        "title": "Platform Engineer",
        "url": f"{ORIGIN}/jobs/json-1",
        "content_text": "Build structured Python services.",
    }],
})
RSS_COMPARE_BODY = (
    "<rss version='2.0'><channel><item>"
    "<guid>loopback-rss-compare-1</guid><title>RSS Compare Engineer</title>"
    f"<link>{ORIGIN}/jobs/rss-compare-1</link>"
    "<description>Compare RSS against a documented feed.</description>"
    "</item></channel></rss>"
)


def _fixture_store(tmp_path, name: str) -> Store:
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(PROFILE)
    return store


def _forbid_browser(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise AssertionError(
            "BrowserCollection must not be constructed for a clean structured endpoint",
        )

    monkeypatch.setattr("services.discovery.sources.browser.BrowserCollection", _fail)
    monkeypatch.setattr("services.discovery.sources.registry._browser_factory", _fail)
    monkeypatch.setattr("services.discovery.sources.browser_runtime.bounded_playwright", _fail)
    monkeypatch.setattr("services.applications.form_ocr.recognize_source_image", _fail)


class _OfflineClient:
    bounded_redirects = True
    fixture_only = True

    def __init__(self, pages, *, statuses=None, media_types=None):
        self.pages = dict(pages)
        self.statuses = dict(statuses or {})
        self.media_types = dict(media_types or {})
        self.requests = []

    def allowed(self, url):
        return str(url).startswith(ORIGIN + "/")

    def get(self, url):
        self.requests.append(url)
        if url in self.statuses:
            raise HTTPStatusError(self.statuses[url], final_url=url)
        if url not in self.pages:
            raise HTTPStatusError(404, final_url=url)
        return SimpleNamespace(
            url=url,
            text=self.pages[url],
            headers={
                "content-type": self.media_types.get(
                    url, "text/html; charset=utf-8",
                ),
            },
        )


def _configure_loopback_browser(monkeypatch):
    monkeypatch.setenv(
        "MJOBS_BROWSER_COLLECTION_ORIGINS",
        json.dumps({TENANT: ORIGIN}),
    )


def test_structured_feed_bypasses_configured_browser_fallback_on_loopback_source(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    _configure_loopback_browser(monkeypatch)
    store = _fixture_store(tmp_path, "structured-first-loopback.db")
    client = _OfflineClient({
        HOME: '<html><body><a href="/careers">Careers</a></body></html>',
        CAREERS: (
            "<html><head>"
            '<link rel="alternate" type="application/rss+xml" title="Jobs" href="/jobs.xml">'
            "</head><body><h1>Careers</h1></body></html>"
        ),
        RSS_URL: RSS_BODY,
    }, media_types={RSS_URL: "application/rss+xml"})
    try:
        result = discover_company_source(
            store,
            {"company_name": "Loopback Employer", "company_website": HOME},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "rss"
        assert result["endpoint"] == RSS_URL
        assert result["jobs_imported"] == 1
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "FEED",
            "precedence_tier": "RSS_ATOM",
            "precedence_order": 3,
            "documented": False,
        }
        assert decision["selected_from"] == "CANDIDATE"
        assert decision["structured_endpoint_present"] is True
        assert decision["browser_fallback"] == {
            "configured": True,
            "eligible": False,
            "selected": False,
            "reason": "STRUCTURED_ENDPOINT_PRESENT",
        }
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert [(row["provider"], row["collection_strategy"], row["endpoint"])
                for row in sources] == [("rss", "RSS", RSS_URL)]
        assert client.requests == [HOME, CAREERS, RSS_URL]
        assert configured_browser_fallback(ORIGIN)["tenant"] == TENANT
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "configured",
    [
        json.dumps({TENANT: ORIGIN, "second-tenant": ORIGIN}),
        (
            f'{{"{TENANT}": "https://other.example", '
            f'"{TENANT}": "{ORIGIN}"}}'
        ),
    ],
    ids=["ambiguous-two-tenants", "duplicate-tenant-key"],
)
def test_ambiguous_browser_origin_configuration_fails_closed_without_fallback(
    tmp_path, monkeypatch, configured,
):
    _forbid_browser(monkeypatch)
    monkeypatch.setenv("MJOBS_BROWSER_COLLECTION_ORIGINS", configured)
    assert configured_browser_fallback(ORIGIN)["available"] is False
    store = _fixture_store(tmp_path, "ambiguous-browser-config-loopback.db")
    try:
        pages = {
            HOME: '<html><body><a href="/careers">Careers</a></body></html>',
            CAREERS: (
                "<html><head>"
                '<link rel="alternate" type="application/rss+xml" title="Jobs" href="/jobs.xml">'
                "</head><body><h1>Careers</h1></body></html>"
            ),
        }
        with pytest.raises(ValueError, match="^COMPANY_ATS_REVIEW_REQUIRED$"):
            discover_company_source(
                store,
                {"company_name": "Loopback Employer", "company_website": HOME},
                _OfflineClient(pages, statuses={RSS_URL: 404}),
                profile_id=PROFILE["id"],
            )
        assert store.count("job_postings") == 0
        with store.engine.connect() as connection:
            assert connection.execute(select(m.company_sources)).all() == []
    finally:
        store.engine.dispose()


def test_documented_json_feed_outranks_rss_and_browser_fallback(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    _configure_loopback_browser(monkeypatch)
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        lambda url, _check: SimpleNamespace(
            url=url,
            text=f'<a href="{JSON_FEED_URL}">Employer public job feed</a>',
        ),
    )
    store = _fixture_store(tmp_path, "documented-json-first-loopback.db")
    client = _OfflineClient({
        HOME: '<html><body><a href="/careers">Careers</a></body></html>',
        CAREERS: (
            "<html><head>"
            '<link rel="alternate" type="application/rss+xml" title="Jobs" href="/a-jobs.xml">'
            '<link rel="alternate" type="application/feed+json" title="Jobs" href="/z-jobs.json">'
            f'<link rel="documentation" href="{DOCUMENTATION_URL}">'
            "</head><body><h1>Careers</h1></body></html>"
        ),
        JSON_FEED_URL: JSON_FEED_BODY,
        RSS_COMPARE_URL: RSS_COMPARE_BODY,
    }, media_types={
        JSON_FEED_URL: "application/feed+json; charset=utf-8",
        RSS_COMPARE_URL: "application/rss+xml; charset=utf-8",
    })
    try:
        result = discover_company_source(
            store,
            {"company_name": "Loopback Employer", "company_website": HOME},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["endpoint"] == JSON_FEED_URL
        assert result["provider"] == "json_feed"
        decision = result["strategy_decision"]
        assert decision["selected"] == {
            "strategy": "PUBLIC_JSON",
            "precedence_tier": "DOCUMENTED_PUBLIC_FEED",
            "precedence_order": 2,
            "documented": True,
        }
        assert decision["browser_fallback"]["configured"] is True
        assert decision["browser_fallback"]["selected"] is False
        assert decision["browser_fallback"]["reason"] == "STRUCTURED_ENDPOINT_PRESENT"
        assert client.requests.count(JSON_FEED_URL) == 1
        assert client.requests.count(RSS_COMPARE_URL) == 1
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert {(row["endpoint"], row["collection_strategy"]) for row in sources} == {
            (JSON_FEED_URL, "PUBLIC_JSON"),
            (RSS_COMPARE_URL, "RSS"),
        }
    finally:
        store.engine.dispose()


def test_no_structured_endpoint_selects_configured_browser_fallback_or_fails_closed(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, "browser-fallback-required-loopback.db")
    try:
        pages = {
            HOME: '<html><body><a href="/careers">Careers</a></body></html>',
            CAREERS: (
                "<html><head>"
                '<link rel="alternate" type="application/rss+xml" title="Jobs" href="/jobs.xml">'
                "</head><body><h1>Careers</h1></body></html>"
            ),
        }
        _configure_loopback_browser(monkeypatch)
        with pytest.raises(ValueError, match="^COMPANY_BROWSER_FALLBACK_REQUIRED$"):
            discover_company_source(
                store,
                {"company_name": "Loopback Employer", "company_website": HOME},
                _OfflineClient(pages, statuses={RSS_URL: 404}),
                profile_id=PROFILE["id"],
            )
        assert store.count("job_postings") == 0
        with store.engine.connect() as connection:
            assert connection.execute(select(m.company_sources)).all() == []

        monkeypatch.delenv("MJOBS_BROWSER_COLLECTION_ORIGINS", raising=False)
        with pytest.raises(ValueError, match="^COMPANY_ATS_REVIEW_REQUIRED$"):
            discover_company_source(
                store,
                {"company_name": "Loopback Employer", "company_website": HOME},
                _OfflineClient(pages, statuses={RSS_URL: 404}),
                profile_id=PROFILE["id"],
            )
        with store.engine.connect() as connection:
            assert connection.execute(select(m.company_sources)).all() == []
        decision = decide_source_collection(
            (),
            browser_fallback=configured_browser_fallback(ORIGIN, environ={}),
        )
        assert decision["selected"] is None
        assert decision["browser_fallback"]["selected"] is False
        assert decision["browser_fallback"]["reason"] == "BROWSER_ORIGIN_UNCONFIGURED"
    finally:
        store.engine.dispose()


def test_ambiguous_ats_review_is_not_replaced_by_configured_browser_fallback(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    _configure_loopback_browser(monkeypatch)
    assert configured_browser_fallback(ORIGIN)["available"] is True
    store = _fixture_store(tmp_path, "ambiguous-ats-browser-fallback-loopback.db")
    try:
        pages = {
            HOME: '<html><body><a href="/careers">Careers</a></body></html>',
            CAREERS: (
                '<div data-ats-provider="greenhouse"></div>'
                '<div data-ats-provider="workday"></div>'
            ),
        }
        with pytest.raises(ValueError, match="^COMPANY_ATS_REVIEW_REQUIRED$"):
            discover_company_source(
                store,
                {"company_name": "Loopback Employer", "company_website": HOME},
                _OfflineClient(pages),
                profile_id=PROFILE["id"],
            )
        assert store.count("job_postings") == 0
        with store.engine.connect() as connection:
            assert connection.execute(select(m.company_sources)).all() == []
    finally:
        store.engine.dispose()
