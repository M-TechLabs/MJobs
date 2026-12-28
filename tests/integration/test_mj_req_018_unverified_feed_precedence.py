"""MJ-REQ-018 (#19): an unverified feed declaration stays below RSS/Atom.

All employer pages, feeds, documentation responses and transports are synthetic.
No network, browser, provider call or OCR runtime is used.
"""
from __future__ import annotations

import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import HTTPStatusError, PublicCompanyClient, PublicFetchError
from services.company_discovery.sources import list_company_job_sources, upsert_company_job_source
from tests.integration.test_spine import PROFILE


ORIGIN = "https://employer.example"
HOME = f"{ORIGIN}/"
CAREERS = f"{ORIGIN}/careers"
# The JSON URL sorts before both feed URLs. Its declared feed+json media type
# is only a company declaration, so without a verified external documentation
# reference it is public structured JSON (rung 4), below RSS/Atom (rung 3).
JSON_URL = f"{ORIGIN}/a-jobs.json"
ATOM_URL = f"{ORIGIN}/jobs.atom"
RSS_URL = f"{ORIGIN}/jobs.rss"
DOCUMENTATION_URL = "https://docs.github.com/en/rest/activity/feeds"

JSON_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "json-1",
        "title": "JSON Role",
        "url": f"{ORIGIN}/jobs/json-1",
        "content_text": "Build synthetic JSON services.",
    }],
})
ATOM_BODY = (
    '<feed xmlns="http://www.w3.org/2005/Atom">'
    "<entry><title>Atom Role</title>"
    f'<link rel="alternate" type="text/html" href="{ORIGIN}/jobs/atom-1"/>'
    "</entry></feed>"
)
RSS_BODY = (
    '<rss version="2.0"><channel><item>'
    "<guid>rss-1</guid><title>RSS Role</title>"
    f"<link>{ORIGIN}/jobs/rss-1</link>"
    "<description>Build synthetic RSS services.</description>"
    "</item></channel></rss>"
)


def _fixture_store(tmp_path, name, *, mode="FIXTURE"):
    store = Store(f"sqlite:///{(tmp_path / name).as_posix()}")
    store.migrate()
    store.bind_workspace_mode(mode)
    store.save_profile(PROFILE)
    return store


