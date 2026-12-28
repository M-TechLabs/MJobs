"""Offline production-flow regressions for structured company source choices."""
import json

import pytest
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import HTTPStatusError
from services.company_discovery.sources import list_company_job_sources
from workers.operations import OperationCancelled


CAREERS = "https://employer.example/careers"
JSON_URL = f"{CAREERS}/jobs.json"
RSS_URL = f"{CAREERS}/jobs.xml"
HTML = f'''<html><head><title>Example employer careers</title>
<link rel="alternate" type="application/rss+xml" href="{RSS_URL}" title="Jobs feed">
<link rel="alternate" type="application/feed+json" href="{JSON_URL}" title="Job openings">
</head><body><h1>Example employer careers</h1></body></html>'''


class Response:
    def __init__(self, url, text):
        self.url = url
        self.text = text


class RecordingClient:
    fixture_only = True
    bounded_redirects = True

    def __init__(self, missing=(), statuses=None):
        self.requests = []
        self.missing = set(missing)
        self.statuses = dict(statuses or {})
        self.bodies = {
            CAREERS: HTML,
            JSON_URL: json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [
                {"id": "json-1", "title": "Python Engineer", "url": f"{CAREERS}/json-1"},
            ]}),
            RSS_URL: '<rss><channel><item><title>Data Engineer</title>'
                     f'<link>{CAREERS}/rss-1</link></item></channel></rss>',
        }

    def allowed(self, url):
        return url in self.bodies

    def get(self, url):
        self.requests.append(url)
        if url in self.statuses:
            raise HTTPStatusError(self.statuses[url], final_url=url)
        if url in self.missing:
            raise ValueError("synthetic endpoint unavailable")
        return Response(url, self.bodies[url])


def test_discovery_enrolls_each_distinct_structured_feed_without_browser_fallback(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice.db').as_posix()}")
    store.migrate()
    client = RecordingClient()
    try:
        result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, client)

        feeds = list_company_job_sources(store, result["company"]["company_id"])
        assert {row["endpoint"] for row in feeds} == {JSON_URL, RSS_URL}
        assert {row["collection_strategy"] for row in feeds} == {"PUBLIC_JSON", "RSS"}
        assert len({row["id"] for row in feeds}) == 2
        assert client.requests == [CAREERS, RSS_URL, JSON_URL]
        assert result["endpoint"] == RSS_URL

        repeated = RecordingClient()
        repeated_result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, repeated)
        refreshed = list_company_job_sources(store, result["company"]["company_id"])
        assert {row["id"] for row in refreshed} == {row["id"] for row in feeds}
        assert repeated_result["endpoint"] == RSS_URL
        assert repeated.requests == [CAREERS, RSS_URL, JSON_URL]
    finally:
        store.engine.dispose()


def test_discovery_keeps_user_feed_controls_and_skips_only_unavailable_sibling(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-controls.db').as_posix()}")
    store.migrate()
    client = RecordingClient()
    try:
        result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, client)
        selected_id = result["company_source_id"]
        rss_source_id = selected_id
        json_source_id = next(row["id"] for row in list_company_job_sources(
            store, result["company"]["company_id"]) if row["id"] != rss_source_id)
        with store.engine.begin() as connection:
            for source_id, enabled, priority in ((rss_source_id, False, "USER_PINNED"),
                                                  (json_source_id, True, "HIGH")):
                connection.execute(update(m.company_sources).where(
                    m.company_sources.c.id == source_id,
                ).values(enabled=enabled, priority=priority, origin="USER_WATCHED"))

        second_client = RecordingClient()
        discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, second_client)

        with store.engine.connect() as connection:
            selected = {row["id"]: row for row in connection.execute(select(m.company_sources)).mappings()}
        assert selected[rss_source_id]["enabled"] is False
        assert selected[rss_source_id]["priority"] == "USER_PINNED"
        assert selected[rss_source_id]["origin"] == "USER_WATCHED"
        assert selected[json_source_id]["enabled"] is True
        assert selected[json_source_id]["priority"] == "HIGH"
        assert selected[json_source_id]["origin"] == "USER_WATCHED"
        assert second_client.requests == [CAREERS, RSS_URL, JSON_URL]
    finally:
        store.engine.dispose()


def test_later_server_error_returns_success_with_partial_error_and_retries_on_repeat(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-partial.db').as_posix()}")
    store.migrate()
    client = RecordingClient(statuses={JSON_URL: 500})
    try:
        result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, client)
        feeds = list_company_job_sources(store, result["company"]["company_id"])
        assert result["endpoint"] == RSS_URL
        assert result["feed_errors"] == [{"feed_index": 2, "strategy": "PUBLIC_JSON",
                                           "error_code": "HTTP_STATUS_ERROR"}]
        assert [row["endpoint"] for row in feeds] == [RSS_URL]
        assert client.requests == [CAREERS, RSS_URL, JSON_URL]

        retry = RecordingClient()
        discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, retry)
        assert {row["endpoint"] for row in list_company_job_sources(
            store, result["company"]["company_id"])} == {JSON_URL, RSS_URL}
        assert retry.requests == [CAREERS, RSS_URL, JSON_URL]
    finally:
        store.engine.dispose()


