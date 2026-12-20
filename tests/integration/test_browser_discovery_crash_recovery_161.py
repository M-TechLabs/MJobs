"""MJ-REQ-160 (#161): durable browser DISCOVER requeue after an observed crash.

This drives the normal ``POST /discovery`` queue path and the real worker with
one configured ``browser`` adapter. Only Playwright's process surface and the
source transport are synthetic: no Chromium, Node, network, provider URL or
external runtime is used. The temporary SQLite database is reopened at each
boundary, and the worker clock is fixed only to cross the durable retry gate.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.browser import BROWSER_PAGE_CRASH_CODE, BrowserCollection
from services.discovery.sources.collect import configure_source
from tests.browser.test_agent_browser_run_budget_403 import (
    _FixtureContext, _FixturePage, _fixture_playwright,
)
from tests.integration.test_spine import PROFILE
from unittest.mock import patch
from workers.tasks import execute_operation


ORIGIN = "https://jobs.example.test"
TENANT = "crash-fixture"
IDENTIFIER = "crash-recovery-1"


def _posting():
    return json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "identifier": {"value": IDENTIFIER},
        "title": "Synthetic Crash Recovery Administrator",
        "description": "Synthetic fixture description for crash recovery.",
        "hiringOrganization": {"@type": "Organization", "name": "Fixture Employer"},
        "jobLocation": {"address": {"addressLocality": "Fixture City"}},
        "url": f"{ORIGIN}/jobs/{IDENTIFIER}",
    })


class _CrashOncePage(_FixturePage):
    def __init__(self, context):
        super().__init__(context)
        self.crash_handlers = []

    def on(self, event, handler):
        assert event == "crash"
        self.crash_handlers.append(handler)

    def goto(self, url, **kwargs):
        if self.context.crash_next:
            self.context.crash_next = False
            self.context.crash_count += 1
            for handler in list(self.crash_handlers):
                handler(self)
            raise RuntimeError("Target page, context or browser has been closed")
        return super().goto(url, **kwargs)


class _CrashOnceContext(_FixtureContext):
    def __init__(self, fixture_pages):
        super().__init__(fixture_pages)
        self.crash_next = True
        self.crash_count = 0

    def new_page(self):
        return _CrashOncePage(self)


def _row(store, operation_id):
    with store.engine.connect() as connection:
        return dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())


def _count(store, table):
    with store.engine.connect() as connection:
        return len(list(connection.execute(select(table.c.id))))


def _browser_environment(root, database_url):
    return {
        "MJOBS_DATABASE_URL": database_url,
        "MJOBS_OPERATION_MODE": "FIXTURE",
        "MJOBS_OUTPUT_DIR": str(root / "outputs"),
        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        "MJOBS_OPERATION_TIMEOUT": "30",
        "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({TENANT: ORIGIN}),
    }


def test_observed_page_crash_requeues_and_recovery_ingests_once(
        tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'crash.db').as_posix()}"
    for key, value in _browser_environment(tmp_path, database_url).items():
        monkeypatch.setenv(key, value)
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    source_id = configure_source(store, TENANT, provider="browser",
                                 request_timeout=4)
    request = {
        "profile_id": "fixture",
        "source_id": source_id,
        "max_pages": 1,
        "collection_contract": {
            "expected_count": 1,
            "tail_key": "id",
            "expected_tail": IDENTIFIER,
            "required_item_fields": ["id", "position", "company"],
        },
    }
    with TestClient(create_app(
            store, "http://127.0.0.1:1", tmp_path,
            operation_mode="FIXTURE")) as client:
        response = client.post("/discovery", json=request)
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]

    fixture_pages = {
        f"{ORIGIN}/": {
            "html": "<html>synthetic crash recovery page</html>",
            "json_ld": [_posting()],
            "next": None,
        },
    }
    context = _CrashOnceContext(fixture_pages)

    def fetch_document(url):
        return fixture_pages[url]["html"].encode("utf-8"), "text/html"

    def execute():
        with patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(context)), patch.object(
                    BrowserCollection, "_fetch_document", side_effect=fetch_document):
            return execute_operation(operation_id)

    crashed = execute()

    assert crashed["status"] == "QUEUED", crashed
    queued = _row(store, operation_id)
    assert queued["state"] == "QUEUED"
    assert queued["error"] == BROWSER_PAGE_CRASH_CODE
    assert (queued["attempt_count"], queued["retry_count"]) == (1, 1)
    assert queued["next_attempt_at"] is not None
    assert queued["recovery_metadata"]["action"] == "RETRY"
    assert queued["recovery_metadata"]["reason_code"] == BROWSER_PAGE_CRASH_CODE
    assert _count(store, m.jobs) == 0
    assert _count(store, m.postings) == 0
    assert context.crash_count == 1
    assert (context.close_count, context.browser_close_count) == (1, 1)

    next_attempt_at = queued["next_attempt_at"]
    store.engine.dispose()
    store = Store(database_url)
    assert _row(store, operation_id)["next_attempt_at"] == next_attempt_at
    with store.engine.connect() as connection:
        source = connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id)).mappings().one()
    assert datetime.fromisoformat(queued["next_attempt_at"]) == (
        datetime.fromisoformat(source["last_attempt"]) + timedelta(seconds=300)
    )

    recovered_at = datetime.fromisoformat(next_attempt_at) + timedelta(seconds=1)

    class _FixedDateTime(datetime):
        fixed = recovered_at

        @classmethod
        def now(cls, tz=None):
            return cls.fixed if tz is not None else cls.fixed.replace(tzinfo=None)

    monkeypatch.setattr("workers.tasks.now", lambda: recovered_at.isoformat())
    monkeypatch.setattr("workers.operations.now", lambda: recovered_at.isoformat())
    monkeypatch.setattr("workers.operations.datetime", _FixedDateTime)
    monkeypatch.setattr("services.discovery.sources.collect.now",
                        lambda: recovered_at.isoformat())
    monkeypatch.setattr("services.discovery.sources.collect.datetime", _FixedDateTime)

    recovered = execute()

    assert recovered["status"] == "COMPLETED", recovered
    completed = _row(store, operation_id)
    assert completed["state"] == "COMPLETED"
    assert completed["error"] is None
    assert completed["attempt_count"] == 2
    assert completed["retry_count"] == 1
    assert _count(store, m.jobs) == 1
    assert _count(store, m.postings) == 1
    assert context.crash_count == 1
    assert (context.close_count, context.browser_close_count) == (2, 2)

    store.engine.dispose()
    store = Store(database_url)
    assert _row(store, operation_id)["state"] == "COMPLETED"
    assert _count(store, m.jobs) == 1
    assert execute_operation(operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    assert _count(store, m.jobs) == 1
    store.engine.dispose()