def _forbid_browser(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise AssertionError("BrowserCollection must not be constructed for structured feeds")

    monkeypatch.setattr("services.discovery.sources.browser.BrowserCollection", _fail)
    monkeypatch.setattr("services.discovery.sources.registry._browser_factory", _fail)


class _OfflineClient:
    bounded_redirects = True
    fixture_only = True

    def __init__(self, pages, media_types):
        self.pages = pages
        self.media_types = dict(media_types)
        self.requests = []

    def allowed(self, url):
        return url.startswith(ORIGIN + "/")

    def get(self, url):
        self.requests.append(url)
        if url not in self.pages:
            raise HTTPStatusError(404, final_url=url)
        return SimpleNamespace(
            url=url,
            text=self.pages[url],
            headers={"content-type": self.media_types.get(url, "text/html; charset=utf-8")},
        )


def _pages(*, documentation_url=None, include_rss=False, include_atom=True):
    head = (
        "<html><head>"
        '<link rel="alternate" type="application/feed+json" href="/a-jobs.json">'
    )
    if include_atom:
        head += '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">'
    if include_rss:
        head += '<link rel="alternate" type="application/rss+xml" href="/jobs.rss">'
    if documentation_url:
        head += f'<link rel="documentation" href="{documentation_url}">'
    head += "</head><body><h1>Open jobs</h1></body></html>"
    pages = {
        HOME: '<html><body><a href="/careers">Careers</a></body></html>',
        CAREERS: head,
        JSON_URL: JSON_BODY,
        ATOM_URL: ATOM_BODY,
        f"{ORIGIN}/jobs/json-1": "<html><body>JSON job detail</body></html>",
        f"{ORIGIN}/jobs/atom-1": "<html><body>Atom job detail</body></html>",
    }
    if include_rss:
        pages[RSS_URL] = RSS_BODY
        pages[f"{ORIGIN}/jobs/rss-1"] = "<html><body>RSS job detail</body></html>"
    return pages


def test_unverified_explicit_json_feed_does_not_outrank_atom(tmp_path, monkeypatch):
    _forbid_browser(monkeypatch)
    store = _fixture_store(tmp_path, "unverified-json-atom.db")
    try:
        client = _OfflineClient(
            _pages(),
            {
                JSON_URL: "application/feed+json; charset=utf-8",
                ATOM_URL: "application/atom+xml; charset=utf-8",
            },
        )
        result = discover_company_source(
            store,
            {"company_name": "Example Employer", "company_website": HOME},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["endpoint"] == ATOM_URL
        assert result["provider"] == "rss"
        assert client.requests == [HOME, CAREERS, ATOM_URL, JSON_URL]
        assert client.requests.index(ATOM_URL) < client.requests.index(JSON_URL)
        assert client.requests.count(ATOM_URL) == 1
        assert client.requests.count(JSON_URL) == 1
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert {(row["endpoint"], row["collection_strategy"]) for row in sources} == {
            (ATOM_URL, "RSS"),
            (JSON_URL, "PUBLIC_JSON"),
        }
        with store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).scalars().all()
        json_audit = next(row for row in audits if row.get("endpoint") == JSON_URL)
        assert json_audit["feed_declaration"]["verification"]["precedence_tier"] == (
            "PUBLIC_STRUCTURED_JSON"
        )
        assert json_audit["feed_declaration"]["verification"]["precedence_order"] == 4
    finally:
        store.engine.dispose()


def test_failed_documentation_fetch_keeps_explicit_json_feed_below_rss(
    tmp_path, monkeypatch
):
    _forbid_browser(monkeypatch)
    attempted = []

    def fail_documentation(url, _check):
        attempted.append(url)
        raise ValueError("COMPANY_DISCOVERY_URL_BLOCKED")

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fail_documentation,
    )
    store = _fixture_store(tmp_path, "failed-docs-json-rss.db")
    try:
        client = _OfflineClient(
            _pages(documentation_url=DOCUMENTATION_URL, include_rss=True),
            {
                JSON_URL: "application/feed+json; charset=utf-8",
                ATOM_URL: "application/atom+xml; charset=utf-8",
                RSS_URL: "application/rss+xml; charset=utf-8",
            },
        )
        result = discover_company_source(
            store,
            {"company_name": "Example Employer", "company_website": HOME},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["endpoint"] == ATOM_URL
        assert result["provider"] == "rss"
        assert attempted and set(attempted) == {DOCUMENTATION_URL}
        assert len(attempted) == 1
        assert client.requests == [
            HOME, CAREERS, JSON_URL, ATOM_URL, RSS_URL,
        ]
        assert client.requests.index(JSON_URL) < client.requests.index(ATOM_URL)
        assert client.requests.count(ATOM_URL) == 1
        assert client.requests.count(RSS_URL) == 1
        assert client.requests.count(JSON_URL) == 1
        sources = list_company_job_sources(store, result["company"]["company_id"])
        assert {(row["endpoint"], row["collection_strategy"]) for row in sources} == {
            (RSS_URL, "RSS"),
            (JSON_URL, "PUBLIC_JSON"),
        }
        with store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
            )).scalars().all()
        orders = {
            row["endpoint"]: row["feed_declaration"]["verification"]["precedence_order"]
            for row in audits
        }
        assert orders[JSON_URL] == 4
        assert orders[ATOM_URL] == 3
        assert orders[RSS_URL] == 3
    finally:
        store.engine.dispose()


