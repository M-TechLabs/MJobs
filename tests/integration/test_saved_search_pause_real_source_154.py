"""MJ-REQ-153 real source-path pause resumes immediately and completes once.

These cases drive the durable worker and the real ``collect_source`` boundary.
Only the synthetic transport/Playwright port is substituted; a queued saved
search is paused in durable storage mid-run and resumed without advancing time.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.collect import configure_source
from tests.browser.test_agent_browser_run_budget_403 import (
    _FixtureContext, _FixturePage, _fixture_playwright,
)
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


ORIGIN = "https://jobs.example.test"
TENANT = "pause-fixture"
IDENTIFIER = "pause-browser-1"
SEARCH_ID = "paused-saved-search"
REMOTIVE_PAYLOAD = {
    "job-count": 2,
    "jobs": [
        {
            "id": 1001,
            "url": "https://remotive.com/remote-jobs/software-dev/senior-python-engineer-1001",
            "title": "Senior Python Engineer",
            "company_name": "Acme Cloud",
            "category": "Software Development",
            "tags": ["python"],
            "job_type": "full_time",
            "publication_date": "2026-10-01T12:00:00",
            "candidate_required_location": "USA Only",
            "salary": "",
            "description": "<p>Synthetic Python engineering role.</p>",
        },
        {
            "id": 1002,
            "url": "https://remotive.com/remote-jobs/software-dev/frontend-engineer-1002",
            "title": "Frontend Engineer",
            "company_name": "Globex Systems",
            "category": "Software Development",
            "tags": ["react"],
            "job_type": "full_time",
            "publication_date": "2026-10-02T15:30:00",
            "candidate_required_location": "Worldwide",
            "salary": "",
            "description": "<p>Synthetic frontend engineering role.</p>",
        },
    ],
}


def _row(store, statement):
    with store.engine.connect() as connection:
        return dict(connection.execute(statement).mappings().one())


def _operation(store, operation_id):
    return _row(store, select(m.operations).where(m.operations.c.id == operation_id))


def _source(store, source_id):
    return _row(store, select(m.job_sources).where(m.job_sources.c.id == source_id))


def _count(store, table):
    with store.engine.connect() as connection:
        return len(list(connection.execute(select(table.c.id))))


def _environment(root, database_url):
    return {
        "MJOBS_DATABASE_URL": database_url,
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_OUTPUT_DIR": str(root / "outputs"),
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        "MJOBS_OPERATION_TIMEOUT": "30",
    }


def test_remotive_pause_mid_run_requeues_without_cooldown_and_resumes_once(
        tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'remotive.db').as_posix()}"
    for key, value in _environment(tmp_path, database_url).items():
        monkeypatch.setenv(key, value)
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    source_id = configure_source(
        store, "default", provider="remotive", poll_interval=300, jitter_seconds=0,
    )
    save_search_profile(store, {
        "id": SEARCH_ID, "profile_id": "fixture", "name": "Remotive paused search",
        "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
        "employment_types": [], "source_ids": [source_id],
    })
    operation_id = enqueue_operation(store, "DISCOVER", "fixture", {
        "profile_ids": ["fixture"], "search_profile_id": SEARCH_ID,
        "source_id": source_id, "scheduled_for": "2026-10-01T12:00:00+00:00",
    })
    before_source = _source(store, source_id)
    requests = []
    paused_once = {"done": False}

    def handler(request):
        requests.append(str(request.url))
        assert request.url.host == "remotive.com"
        assert request.url.path == "/api/remote-jobs"
        if not paused_once["done"]:
            paused_once["done"] = True
            with store.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == SEARCH_ID,
                ).values(enabled=False))
        return httpx.Response(200, json=REMOTIVE_PAYLOAD)

    def execute():
        with patch(
                "services.discovery.sources.http_client.SourceTransport",
                side_effect=lambda _check: httpx.MockTransport(handler)):
            return execute_operation(operation_id)

    paused = execute()

    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    assert paused["failure"]["code"] == "SAVED_SEARCH_PAUSED"
    row = _operation(store, operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", "SAVED_SEARCH_PAUSED", 1,
    )
    assert row["retry_count"] == 0
    assert row["recovery_metadata"] == {"action": "RESUME"}
    assert row["next_attempt_at"] is None
    after_source = _source(store, source_id)
    for field in ("health_status", "consecutive_failures", "last_error",
                  "backoff_until", "last_attempt"):
        assert after_source[field] == before_source[field], field
    assert _count(store, m.source_quality_observations) == 0
    assert _count(store, m.jobs) == 0
    assert _count(store, m.postings) == 0
    with store.engine.connect() as connection:
        audits = [dict(item) for item in connection.execute(select(
            m.audit.c.action, m.audit.c.payload,
        ).where(
            m.audit.c.entity_id == operation_id,
            m.audit.c.action == "DISCOVER_PAUSED_AFTER_FAILURE",
        )).mappings()]
    assert len(audits) == 1
    assert audits[0]["payload"]["original_error"] == "SAVED_SEARCH_PAUSED"
    assert audits[0]["payload"]["pause_reason"] == "SAVED_SEARCH_PAUSED"

    with store.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == SEARCH_ID,
        ).values(enabled=True))
    completed = execute()

    assert completed["status"] == "COMPLETED", completed
    assert completed["error_category"] is None
    completed_row = _operation(store, operation_id)
    assert (completed_row["state"], completed_row["error"]) == ("COMPLETED", None)
    assert (completed_row["attempt_count"], completed_row["retry_count"]) == (2, 0)
    final_source = _source(store, source_id)
    assert final_source["health_status"] == "HEALTHY"
    assert final_source["last_attempt"] is not None
    assert len(requests) == 2
    assert _count(store, m.jobs) == 2
    assert _count(store, m.postings) == 2
    assert execute_operation(operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    assert _count(store, m.jobs) == 2
    store.engine.dispose()


def test_browser_pause_mid_run_preserves_health_and_resumes_once(tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'browser.db').as_posix()}"
    for key, value in {
        **_environment(tmp_path, database_url),
        "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({TENANT: ORIGIN}),
    }.items():
        monkeypatch.setenv(key, value)
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    source_id = configure_source(
        store, TENANT, provider="browser", request_timeout=4,
        poll_interval=300, jitter_seconds=0,
    )
    save_search_profile(store, {
        "id": SEARCH_ID, "profile_id": "fixture", "name": "Browser paused search",
        "enabled": True, "include_titles": ["Synthetic Crash Recovery Administrator"],
        "remote": "ANY", "employment_types": [], "source_ids": [source_id],
    })
    posting = json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "identifier": {"value": IDENTIFIER},
        "title": "Synthetic Crash Recovery Administrator",
        "description": "Synthetic fixture description for saved-search pause.",
        "hiringOrganization": {"@type": "Organization", "name": "Fixture Employer"},
        "jobLocation": {"address": {"addressLocality": "Fixture City"}},
        "url": f"{ORIGIN}/jobs/{IDENTIFIER}",
    })
    with TestClient(create_app(
            store, "http://127.0.0.1:1", tmp_path,
            operation_mode="FIXTURE")) as client:
        response = client.post("/discovery", json={
            "profile_id": "fixture",
            "source_id": source_id,
            "search_profile_id": SEARCH_ID,
            "request_id": "browser-saved-search-pause",
            "max_pages": 1,
            "collection_contract": {
                "expected_count": 1,
                "tail_key": "id",
                "expected_tail": IDENTIFIER,
                "required_item_fields": ["id", "position", "company"],
            },
        })
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    before_source = _source(store, source_id)
    fixture_pages = {
        f"{ORIGIN}/": {
            "html": "<html>synthetic saved-search pause page</html>",
            "json_ld": [posting],
            "next": None,
        },
    }
    context = _FixtureContext(fixture_pages)
    fetch_count = {"value": 0}

    def fetch_document(url):
        fetch_count["value"] += 1
        if fetch_count["value"] == 1:
            with store.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == SEARCH_ID,
                ).values(enabled=False))
        return fixture_pages[url]["html"].encode("utf-8"), "text/html"

    def execute():
        with patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(context),
        ), patch.object(BrowserCollection, "_fetch_document", side_effect=fetch_document):
            return execute_operation(operation_id)

    paused = execute()

    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    assert paused["failure"]["code"] == "SAVED_SEARCH_PAUSED"
    row = _operation(store, operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", "SAVED_SEARCH_PAUSED", 1,
    )
    assert row["retry_count"] == 0
    assert row["recovery_metadata"] == {"action": "RESUME"}
    after_source = _source(store, source_id)
    for field in ("health_status", "consecutive_failures", "last_error",
                  "backoff_until", "last_attempt"):
        assert after_source[field] == before_source[field], field
    assert _count(store, m.source_quality_observations) == 0
    assert _count(store, m.jobs) == 0
    assert _count(store, m.postings) == 0
    assert (context.close_count, context.browser_close_count) == (1, 1)

    with store.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == SEARCH_ID,
        ).values(enabled=True))
    completed = execute()

    assert completed["status"] == "COMPLETED", completed
    completed_row = _operation(store, operation_id)
    assert (completed_row["state"], completed_row["error"]) == ("COMPLETED", None)
    assert (completed_row["attempt_count"], completed_row["retry_count"]) == (2, 0)
    final_source = _source(store, source_id)
    assert final_source["health_status"] == "HEALTHY"
    assert final_source["last_attempt"] is not None
    assert fetch_count["value"] == 2
    assert _count(store, m.jobs) == 1
    assert _count(store, m.postings) == 1
    assert (context.close_count, context.browser_close_count) == (2, 2)
    assert execute_operation(operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    assert _count(store, m.jobs) == 1
    store.engine.dispose()
