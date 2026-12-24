"""MJ-REQ-153 real source-path pause resumes immediately and completes once.

These cases drive the durable worker and the real ``collect_source`` boundary.
Only the synthetic transport/Playwright port is substituted; a queued saved
search is paused in durable storage mid-run and resumed without advancing time.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.operations.progress import operation_public_record
from services.discovery.search_history import list_search_history
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.collect import configure_source
from tests.browser.test_agent_browser_run_budget_403 import (
    _FixtureContext, _FixturePage, _fixture_playwright,
)
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.dispatch import enqueue_operation
from workers.operations import (
    claim as real_claim,
    register_operation_cancellation as real_register_operation_cancellation,
)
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


def _remotive_case(tmp_path, monkeypatch, *, tag="remotive-case",
                   search_overrides=None, operation_params=None,
                   second_profile=False, queue_via_api=False):
    database_url = f"sqlite:///{(tmp_path / f'{tag}.db').as_posix()}"
    for key, value in _environment(tmp_path, database_url).items():
        monkeypatch.setenv(key, value)
    store = Store(database_url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(dict(PROFILE))
    if second_profile:
        store.save_profile({
            **PROFILE, "id": "fixture-two", "name": "Second Fixture",
            "email": "second@example.test",
            "facts": [dict(fact) for fact in PROFILE["facts"]],
            "answers": [dict(answer) for answer in PROFILE.get("answers", [])],
        })
    source_id = configure_source(
        store, "default", provider="remotive", poll_interval=300, jitter_seconds=0,
    )
    search = {
        "id": SEARCH_ID, "profile_id": "fixture", "name": "Remotive paused search",
        "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
        "employment_types": [], "source_ids": [source_id],
    }
    if search_overrides:
        search.update(search_overrides)
    save_search_profile(store, search)
    if queue_via_api:
        with TestClient(create_app(
                store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE",
        )) as client:
            response = client.post(f"/sources/{source_id}/collect", json={
                "profile_id": "fixture", "request_id": f"{tag}-request",
                "search_profile_id": SEARCH_ID,
            })
        assert response.status_code == 202, response.text
        operation_id = response.json()["operation_id"]
    else:
        params = {
            "profile_ids": ["fixture"], "search_profile_id": SEARCH_ID,
            "source_id": source_id, "scheduled_for": "2026-10-01T12:00:00+00:00",
        }
        if operation_params:
            params.update(operation_params)
        operation_id = enqueue_operation(store, "DISCOVER", "fixture", params)
    requests = []

    def handler(request):
        requests.append(str(request.url))
        assert request.url.host == "remotive.com"
        assert request.url.path == "/api/remote-jobs"
        return httpx.Response(200, json=REMOTIVE_PAYLOAD)

    def execute():
        with patch(
                "services.discovery.sources.http_client.SourceTransport",
                side_effect=lambda _check: httpx.MockTransport(handler)):
            return execute_operation(operation_id)

    def set_search(enabled):
        with store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == SEARCH_ID,
            ).values(enabled=enabled))

    return SimpleNamespace(
        store=store, source_id=source_id, operation_id=operation_id,
        requests=requests, execute=execute, set_search=set_search,
    )


def _assert_queued_pause(case, *, error, attempt_count):
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", error, attempt_count,
    )
    assert row["retry_count"] == 0
    assert row["recovery_metadata"] == {"action": "RESUME"}
    assert row["next_attempt_at"] is None


def _assert_post_collect_pause(case, *, requests=1, observations=1):
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", "SAVED_SEARCH_PAUSED", 1,
    )
    assert row["retry_count"] == 0
    assert row["recovery_metadata"] == {"action": "RESUME"}
    assert isinstance(row["params"].get("resume_collection_checkpoint"), dict)
    assert "resume_collection_checkpoint" not in operation_public_record(row)["params"]
    assert len(case.requests) == requests
    assert _source(case.store, case.source_id)["last_attempt"] is not None
    assert _count(case.store, m.jobs) == 2
    assert _count(case.store, m.postings) == 2
    assert _count(case.store, m.source_quality_observations) == observations


def _assert_resumed_once(case, *, requests, jobs=2, postings=2,
                         observations=1, matches=None, attempt_count=2):
    completed = case.execute()
    assert completed["status"] == "COMPLETED", completed
    assert completed["error_category"] is None
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"]) == ("COMPLETED", None)
    assert (row["attempt_count"], row["retry_count"]) == (attempt_count, 0)
    assert "resume_collection_checkpoint" not in row["params"]
    assert len(case.requests) == requests
    assert _count(case.store, m.jobs) == jobs
    assert _count(case.store, m.postings) == postings
    assert _count(case.store, m.source_quality_observations) == observations
    if matches is not None:
        assert _count(case.store, m.matches) == matches
    final_source = _source(case.store, case.source_id)
    assert final_source["health_status"] == "HEALTHY"
    assert final_source["last_attempt"] is not None
    runs = list_search_history(case.store, "fixture")["runs"]
    assert len(runs) == 1, runs
    assert (runs[0]["results"], runs[0]["new_jobs"]) == (jobs, jobs)
    assert execute_operation(case.operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    assert _count(case.store, m.jobs) == jobs
    return row


def test_remotive_queued_pause_defers_before_precheck_and_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="queued")
    case.set_search(False)
    paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error"] == "SAVED_SEARCH_PAUSED"
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == ("QUEUED", None, 0)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2, attempt_count=1)
    case.store.engine.dispose()


def test_remotive_pause_after_precheck_before_claim_keeps_queued_and_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="claim-gate")
    paused_once = {"done": False}
    original_precheck = worker_tasks._paused_discovery_operation

    def pause_after_precheck(store, operation_id):
        result = original_precheck(store, operation_id)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks._paused_discovery_operation",
               side_effect=pause_after_precheck):
        deferred = case.execute()
    assert deferred["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == ("QUEUED", None, 0)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2, attempt_count=1)
    case.store.engine.dispose()


def test_remotive_pause_after_claim_before_collection_requeues_and_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="after-claim")
    paused_once = {"done": False}

    def pause_after_claim(store, operation_id, **kwargs):
        claimed = real_claim(store, operation_id, **kwargs)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return claimed

    with patch("workers.tasks.claim", side_effect=pause_after_claim):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error"] == "SAVED_SEARCH_PAUSED"
    _assert_queued_pause(case, error="SAVED_SEARCH_PAUSED", attempt_count=1)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    assert _count(case.store, m.source_quality_observations) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_initial_check_pause_requeues_and_resumes_once(tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="initial-check")
    paused_once = {"done": False}

    def register_then_pause(operation_id):
        token = real_register_operation_cancellation(operation_id)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return token

    with patch("workers.tasks.register_operation_cancellation",
               side_effect=register_then_pause):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_queued_pause(case, error="SAVED_SEARCH_PAUSED", attempt_count=1)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    assert _count(case.store, m.source_quality_observations) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_collect_entry_check_pause_requeues_and_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="collect-entry")
    paused_once = {"done": False}
    original_revalidate = worker_tasks.revalidate_browser_discovery_admission

    def revalidate_then_pause(store, operation, **kwargs):
        result = original_revalidate(store, operation, **kwargs)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks.revalidate_browser_discovery_admission",
               side_effect=revalidate_then_pause):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_queued_pause(case, error="SAVED_SEARCH_PAUSED", attempt_count=1)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    assert _count(case.store, m.source_quality_observations) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_campaign_snapshot_check_pause_requeues_and_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(
        tmp_path, monkeypatch, tag="campaign-check", queue_via_api=True,
        search_overrides={
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "automation_policy": {"allow_scheduled_discovery": True},
                "limits": {"hourly": 5, "daily": 10, "company": 1},
            },
        },
    )
    paused_once = {"done": False}
    original_progress = worker_tasks.record_running_operation_progress

    def progress_then_pause(*args, **kwargs):
        result = original_progress(*args, **kwargs)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks.record_running_operation_progress",
               side_effect=progress_then_pause):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_queued_pause(case, error="SAVED_SEARCH_PAUSED", attempt_count=1)
    assert len(case.requests) == 0
    assert _count(case.store, m.jobs) == 0
    assert _count(case.store, m.source_quality_observations) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_post_collect_recalculate_checkpoint_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="recalculate")
    paused_once = {"done": False}
    original_recalculate = worker_tasks.recalculate

    def pause_before_recalculate(store, profile_id, *args, **kwargs):
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return original_recalculate(store, profile_id, *args, **kwargs)

    with patch("workers.tasks.recalculate", side_effect=pause_before_recalculate):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_post_collect_pause(case)
    assert _count(case.store, m.matches) == 0
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_post_collect_extra_profile_checkpoint_resumes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(
        tmp_path, monkeypatch, tag="extra-profile", second_profile=True,
        operation_params={"profile_ids": ["fixture", "fixture-two"]},
    )
    paused_once = {"done": False}
    original_recalculate = worker_tasks.recalculate

    def recalculate_then_pause(store, profile_id, *args, **kwargs):
        result = original_recalculate(store, profile_id, *args, **kwargs)
        if profile_id == "fixture" and not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks.recalculate", side_effect=recalculate_then_pause):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_post_collect_pause(case)
    assert _count(case.store, m.matches) == 2
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=4)
    case.store.engine.dispose()


def test_remotive_post_collect_final_checkpoint_resumes_once(tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="final-check")
    paused_once = {"done": False}
    original_recalculate = worker_tasks.recalculate

    def recalculate_then_pause(store, profile_id, *args, **kwargs):
        result = original_recalculate(store, profile_id, *args, **kwargs)
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks.recalculate", side_effect=recalculate_then_pause):
        paused = case.execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    _assert_post_collect_pause(case)
    assert _count(case.store, m.matches) == 2
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2)
    case.store.engine.dispose()


def test_remotive_checkpoint_survives_repeated_pause_and_completes_once(
        tmp_path, monkeypatch):
    case = _remotive_case(tmp_path, monkeypatch, tag="repeated-pause")
    original_recalculate = worker_tasks.recalculate
    paused_once = {"done": False}

    def pause_before_recalculate(store, profile_id, *args, **kwargs):
        if not paused_once["done"]:
            paused_once["done"] = True
            case.set_search(False)
        return original_recalculate(store, profile_id, *args, **kwargs)

    with patch("workers.tasks.recalculate", side_effect=pause_before_recalculate):
        first = case.execute()
    assert first["status"] == "PAUSED", first
    assert _operation(case.store, case.operation_id)["attempt_count"] == 1
    case.set_search(True)

    paused_again = {"done": False}

    def recalculate_then_pause(store, profile_id, *args, **kwargs):
        result = original_recalculate(store, profile_id, *args, **kwargs)
        if not paused_again["done"]:
            paused_again["done"] = True
            case.set_search(False)
        return result

    with patch("workers.tasks.recalculate", side_effect=recalculate_then_pause):
        second = case.execute()
    assert second["status"] == "PAUSED", second
    row = _operation(case.store, case.operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", "SAVED_SEARCH_PAUSED", 2,
    )
    assert isinstance(row["params"].get("resume_collection_checkpoint"), dict)
    assert "resume_collection_checkpoint" not in operation_public_record(row)["params"]
    assert len(case.requests) == 1
    assert _count(case.store, m.jobs) == 2
    assert _count(case.store, m.postings) == 2
    assert _count(case.store, m.source_quality_observations) == 1
    assert _count(case.store, m.matches) == 2
    case.set_search(True)
    _assert_resumed_once(case, requests=1, matches=2, attempt_count=3)
    case.store.engine.dispose()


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


def test_browser_post_collect_recalculate_checkpoint_resumes_once(tmp_path, monkeypatch):
    database_url = f"sqlite:///{(tmp_path / 'browser-recalc.db').as_posix()}"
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
        "id": SEARCH_ID, "profile_id": "fixture", "name": "Browser recalc search",
        "enabled": True, "include_titles": ["Synthetic Crash Recovery Administrator"],
        "remote": "ANY", "employment_types": [], "source_ids": [source_id],
    })
    posting = json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "identifier": {"value": IDENTIFIER},
        "title": "Synthetic Crash Recovery Administrator",
        "description": "Synthetic fixture description for browser recalculation pause.",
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
            "request_id": "browser-post-collect-pause",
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
    fixture_pages = {
        f"{ORIGIN}/": {
            "html": "<html>synthetic browser recalculation pause page</html>",
            "json_ld": [posting],
            "next": None,
        },
    }
    context = _FixtureContext(fixture_pages)
    fetch_count = {"value": 0}

    def fetch_document(url):
        fetch_count["value"] += 1
        return fixture_pages[url]["html"].encode("utf-8"), "text/html"

    def execute():
        with patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(context),
        ), patch.object(BrowserCollection, "_fetch_document", side_effect=fetch_document):
            return execute_operation(operation_id)

    original_recalculate = worker_tasks.recalculate
    paused_once = {"done": False}

    def pause_before_recalculate(store, profile_id, *args, **kwargs):
        if not paused_once["done"]:
            paused_once["done"] = True
            with store.engine.begin() as connection:
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == SEARCH_ID,
                ).values(enabled=False))
        return original_recalculate(store, profile_id, *args, **kwargs)

    with patch("workers.tasks.recalculate", side_effect=pause_before_recalculate):
        paused = execute()
    assert paused["status"] == "PAUSED", paused
    assert paused["error_category"] == "SAVED_SEARCH_PAUSED"
    row = _operation(store, operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "QUEUED", "SAVED_SEARCH_PAUSED", 1,
    )
    assert isinstance(row["params"].get("resume_collection_checkpoint"), dict)
    assert fetch_count["value"] == 1
    assert _count(store, m.jobs) == 1
    assert _count(store, m.postings) == 1
    assert _count(store, m.matches) == 0
    assert _count(store, m.source_quality_observations) == 1
    assert (context.close_count, context.browser_close_count) == (1, 1)
    with store.engine.begin() as connection:
        connection.execute(update(m.search_profiles).where(
            m.search_profiles.c.id == SEARCH_ID,
        ).values(enabled=True))

    completed = execute()
    assert completed["status"] == "COMPLETED", completed
    row = _operation(store, operation_id)
    assert (row["state"], row["error"], row["attempt_count"]) == (
        "COMPLETED", None, 2,
    )
    assert "resume_collection_checkpoint" not in row["params"]
    assert fetch_count["value"] == 1
    assert _count(store, m.jobs) == 1
    assert _count(store, m.postings) == 1
    assert _count(store, m.matches) == 1
    assert _count(store, m.source_quality_observations) == 1
    assert (context.close_count, context.browser_close_count) == (1, 1)
    assert execute_operation(operation_id)["status"] == "ALREADY_CLAIMED_OR_CAPACITY"
    store.engine.dispose()