def test_query_values_are_absent_from_partial_error_diagnostics(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-query.db').as_posix()}")
    store.migrate()
    private_value = "private-test-canary-7f4d"
    private_url = f"{JSON_URL}?token={private_value}"
    try:
        initial = RecordingClient()
        initial.bodies[CAREERS] = HTML.replace(JSON_URL, private_url)
        initial.bodies[private_url] = initial.bodies.pop(JSON_URL)
        first = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, initial)
        assert private_url in initial.requests

        failing = RecordingClient(statuses={private_url: 500})
        failing.bodies[CAREERS] = HTML.replace(JSON_URL, private_url)
        failing.bodies[private_url] = failing.bodies.pop(JSON_URL)
        result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, failing)

        assert result["company_source_id"] == first["company_source_id"]
        assert result["endpoint"] == RSS_URL
        assert result["feed_errors"] == [{"feed_index": 2, "strategy": "PUBLIC_JSON",
                                           "error_code": "HTTP_STATUS_ERROR"}]
        assert private_value not in repr(result["feed_errors"])
        assert failing.requests == [CAREERS, RSS_URL, private_url]
        with store.engine.connect() as connection:
            observations = connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.error_code == "SOURCE_UNAVAILABLE",
            )).mappings().all()
        assert observations
        assert all(private_value not in repr(dict(row)) for row in observations)
        assert all(row["source_endpoint"] == JSON_URL for row in observations)
    finally:
        store.engine.dispose()


def test_first_feed_server_error_remains_fatal():
    store = Store("sqlite://")
    store.migrate()
    try:
        with pytest.raises(HTTPStatusError):
            discover_company_source(store, {
                "company_name": "Example Employer", "company_website": CAREERS,
            }, RecordingClient(statuses={JSON_URL: 500, RSS_URL: 500}))
    finally:
        store.engine.dispose()


def test_job_labeled_generic_json_without_format_proof_follows_rss(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-generic-json.db').as_posix()}")
    store.migrate()
    generic_json_url = f"{CAREERS}/jobs.json"
    client = RecordingClient()
    client.bodies[CAREERS] = HTML.replace(
        '<link rel="alternate" type="application/feed+json" href="'
        + JSON_URL + '" title="Job openings">',
        '<link rel="alternate" type="application/json" title="Employer jobs" href="'
        + generic_json_url + '">',
    )
    client.bodies[generic_json_url] = '{malformed json'
    try:
        result = discover_company_source(store, {
            "company_name": "Example Employer", "company_website": CAREERS,
        }, client)

        assert result["endpoint"] == RSS_URL
        assert [row["endpoint"] for row in list_company_job_sources(
            store, result["company"]["company_id"])] == [RSS_URL]
        assert client.requests == [CAREERS, RSS_URL, generic_json_url]
    finally:
        store.engine.dispose()


def test_cancellation_after_first_feed_success_is_not_downgraded_to_partial(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-cancel.db').as_posix()}")
    store.migrate()
    client = RecordingClient()

    def check():
        if RSS_URL in client.requests:
            raise OperationCancelled("cancel after first structured feed")

    try:
        with pytest.raises(OperationCancelled):
            discover_company_source(store, {
                "company_name": "Example Employer", "company_website": CAREERS,
            }, client, check=check)
        assert client.requests == [CAREERS, RSS_URL]
    finally:
        store.engine.dispose()


def test_later_rate_limit_remains_fatal_after_first_feed_success(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'company-source-choice-rate-limit.db').as_posix()}")
    store.migrate()
    client = RecordingClient(statuses={JSON_URL: 429})
    try:
        with pytest.raises(HTTPStatusError) as error:
            discover_company_source(store, {
                "company_name": "Example Employer", "company_website": CAREERS,
            }, client)
        assert error.value.status_code == 429
        assert client.requests == [CAREERS, RSS_URL, JSON_URL]
    finally:
        store.engine.dispose()


def test_malformed_or_absent_feed_evidence_does_not_enroll_structured_source():
    from services.company_discovery.flywheel import _career_feed_candidates

    assert _career_feed_candidates(Response(CAREERS, "<html><h1>Careers</h1></html>"), CAREERS) == []
    assert _career_feed_candidates(Response(CAREERS, '''<html><h1>Careers</h1>
        <link rel="alternate" type="application/pdf" href="/jobs.pdf"></html>'''), CAREERS) == []
