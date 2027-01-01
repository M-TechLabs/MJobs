"""MJ-REQ-070 (#71): invalid synthetic feeds fail closed and fall back cleanly.

All pages, feeds, documentation and job records are synthetic. Normal
(non-fixture) discovery uses one offline public client and a temporary SQLite
store; no external site, browser, provider or worker process is contacted.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import identity
from services.company_discovery.domains import record_company_domain
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.sources import list_company_source_view
from tests.integration.test_mj_req_018_strategy_precedence import (
    _OfflinePublicClient,
    _fixture_store,
    _forbid_browser,
)
from tests.integration.test_spine import PROFILE


ORIGIN = "https://employer.example"
HOMEPAGE = f"{ORIGIN}/"
CAREERS = f"{ORIGIN}/careers"
JSON_URL = f"{ORIGIN}/jobs.json"
RSS_URL = f"{ORIGIN}/jobs.rss"
ATOM_URL = f"{ORIGIN}/jobs.atom"
DOCS_URL = "https://developers.greenhouse.io/job-board.html"

INVALID_JSON_BODIES = {
    "duplicate-keys": (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/first",'
        '"url":"https://employer.example/jobs/second"}]}'
    ),
    "non-string-title": json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [{
            "title": 123,
            "url": f"{ORIGIN}/jobs/numeric-title",
        }],
    }),
    "overflowing-number": (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/overflow",'
        '"extra":1e999}]}'
    ),
    "excessive-nesting": (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer","url":"https://employer.example/jobs/deep",'
        '"extra":' + "[" * 5000 + "]" * 5000 + '}]}'
    ),
    "lone-surrogate": (
        '{"version":"https://jsonfeed.org/version/1.1","items":['
        '{"title":"Engineer\\ud800","url":"https://employer.example/jobs/surrogate"}]}'
    ),
}
VALID_JSON_BODY = json.dumps({
    "version": "https://jsonfeed.org/version/1.1",
    "items": [{
        "id": "json-1",
        "title": "Platform Engineer",
        "url": f"{ORIGIN}/jobs/json-1",
        "content_text": "Build Python services.",
    }],
})
VALID_ATOM_BODY = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
    "<id>atom-1</id><title>Platform Engineer</title>"
    f'<link rel="alternate" href="{ORIGIN}/jobs/atom-1"/>'
    "<summary>Build Python services.</summary>"
    "</entry></feed>"
)
INVALID_ATOM_BODY = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
    "<title>Platform Engineer</title><title>Other Engineer</title>"
    f'<link rel="alternate" href="{ORIGIN}/jobs/atom-1"/>'
    "</entry></feed>"
)
def _verified_company_store(tmp_path, name):
    store = _fixture_store(tmp_path, name, mode="PERSONAL")
    company_id = identity("company", "employer-example")
    with store.engine.begin() as connection:
        connection.execute(insert(m.companies).values(
            id=company_id,
            name="Employer Example",
            domain="employer.example",
        ))
    record_company_domain(
        store,
        company_id,
        "employer.example",
        "VERIFIED_EXISTING_DOMAIN",
        ["synthetic:verified-domain"],
    )
    return store, company_id


@pytest.mark.parametrize("invalid_body", INVALID_JSON_BODIES.values(),
                         ids=INVALID_JSON_BODIES.keys())
def test_invalid_documented_json_feed_falls_back_to_atom(
    tmp_path, monkeypatch, invalid_body,
):
    _forbid_browser(monkeypatch)
    documentation_fetches = []

    def fetch_documentation(url, _check):
        documentation_fetches.append(url)
        return SimpleNamespace(
            url=url,
            text="<html>Employer public job endpoints</html>",
        )

    monkeypatch.setattr(
        "services.company_discovery.flywheel._fetch_external_feed_documentation",
        fetch_documentation,
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">'
            f'<link rel="documentation" href="{DOCS_URL}">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: invalid_body,
        ATOM_URL: VALID_ATOM_BODY,
        f"{ORIGIN}/jobs/atom-1": "<h1>Platform Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        ATOM_URL: "application/atom+xml",
        f"{ORIGIN}/jobs/atom-1": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(tmp_path, "invalid-json-fallback.db")
    try:
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "rss"
        assert result["endpoint"] == ATOM_URL
        assert result["jobs_imported"] == 1
        assert result["feed_errors"] == [{
            "feed_index": 1,
            "strategy": "PUBLIC_JSON",
            "error_code": "SOURCE_UNAVAILABLE",
        }]
        assert client.requests[:3] == [HOMEPAGE, CAREERS, JSON_URL]
        assert documentation_fetches == [DOCS_URL]
        source, = list_company_source_view(
            store, PROFILE["id"], company_id=company_id,
        )
        assert source["provider"] == "rss"
        assert source["collection_strategy"] == "RSS"
        assert source["jobs_found"] == 1
        assert store.count("company_job_sources") == 1
    finally:
        store.engine.dispose()


def test_invalid_atom_feed_falls_back_to_structured_json_without_documentation(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/atom+xml" href="/jobs.atom">'
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        ATOM_URL: INVALID_ATOM_BODY,
        JSON_URL: VALID_JSON_BODY,
        f"{ORIGIN}/jobs/json-1": "<h1>Platform Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        ATOM_URL: "application/atom+xml",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/json-1": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(tmp_path, "invalid-atom-fallback.db")
    try:
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == JSON_URL
        assert result["jobs_imported"] == 1
        assert result["feed_errors"] == [{
            "feed_index": 1,
            "strategy": "RSS",
            "error_code": "SOURCE_UNAVAILABLE",
        }]
        assert client.requests[:3] == [HOMEPAGE, CAREERS, ATOM_URL]
        source, = list_company_source_view(
            store, PROFILE["id"], company_id=company_id,
        )
        assert source["provider"] == "json_feed"
        assert source["collection_strategy"] == "PUBLIC_JSON"
        assert source["jobs_found"] == 1
    finally:
        store.engine.dispose()


def test_invalid_rss_feed_only_is_refused_without_source_or_jobs(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    invalid_rss = (
        "<rss><channel><item><title>A</title><title>B</title>"
        f"<link>{ORIGIN}/jobs/rss-1</link>"
        "</item></channel></rss>"
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/rss+xml" href="/jobs.rss">'
            "<h1>Employer Example Careers</h1>"
        ),
        RSS_URL: invalid_rss,
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        RSS_URL: "application/rss+xml",
    })
    store, company_id = _verified_company_store(tmp_path, "invalid-rss-only.db")
    try:
        with pytest.raises(PublicFetchError) as raised:
            discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": HOMEPAGE},
                client,
                profile_id=PROFILE["id"],
            )
        assert raised.value.code == "COMPANY_ATS_REVIEW_REQUIRED"
        assert store.count("company_job_sources") == 0
        assert store.count("canonical_jobs") == 0
        with store.engine.connect() as connection:
            actions = list(connection.execute(select(m.audit.c.action).where(
                m.audit.c.action.in_((
                    "COMPANY_SOURCE_DISCOVERED",
                    "COMPANY_SOURCE_ENROLLED",
                )),
            )).scalars())
        assert actions == []
        assert client.requests == [HOMEPAGE, CAREERS, RSS_URL]
    finally:
        store.engine.dispose()


def test_malformed_feed_item_destination_is_skipped_without_failing_import(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    feed_body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "broken-ipv6",
                "title": "Broken Destination",
                "url": "http://[::1",
            },
            {
                "id": "broken-percent",
                "title": "Broken Percent",
                "url": f"{ORIGIN}/jobs/%GG",
            },
            {
                "id": "json-1",
                "title": "Platform Engineer",
                "url": f"{ORIGIN}/jobs/json-1",
                "content_text": "Build Python services.",
            },
        ],
    })
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: feed_body,
        f"{ORIGIN}/jobs/json-1": "<h1>Platform Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/json-1": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(
        tmp_path, "malformed-item-destination.db",
    )
    try:
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["provider"] == "json_feed"
        assert result["endpoint"] == JSON_URL
        assert result["jobs_enumerated"] == 3
        assert result["jobs_imported"] == 1
        source, = list_company_source_view(
            store, PROFILE["id"], company_id=company_id,
        )
        assert source["jobs_found"] == 1
        with store.engine.connect() as connection:
            routes = list(connection.execute(select(m.routes.c.url)).scalars())
            raw_rows = list(connection.execute(select(m.postings.c.raw)).scalars())
        assert routes == [f"{ORIGIN}/jobs/json-1"]
        assert all("http://[::1" not in str(raw) for raw in raw_rows)
        assert all("%GG" not in str(raw) for raw in raw_rows)
    finally:
        store.engine.dispose()


def test_valid_feed_jobs_read_back_on_subsequent_pages_with_mixed_destinations(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    feed_body = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "valid-1",
                "title": "Alpha Platform Engineer",
                "url": f"{ORIGIN}/jobs/json-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "invalid-ipv6",
                "title": "Broken Destination",
                "url": "http://[::1",
            },
            {
                "id": "valid-2",
                "title": "Beta Platform Engineer",
                "url": f"{ORIGIN}/jobs/json-2",
                "content_text": "Build Python services.",
            },
            {
                "id": "fallback-blank-url",
                "title": "Delta Fallback Engineer",
                "url": "   ",
                "external_url": f"{ORIGIN}/jobs/json-4",
                "content_text": "Build Python services.",
            },
            {
                "id": "invalid-control",
                "title": "Broken Control",
                "url": f"{ORIGIN}/jobs/json-bad\nSet-Cookie: x",
            },
            {
                "id": "valid-3",
                "title": "Gamma Platform Engineer",
                "url": f"{ORIGIN}/jobs/json-3",
                "content_text": "Build Python services.",
            },
            {
                "id": "fallback-invalid-primary",
                "title": "Epsilon Fallback Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/json-5",
                "content_text": "Build Python services.",
            },
            {
                "id": "invalid-both-destinations",
                "title": "Broken Both Destinations",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/%GG",
            },
        ],
    })
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: feed_body,
        f"{ORIGIN}/jobs/json-1": "<h1>Alpha Platform Engineer</h1>",
        f"{ORIGIN}/jobs/json-2": "<h1>Beta Platform Engineer</h1>",
        f"{ORIGIN}/jobs/json-3": "<h1>Gamma Platform Engineer</h1>",
        f"{ORIGIN}/jobs/json-4": "<h1>Delta Fallback Engineer</h1>",
        f"{ORIGIN}/jobs/json-5": "<h1>Epsilon Fallback Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/json-1": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/json-2": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/json-3": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/json-4": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/json-5": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(
        tmp_path, "feed-page-readback.db",
    )
    try:
        result = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert result["jobs_enumerated"] == 8
        assert result["jobs_imported"] == 5
        assert store.count("canonical_jobs") == 5
        assert store.count("job_postings") == 5
        assert store.count("posting_snapshots") == 5
        assert store.count("application_routes") == 5
        repeated = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert repeated["endpoint"] == JSON_URL
        assert repeated["jobs_enumerated"] == 8
        assert repeated["jobs_imported"] == 5
        assert store.count("canonical_jobs") == 5
        assert store.count("job_postings") == 5
        assert store.count("posting_snapshots") == 5
        assert store.count("application_routes") == 5
        assert store.count("company_job_sources") == 1
        source, = list_company_source_view(
            store, PROFILE["id"], company_id=company_id,
        )
        assert source["jobs_found"] == 5
        app = create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            first = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 3,
            })
            assert first.status_code == 200, first.text
            first_body = first.json()
            assert [row["title"] for row in first_body["jobs"]] == [
                "Alpha Platform Engineer",
                "Beta Platform Engineer",
                "Delta Fallback Engineer",
            ]
            first_ids = [row["id"] for row in first_body["jobs"]]
            assert first_body["has_more"] is True
            assert first_body["next_cursor"]
            retried_first = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 3,
            })
            assert retried_first.status_code == 200, retried_first.text
            assert [row["id"] for row in retried_first.json()["jobs"]] == first_ids
            second = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 3,
                "cursor": first_body["next_cursor"],
            })
            assert second.status_code == 200, second.text
            second_body = second.json()
            assert [row["title"] for row in second_body["jobs"]] == [
                "Epsilon Fallback Engineer",
                "Gamma Platform Engineer",
            ]
            second_ids = [row["id"] for row in second_body["jobs"]]
            assert set(first_ids).isdisjoint(second_ids)
            retried_second = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 3,
                "cursor": first_body["next_cursor"],
            })
            assert retried_second.status_code == 200, retried_second.text
            assert [row["id"] for row in retried_second.json()["jobs"]] == second_ids
            assert second_body["has_more"] is False
            assert second_body["next_cursor"] is None
    finally:
        store.engine.dispose()


def test_feed_page_retry_with_malformed_keys_does_not_duplicate_postings(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)

    def feed_body(identifier):
        return json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "items": [
                {
                    "id": identifier,
                    "title": "Alpha Fallback Engineer",
                    "url": "http://[::1",
                    "external_url": f"{ORIGIN}/jobs/retry-1",
                    "content_text": "Build Python services.",
                },
                {
                    "id": {"malformed": ["primary", "secondary"]},
                    "title": "Broken Both Destinations",
                    "url": "http://[::1",
                    "external_url": f"{ORIGIN}/jobs/%GG",
                    "content_text": "Should never import.",
                },
                {
                    "id": "valid-later",
                    "title": "Zulu Later Engineer",
                    "url": f"{ORIGIN}/jobs/retry-2",
                    "content_text": "Build Python services.",
                },
            ],
        })

    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: feed_body({"b": 2, "a": 1}),
        f"{ORIGIN}/jobs/retry-1": "<h1>Alpha Fallback Engineer</h1>",
        f"{ORIGIN}/jobs/retry-2": "<h1>Zulu Later Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/retry-1": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/retry-2": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(
        tmp_path, "feed-page-retry.db",
    )
    try:
        first = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert first["jobs_enumerated"] == 3
        assert first["jobs_imported"] == 2
        assert store.count("canonical_jobs") == 2
        assert store.count("job_postings") == 2
        assert store.count("posting_snapshots") == 2
        assert store.count("application_routes") == 2

        # Same page retried with semantically identical JSON object keys in a
        # different order: malformed identifiers must not create new postings.
        pages[JSON_URL] = feed_body({"a": 1, "b": 2})
        retry = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert retry["jobs_enumerated"] == 3
        assert retry["jobs_imported"] == 2
        assert store.count("canonical_jobs") == 2
        assert store.count("job_postings") == 2
        assert store.count("posting_snapshots") == 2
        assert store.count("application_routes") == 2
        source, = list_company_source_view(
            store, PROFILE["id"], company_id=company_id,
        )
        assert source["jobs_found"] == 2

        app = create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
            })
            assert page1.status_code == 200, page1.text
            page1_body = page1.json()
            assert [row["title"] for row in page1_body["jobs"]] == [
                "Alpha Fallback Engineer",
            ]
            assert [row["posting_count"] for row in page1_body["jobs"]] == [1]
            assert page1_body["has_more"] is True
            page2 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
                "cursor": page1_body["next_cursor"],
            })
            assert page2.status_code == 200, page2.text
            page2_body = page2.json()
            assert [row["title"] for row in page2_body["jobs"]] == [
                "Zulu Later Engineer",
            ]
            assert [row["posting_count"] for row in page2_body["jobs"]] == [1]
            assert page2_body["has_more"] is False
            retried_page2 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
                "cursor": page1_body["next_cursor"],
            })
            assert retried_page2.status_code == 200, retried_page2.text
            assert [
                row["id"] for row in retried_page2.json()["jobs"]
            ] == [row["id"] for row in page2_body["jobs"]]
    finally:
        store.engine.dispose()


def test_persisted_fallback_url_key_hands_off_to_restored_primary_id_on_retry(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    first_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": {"b": 2, "a": 1},
                "title": "Alpha Restored Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/restored-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/later-restored",
                "content_text": "Build Python services.",
            },
        ],
    })
    retry_same_destination = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "restored-role",
                "title": "Alpha Restored Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/restored-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/later-restored",
                "content_text": "Build Python services.",
            },
        ],
    })
    retry_alternate_destination = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "restored-role",
                "title": "Alpha Restored Engineer",
                "url": "   ",
                "external_url": f"{ORIGIN}/jobs/restored-2",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/later-restored",
                "content_text": "Build Python services.",
            },
        ],
    })
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: first_feed,
        f"{ORIGIN}/jobs/restored-1": "<h1>Alpha Restored Engineer</h1>",
        f"{ORIGIN}/jobs/restored-2": "<h1>Alpha Restored Engineer</h1>",
        f"{ORIGIN}/jobs/later-restored": "<h1>Zulu Later Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/restored-1": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/restored-2": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/later-restored": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(
        tmp_path, "fallback-url-key-handoff.db",
    )
    try:
        first = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert first["jobs_enumerated"] == 2
        assert first["jobs_imported"] == 2
        assert store.count("canonical_jobs") == 2
        assert store.count("job_postings") == 2
        assert store.count("posting_snapshots") == 2
        assert store.count("application_routes") == 2
        with store.engine.connect() as connection:
            persisted_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.requisition == f"{ORIGIN}/jobs/restored-1",
            )).scalar_one()
            persisted_posting_id = connection.execute(select(m.postings.c.id).where(
                m.postings.c.job_id == persisted_job_id,
            )).scalar_one()
            persisted_route = connection.execute(select(m.routes.c.url).where(
                m.routes.c.job_id == persisted_job_id,
            )).scalar_one()
        assert persisted_route == f"{ORIGIN}/jobs/restored-1"

        app = create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
            })
            assert page1.status_code == 200, page1.text
            page1_body = page1.json()
            assert [row["title"] for row in page1_body["jobs"]] == [
                "Alpha Restored Engineer",
            ]
            assert page1_body["jobs"][0]["id"] == persisted_job_id
            assert page1_body["jobs"][0]["application_url"] == (
                f"{ORIGIN}/jobs/restored-1"
            )
            cursor = page1_body["next_cursor"]
            assert cursor

            # Ordinary retry restores a valid primary ID while the fallback URL
            # key is already persisted: identity and destination stay stable.
            pages[JSON_URL] = retry_same_destination
            retry = discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": HOMEPAGE},
                client,
                profile_id=PROFILE["id"],
            )
            assert retry["jobs_enumerated"] == 2
            assert retry["jobs_imported"] == 2
            assert store.count("canonical_jobs") == 2
            assert store.count("job_postings") == 2
            assert store.count("posting_snapshots") == 3
            assert store.count("application_routes") == 2
            with store.engine.connect() as connection:
                job_id_after = connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.requisition == f"{ORIGIN}/jobs/restored-1",
                )).scalar_one()
                posting_id_after = connection.execute(select(m.postings.c.id).where(
                    m.postings.c.job_id == persisted_job_id,
                )).scalar_one()
                route_after = connection.execute(select(m.routes.c.url).where(
                    m.routes.c.job_id == persisted_job_id,
                )).scalar_one()
                snapshot_raw = list(connection.execute(
                    select(m.posting_snapshots.c.raw).where(
                        m.posting_snapshots.c.posting_id == persisted_posting_id,
                    ),
                ).scalars())
            assert job_id_after == persisted_job_id
            assert posting_id_after == persisted_posting_id
            assert route_after == f"{ORIGIN}/jobs/restored-1"
            assert len(snapshot_raw) == 2
            assert any("restored-role" in str(raw) for raw in snapshot_raw)
            source, = list_company_source_view(
                store, PROFILE["id"], company_id=company_id,
            )
            assert source["jobs_found"] == 2

            later_page = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
                "cursor": cursor,
            })
            assert later_page.status_code == 200, later_page.text
            assert [row["title"] for row in later_page.json()["jobs"]] == [
                "Zulu Later Engineer",
            ]
            assert later_page.json()["has_more"] is False

            # A distinct fallback destination on the next retry becomes a
            # distinct destination while the persisted job and history remain.
            pages[JSON_URL] = retry_alternate_destination
            alternate = discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": HOMEPAGE},
                client,
                profile_id=PROFILE["id"],
            )
            assert alternate["jobs_enumerated"] == 2
            assert alternate["jobs_imported"] == 2
            assert store.count("canonical_jobs") == 3
            assert store.count("job_postings") == 3
            assert store.count("posting_snapshots") == 4
            assert store.count("application_routes") == 3
            with store.engine.connect() as connection:
                job_ids = set(connection.execute(select(m.jobs.c.id)).scalars())
                route_urls = set(connection.execute(select(m.routes.c.url)).scalars())
                persisted_route_after = connection.execute(select(m.routes.c.url).where(
                    m.routes.c.job_id == persisted_job_id,
                )).scalar_one()
                persisted_snapshots = list(connection.execute(
                    select(m.posting_snapshots.c.raw).where(
                        m.posting_snapshots.c.posting_id == persisted_posting_id,
                    ),
                ).scalars())
                alternate_job = connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.requisition == f"{ORIGIN}/jobs/restored-2",
                )).scalar_one()
            assert persisted_job_id in job_ids
            assert alternate_job in job_ids
            assert persisted_route_after == f"{ORIGIN}/jobs/restored-1"
            assert route_urls == {
                f"{ORIGIN}/jobs/restored-1",
                f"{ORIGIN}/jobs/restored-2",
                f"{ORIGIN}/jobs/later-restored",
            }
            assert len(persisted_snapshots) == 2
            assert any("restored-role" in str(raw) for raw in persisted_snapshots)
            source, = list_company_source_view(
                store, PROFILE["id"], company_id=company_id,
            )
            assert source["jobs_found"] == 3

            final_page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
            })
            assert final_page1.status_code == 200, final_page1.text
            final_page1_body = final_page1.json()
            assert len(final_page1_body["jobs"]) == 2
            assert final_page1_body["has_more"] is True
            final_cursor = final_page1_body["next_cursor"]
            assert final_cursor
            final_page2 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": final_cursor,
            })
            assert final_page2.status_code == 200, final_page2.text
            final_page2_body = final_page2.json()
            assert [row["title"] for row in final_page2_body["jobs"]] == [
                "Zulu Later Engineer",
            ]
            all_final = final_page1_body["jobs"] + final_page2_body["jobs"]
            assert len({row["id"] for row in all_final}) == 3
            assert persisted_job_id in {row["id"] for row in all_final}
            assert alternate_job in {row["id"] for row in all_final}
            retried_final = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": final_cursor,
            })
            assert retried_final.status_code == 200, retried_final.text
            assert [
                row["id"] for row in retried_final.json()["jobs"]
            ] == [row["id"] for row in final_page2_body["jobs"]]
    finally:
        store.engine.dispose()


def test_reused_id_with_different_resolved_destinations_retains_later_pages(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    first_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "reused-role",
                "title": "Alpha First Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/retry-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/retry-2",
                "content_text": "Build Python services.",
            },
        ],
    })
    retry_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "reused-role",
                "title": "Alpha First Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/retry-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "reused-role",
                "title": "Alpha Second Engineer",
                "url": "   ",
                "external_url": f"{ORIGIN}/jobs/retry-3",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/retry-2",
                "content_text": "Build Python services.",
            },
        ],
    })
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: first_feed,
        f"{ORIGIN}/jobs/retry-1": "<h1>Alpha First Engineer</h1>",
        f"{ORIGIN}/jobs/retry-2": "<h1>Zulu Later Engineer</h1>",
        f"{ORIGIN}/jobs/retry-3": "<h1>Alpha Second Engineer</h1>",
    }
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        f"{ORIGIN}/jobs/retry-1": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/retry-2": "text/html; charset=utf-8",
        f"{ORIGIN}/jobs/retry-3": "text/html; charset=utf-8",
    })
    store, company_id = _verified_company_store(
        tmp_path, "reused-id-destinations.db",
    )
    try:
        first = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert first["jobs_enumerated"] == 2
        assert first["jobs_imported"] == 2
        assert store.count("canonical_jobs") == 2
        assert store.count("job_postings") == 2
        assert store.count("posting_snapshots") == 2
        with store.engine.connect() as connection:
            first_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.requisition == f"{ORIGIN}/jobs/retry-1",
            )).scalar_one()
            first_posting_id = connection.execute(select(m.postings.c.id).where(
                m.postings.c.job_id == first_job_id,
            )).scalar_one()

        app = create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
            })
            assert page1.status_code == 200, page1.text
            page1_body = page1.json()
            assert [row["title"] for row in page1_body["jobs"]] == [
                "Alpha First Engineer",
            ]
            first_page_url = page1_body["jobs"][0]["application_url"]
            first_page_id = page1_body["jobs"][0]["id"]
            assert first_page_id == first_job_id
            assert first_page_url == f"{ORIGIN}/jobs/retry-1"
            cursor_after_first = page1_body["next_cursor"]

            pages[JSON_URL] = retry_feed
            retry = discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": HOMEPAGE},
                client,
                profile_id=PROFILE["id"],
            )
            assert retry["jobs_enumerated"] == 3
            assert retry["jobs_imported"] == 3
            assert store.count("canonical_jobs") == 3
            assert store.count("job_postings") == 3
            assert store.count("posting_snapshots") == 3
            assert store.count("application_routes") == 3
            source, = list_company_source_view(
                store, PROFILE["id"], company_id=company_id,
            )
            assert source["jobs_found"] == 3
            with store.engine.connect() as connection:
                job_id_after = connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.requisition == f"{ORIGIN}/jobs/retry-1",
                )).scalar_one()
                posting_id_after = connection.execute(select(m.postings.c.id).where(
                    m.postings.c.job_id == first_job_id,
                )).scalar_one()
                route_url = connection.execute(select(m.routes.c.url).where(
                    m.routes.c.job_id == first_job_id,
                    m.routes.c.requisition == f"{ORIGIN}/jobs/retry-1",
                )).scalar_one()
                snapshot_raw = list(connection.execute(
                    select(m.posting_snapshots.c.raw).where(
                        m.posting_snapshots.c.posting_id == first_posting_id,
                    ),
                ).scalars())
                second_job = connection.execute(select(
                    m.jobs.c.id, m.routes.c.url,
                ).select_from(m.jobs.join(m.routes, m.routes.c.job_id == m.jobs.c.id)).where(
                    m.jobs.c.requisition == f"{ORIGIN}/jobs/retry-3",
                )).mappings().one()
                second_snapshot_raw = list(connection.execute(
                    select(m.posting_snapshots.c.raw).select_from(
                        m.posting_snapshots.join(
                            m.postings,
                            m.postings.c.id == m.posting_snapshots.c.posting_id,
                        )
                    ).where(m.postings.c.job_id == second_job["id"]),
                ).scalars())
            assert job_id_after == first_job_id
            assert posting_id_after == first_posting_id
            assert route_url == f"{ORIGIN}/jobs/retry-1"
            assert second_job["url"] == f"{ORIGIN}/jobs/retry-3"
            assert any(f"{ORIGIN}/jobs/retry-3" in str(raw) for raw in second_snapshot_raw)
            assert any(f"{ORIGIN}/jobs/retry-1" in str(raw) for raw in snapshot_raw)

            later_page = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": cursor_after_first,
            })
            assert later_page.status_code == 200, later_page.text
            later_body = later_page.json()
            assert [row["title"] for row in later_body["jobs"]] == [
                "Alpha Second Engineer",
                "Zulu Later Engineer",
            ]
            assert later_body["has_more"] is False
            retried_later = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": cursor_after_first,
            })
            assert retried_later.status_code == 200, retried_later.text
            assert [
                row["id"] for row in retried_later.json()["jobs"]
            ] == [row["id"] for row in later_body["jobs"]]
            first_page = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 1,
            })
            assert first_page.status_code == 200, first_page.text
            assert first_page.json()["jobs"][0]["id"] == first_page_id
            assert first_page.json()["jobs"][0]["application_url"] == (
                f"{ORIGIN}/jobs/retry-1"
            )
    finally:
        store.engine.dispose()


def test_prior_primary_id_posting_matches_later_alternate_destination(
    tmp_path, monkeypatch,
):
    _forbid_browser(monkeypatch)
    first_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "legacy-role",
                "title": "Alpha Legacy Engineer",
                "url": f"{ORIGIN}/jobs/legacy-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "separate-role",
                "title": "Beta Separate Engineer",
                "url": f"{ORIGIN}/jobs/separate-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/later-1",
                "content_text": "Build Python services.",
            },
        ],
    })
    retry_feed = json.dumps({
        "version": "https://jsonfeed.org/version/1.1",
        "items": [
            {
                "id": "legacy-role",
                "title": "Alpha Legacy Engineer",
                "url": "http://[::1",
                "external_url": f"{ORIGIN}/jobs/legacy-2",
                "content_text": "Build Python services.",
            },
            {
                "id": "separate-role",
                "title": "Beta Separate Engineer",
                "url": f"{ORIGIN}/jobs/separate-1",
                "content_text": "Build Python services.",
            },
            {
                "id": "valid-later",
                "title": "Zulu Later Engineer",
                "url": f"{ORIGIN}/jobs/later-1",
                "content_text": "Build Python services.",
            },
        ],
    })
    slug_urls = (
        f"{ORIGIN}/jobs/legacy-1",
        f"{ORIGIN}/jobs/legacy-2",
        f"{ORIGIN}/jobs/separate-1",
        f"{ORIGIN}/jobs/later-1",
    )
    pages = {
        HOMEPAGE: '<a href="/careers">Careers</a>',
        CAREERS: (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
            "<h1>Employer Example Careers</h1>"
        ),
        JSON_URL: first_feed,
    }
    for url in slug_urls:
        pages[url] = "<h1>Synthetic role page</h1>"
    client = _OfflinePublicClient(pages, media_types={
        HOMEPAGE: "text/html; charset=utf-8",
        CAREERS: "text/html; charset=utf-8",
        JSON_URL: "application/feed+json",
        **{url: "text/html; charset=utf-8" for url in slug_urls},
    })
    store, company_id = _verified_company_store(
        tmp_path, "primary-id-alternate-destination.db",
    )
    try:
        first = discover_company_source(
            store,
            {"company_name": "Employer Example", "company_website": HOMEPAGE},
            client,
            profile_id=PROFILE["id"],
        )
        assert first["jobs_enumerated"] == 3
        assert first["jobs_imported"] == 3
        assert store.count("canonical_jobs") == 3
        assert store.count("job_postings") == 3
        with store.engine.connect() as connection:
            legacy_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.requisition == "legacy-role",
            )).scalar_one()
            legacy_posting_id = connection.execute(select(m.postings.c.id).where(
                m.postings.c.job_id == legacy_job_id,
            )).scalar_one()
            legacy_route = connection.execute(select(m.routes.c.url).where(
                m.routes.c.job_id == legacy_job_id,
                m.routes.c.requisition == "legacy-role",
            )).scalar_one()
        assert legacy_route == f"{ORIGIN}/jobs/legacy-1"

        app = create_app(
            store, "http://127.0.0.1:1", tmp_path, operation_mode="PERSONAL",
        )
        with TestClient(app) as api:
            page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
            })
            assert page1.status_code == 200, page1.text
            page1_body = page1.json()
            assert [row["title"] for row in page1_body["jobs"]] == [
                "Alpha Legacy Engineer",
                "Beta Separate Engineer",
            ]
            page1_legacy_id = page1_body["jobs"][0]["id"]
            assert page1_legacy_id == legacy_job_id
            cursor = page1_body["next_cursor"]
            assert cursor

            pages[JSON_URL] = retry_feed
            retry = discover_company_source(
                store,
                {"company_name": "Employer Example", "company_website": HOMEPAGE},
                client,
                profile_id=PROFILE["id"],
            )
            assert retry["jobs_enumerated"] == 3
            assert retry["jobs_imported"] == 3
            assert store.count("canonical_jobs") == 4
            assert store.count("job_postings") == 4
            assert store.count("posting_snapshots") == 4
            assert store.count("application_routes") == 4
            with store.engine.connect() as connection:
                job_id_after = connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.requisition == "legacy-role",
                )).scalar_one()
                posting_id_after = connection.execute(select(m.postings.c.id).where(
                    m.postings.c.job_id == legacy_job_id,
                )).scalar_one()
                route_url = connection.execute(select(m.routes.c.url).where(
                    m.routes.c.job_id == legacy_job_id,
                    m.routes.c.requisition == "legacy-role",
                )).scalar_one()
                snapshot_raw = list(connection.execute(
                    select(m.posting_snapshots.c.raw).where(
                        m.posting_snapshots.c.posting_id == legacy_posting_id,
                    ),
                ).scalars())
                alternate_job = connection.execute(select(
                    m.jobs.c.id, m.routes.c.url,
                ).select_from(m.jobs.join(m.routes, m.routes.c.job_id == m.jobs.c.id)).where(
                    m.jobs.c.requisition == f"{ORIGIN}/jobs/legacy-2",
                )).mappings().one()
                alternate_snapshot_raw = list(connection.execute(
                    select(m.posting_snapshots.c.raw).select_from(
                        m.posting_snapshots.join(
                            m.postings,
                            m.postings.c.id == m.posting_snapshots.c.posting_id,
                        )
                    ).where(m.postings.c.job_id == alternate_job["id"]),
                ).scalars())
                requisitions = set(connection.execute(
                    select(m.jobs.c.requisition),
                ).scalars())
            assert job_id_after == legacy_job_id
            assert posting_id_after == legacy_posting_id
            assert route_url == f"{ORIGIN}/jobs/legacy-1"
            assert any(f"{ORIGIN}/jobs/legacy-1" in str(raw) for raw in snapshot_raw)
            assert not any(f"{ORIGIN}/jobs/legacy-2" in str(raw) for raw in snapshot_raw)
            assert alternate_job["url"] == f"{ORIGIN}/jobs/legacy-2"
            assert any(
                f"{ORIGIN}/jobs/legacy-2" in str(raw)
                for raw in alternate_snapshot_raw
            )
            assert requisitions == {
                "legacy-role",
                "separate-role",
                "valid-later",
                f"{ORIGIN}/jobs/legacy-2",
            }
            source, = list_company_source_view(
                store, PROFILE["id"], company_id=company_id,
            )
            assert source["jobs_found"] == 4

            page1 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
            })
            assert page1.status_code == 200, page1.text
            page1_body = page1.json()
            assert len(page1_body["jobs"]) == 2
            assert page1_body["has_more"] is True
            cursor = page1_body["next_cursor"]
            assert cursor
            page2 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": cursor,
            })
            assert page2.status_code == 200, page2.text
            page2_body = page2.json()
            assert len(page2_body["jobs"]) == 2
            assert page2_body["has_more"] is False
            all_rows = page1_body["jobs"] + page2_body["jobs"]
            assert len({row["id"] for row in all_rows}) == 4
            assert sorted(row["title"] for row in all_rows) == [
                "Alpha Legacy Engineer",
                "Alpha Legacy Engineer",
                "Beta Separate Engineer",
                "Zulu Later Engineer",
            ]
            assert sorted(row["application_url"] for row in all_rows) == sorted([
                f"{ORIGIN}/jobs/legacy-1",
                f"{ORIGIN}/jobs/legacy-2",
                f"{ORIGIN}/jobs/separate-1",
                f"{ORIGIN}/jobs/later-1",
            ])
            retried_page2 = api.get("/jobs", params={
                "profile_id": PROFILE["id"], "sort": "title", "limit": 2,
                "cursor": cursor,
            })
            assert retried_page2.status_code == 200, retried_page2.text
            assert [
                row["id"] for row in retried_page2.json()["jobs"]
            ] == [row["id"] for row in page2_body["jobs"]]
    finally:
        store.engine.dispose()