def test_verified_documented_json_feed_still_outranks_atom(tmp_path, monkeypatch):
    _forbid_browser(monkeypatch)
    fetched_documentation = []
    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        lambda url, _check: (
            fetched_documentation.append(url)
            or SimpleNamespace(
                url=url,
                text=f'<html><a href="{JSON_URL}">Employer public JSON feed</a></html>',
            )
        ),
    )
    store = _fixture_store(tmp_path, "verified-json-atom.db")
    try:
        client = _OfflineClient(
            _pages(documentation_url=DOCUMENTATION_URL),
            {
                JSON_URL: "application/feed+json; charset=utf-8",
                ATOM_URL: "application/atom+xml; charset=utf-8",
            },
        )
        result = discover_company_source(
            store,
            {"company_name": "Example Employer", "company_website": HOME},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["endpoint"] == JSON_URL
        assert result["provider"] == "json_feed"
        assert len(fetched_documentation) == 1
        assert client.requests == [HOME, CAREERS, JSON_URL, ATOM_URL]
        assert client.requests.index(JSON_URL) < client.requests.index(ATOM_URL)
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "reviewed_json,retained_endpoint,proposed_endpoint",
    [
        (False, f"{ORIGIN}/old-jobs.rss", RSS_URL),
        (False, RSS_URL, None),
        (True, RSS_URL, JSON_URL),
    ],
    ids=["rss-migration-review", "unchanged-rss", "documented-json-migration-review"],
)
def test_retained_source_uses_final_feed_precedence(
    tmp_path, monkeypatch, reviewed_json, retained_endpoint, proposed_endpoint,
):
    _forbid_browser(monkeypatch)
    documentation_requests = []

    def fetch_documentation(url, _check):
        documentation_requests.append(url)
        if not reviewed_json:
            raise PublicFetchError("COMPANY_DISCOVERY_URL_BLOCKED")
        return SimpleNamespace(url=url, text=f'<a href="{JSON_URL}">Public feed</a>')

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    store = _fixture_store(tmp_path, "retained-source.db", mode="PERSONAL")
    try:
        company_name = "Example Employer"
        company_id = identity("public-company-origin", ORIGIN)
        with store.engine.begin() as connection:
            upsert(connection, m.companies, dict(id=company_id, name=company_name, domain=""))
        record_company_domain(store, company_id, "employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic ownership evidence"])
        source = upsert_company_job_source(
            store, company_id=company_id, provider="rss", tenant_identifier=company_id,
            career_url=CAREERS, feed_url=retained_endpoint, collection_strategy="RSS",
            confidence=0.88, enabled=True,
        )
        offline = _OfflineClient(
            _pages(documentation_url=DOCUMENTATION_URL, include_rss=True, include_atom=False),
            {JSON_URL: "application/feed+json", RSS_URL: "application/rss+xml"},
        )
        def rediscover():
            with closing(PublicCompanyClient(HOME)) as client:
                monkeypatch.setattr(client, "get", offline.get)
                return discover_company_source(
                    store, {"company_name": company_name, "company_website": HOME}, client,
                    profile_id=PROFILE["id"], preserve_source_id=source["id"],
                )

        if proposed_endpoint is None:
            result = rediscover()
            assert result["company_source_id"] == source["id"]
            assert result["endpoint"] == RSS_URL
            assert result["jobs_imported"] == 1
        else:
            with pytest.raises(PublicFetchError, match="COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED"):
                rediscover()

        with store.engine.connect() as connection:
            audits = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == source["id"],
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW",
            )).scalars().all()
        if proposed_endpoint is None:
            assert audits == []
        else:
            proposal, = audits
            assert proposal["endpoint"] == proposed_endpoint
            assert proposal["previous_endpoint"] == retained_endpoint
            assert proposal["identity_authorization"] == "VERIFIED_DOMAIN_MATCH"
            assert store.count("canonical_jobs") == 0
        retained, = list_company_job_sources(store, company_id)
        assert (retained["id"], retained["endpoint"], retained["enabled"]) == (
            source["id"], retained_endpoint, True,
        )
        expected_fetches = [HOME, CAREERS, JSON_URL]
        if not reviewed_json:
            expected_fetches.append(RSS_URL)
        assert offline.requests[:len(expected_fetches)] == expected_fetches
        if reviewed_json:
            assert RSS_URL not in offline.requests
        assert documentation_requests == [DOCUMENTATION_URL]
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("failure", ["http-404", "malformed"])
def test_failed_feed_does_not_fetch_declared_documentation(
    tmp_path, monkeypatch, failure
):
    _forbid_browser(monkeypatch)
    attempted = []

    def documentation_must_not_run(url, _check):
        attempted.append(url)
        raise AssertionError("documentation must not be fetched for a failed feed")

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        documentation_must_not_run,
    )
    store = _fixture_store(tmp_path, f"failed-feed-docs-{failure}.db")
    try:
        pages = _pages(documentation_url=DOCUMENTATION_URL)
        pages.pop(ATOM_URL)
        pages[CAREERS] = pages[CAREERS].replace(
            '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">', "",
        )
        if failure == "http-404":
            pages.pop(JSON_URL)
        else:
            pages[JSON_URL] = "{not-json"
        client = _OfflineClient(
            pages,
            {
                JSON_URL: "application/feed+json; charset=utf-8",
            },
        )
        with pytest.raises((ValueError, PublicFetchError)):
            discover_company_source(
                store,
                {"company_name": "Example Employer", "company_website": HOME},
                client,
                profile_id=PROFILE["id"],
            )
        assert attempted == []
        assert client.requests == [HOME, CAREERS, JSON_URL]
    finally:
        store.engine.dispose()


def test_all_failed_feeds_share_documentation_without_fetching_it(
    tmp_path, monkeypatch
):
    _forbid_browser(monkeypatch)
    attempted = []

    def documentation_must_not_run(url, _check):
        attempted.append(url)
        raise AssertionError("documentation must not be fetched for failed feeds")

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        documentation_must_not_run,
    )
    store = _fixture_store(tmp_path, "all-failed-feeds-docs.db")
    try:
        pages = _pages(documentation_url=DOCUMENTATION_URL)
        pages.pop(JSON_URL)
        pages.pop(ATOM_URL)
        client = _OfflineClient(
            pages,
            {
                JSON_URL: "application/feed+json; charset=utf-8",
                ATOM_URL: "application/atom+xml; charset=utf-8",
            },
        )
        with pytest.raises((ValueError, PublicFetchError)):
            discover_company_source(
                store,
                {"company_name": "Example Employer", "company_website": HOME},
                client,
                profile_id=PROFILE["id"],
            )
        assert attempted == []
        assert client.requests == [HOME, CAREERS, JSON_URL, ATOM_URL]
    finally:
        store.engine.dispose()
