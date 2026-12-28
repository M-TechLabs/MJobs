"""Two due scheduled runs preserve search history and pending-state integrity (#156).

This API-only synthetic loopback test extends the protected scheduled
continuous-flow proof across two genuinely due saved-search intervals. It
reopens Store/API between the first completed run and the pending second
discovery, verifies that the pending operation identity/state and first-run
flow/confirmation/tracking persist unchanged across restart, that search
history gains no pending row and then records the second distinct run, and
that the second parent remains discovery-only with no duplicate application,
document, confirmation, tracking or mock submission. External submission stays
OFF; every connection is loopback and no browser or child process is used.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import socket
from unittest.mock import Mock, patch

import httpx
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_scheduled_continuous_pipeline_156 import (
    FixtureMockATSRegistry,
    consume,
    local_model,
    open_workspace,
)
from tests.integration.test_spine import PROFILE


CAMPAIGN = "repeat-search"
SOURCE_TENANT = "example"
STAGES = (
    "discovery", "evaluation", "preparation", "form_fill",
    "validation", "confirmation", "tracking",
)


def _operation(store, operation_id):
    with store.engine.connect() as connection:
        return dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())


def _configure(store, registry):
    profile = deepcopy(PROFILE)
    profile.setdefault("preferences", {})["application_rules"] = {
        "enabled": True,
        "rules": [{"id": "score", "field": "match_score", "op": "gte", "value": 0}],
    }
    profile["preferences"]["automation_switches"] = {
        "discovery_enabled": True,
        "company_discovery_enabled": True,
        "ai_processing_enabled": True,
        "document_generation_enabled": True,
        "application_prep_enabled": True,
        "auto_submit_enabled": False,
    }
    store.save_profile(profile)
    store.save_ai_task_settings("fixture", {
        "job_scoring": {"provider": "ollama", "model": "scheduled-fixture"},
    })
    source = configure_source(
        store, SOURCE_TENANT, provider="mock-ats", registry=registry,
        poll_interval=300, jitter_seconds=0,
    )
    save_search_profile(store, {
        "id": CAMPAIGN,
        "profile_id": "fixture",
        "name": "Repeated data engineering search",
        "enabled": True,
        "include_titles": ["Data Engineer"],
        "source_ids": [source],
        "scheduler": {"enabled": True, "interval_seconds": 300},
        "campaign_configuration": {
            "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
            "automation_policy": {"allow_scheduled_discovery": True},
            "limits": {"company": 5},
        },
    })
    return source


def _tick(store, source, at):
    searches = scheduler_tick(store, Mock(), at=at)["saved_searches"]
    assert len(searches["scheduled"]) == 1, searches
    run, = searches["scheduled"]
    assert run["source_id"] == source
    assert run["search_profile_id"] == CAMPAIGN
    assert run["scheduled_for"] == at.isoformat()
    return run["operation_id"]


def _post(client, path, body, status=202):
    response = client.post(path, json=body)
    assert response.status_code == status, response.text
    return response.json()


def _history(client, *, search_profile_id=None):
    params = {"limit": 10}
    if search_profile_id is not None:
        params["search_profile_id"] = search_profile_id
    response = client.get("/profiles/fixture/search-history", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["profile_id"] == "fixture"
    return body["items"]


def _pending_flow(client, parent):
    response = client.get(f"/profiles/fixture/pipeline/{parent}/flow")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "PIPELINE_DISCOVERY_NOT_READY"
    return response


def _finish_first_run(store, client, parent, registry, origin):
    job, = [
        row for row in store.jobs("fixture")
        if row["requisition"] == "B"
    ]
    confirmation = client.post(
        f"/profiles/fixture/jobs/{job['id']}/company-name-confirmation",
        json={"confirmed_company_name": job["company"]},
        headers={"X-Profile-ID": "fixture"},
    )
    assert confirmation.status_code == 200, confirmation.text
    assert confirmation.json()["verified"] is True
    pipeline = f"/profiles/fixture/pipeline/{parent}"
    review = client.get(pipeline + "/review").json()
    assert review["shortlist_job_ids"] == [job["id"]]
    assert review["external_submission_enabled"] is False
    assert review["documents_created"] == 0
    evaluation = _post(client, pipeline + "/evaluate", {
        "request_id": "two-run-evaluate-156",
        "preview_fingerprint": review["ai_preview"]["fingerprint"],
    })["operation_id"]
    consume(store, evaluation, registry)
    _post(
        client,
        f"/profiles/fixture/ai-cost-plan/evaluations/{evaluation}/review-documents",
        {"job_ids": [job["id"]]},
        status=200,
    )
    prepared = _post(client, "/applications", {
        "profile_id": "fixture",
        "job_id": job["id"],
        "request_id": "two-run-prepare-156",
        "ai_evaluation_run_id": evaluation,
    })
    consume(store, prepared["operation_id"], registry)
    app_id = prepared["application_id"]
    record_mock_slot_reviews(store, app_id, origin)
    application = f"{pipeline}/applications/{app_id}"
    for submit, state in ((False, "DRY_RUN_COMPLETE"), (True, "CONFIRMED")):
        queued = _post(client, application + "/mock-run", {
            "request_id": f"two-run-{state}-156",
            "submit": submit,
            "confirm_mock_submission": submit,
        })
        assert queued["external_submission_enabled"] is False
        consume(store, queued["operation_id"], registry)
        assert store.application(app_id)["state"] == state
    tracked = _post(client, application + "/track", {
        "request_id": "two-run-track-156",
        "status": "APPLIED",
        "user_reported": True,
    }, status=200)
    assert tracked["external_submission_enabled"] is False
    assert tracked["tracking"]["attribution"] == "USER_REPORTED"
    flow = client.get(pipeline + "/flow").json()
    assert flow["stage_status"] == dict.fromkeys(STAGES, True)
    assert flow["external_submission_enabled"] is False
    assert len(flow["confirmations"]) == 1
    assert flow["confirmations"][0]["application_id"] == app_id
    assert flow["confirmations"][0]["submission_count"] == 1
    assert len(flow["mock_runs"]) == 2
    assert [row["mode"] for row in flow["mock_runs"]] == [
        "DRY_RUN", "MOCK_SUBMISSION",
    ]
    assert len(flow["tracking"]) == 1
    assert flow["tracking"][0]["pipeline_tracking_status"] == "APPLIED"
    return flow, app_id, job["id"]


def test_two_due_scheduled_runs_preserve_history_and_pending_state(
        tmp_path, monkeypatch):
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "Unexpected non-local connection"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    url = "sqlite:///" + (tmp_path / "two-run-history.db").as_posix()
    with fixture_server() as origin, local_model() as (endpoint, model_requests):
        registry = FixtureMockATSRegistry(origin)
        monkeypatch.setenv("MJOBS_DATABASE_URL", url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_MOCK_ORIGIN", origin)
        monkeypatch.setenv("MJOBS_OLLAMA_BASE_URL", endpoint)

        def submit_count():
            return httpx.get(
                origin + "/_test/request-counts", trust_env=False, timeout=10,
            ).json()["submit"]

        first_at = datetime.now(timezone.utc) - timedelta(seconds=301)
        with open_workspace(url, origin, tmp_path) as (store, _):
            source = _configure(store, registry)
            first = _tick(store, source, first_at)

        # Pending discovery state survives API/Store loss before any completion.
        with open_workspace(url, origin, tmp_path) as (store, client):
            pending_first = _operation(store, first)
            assert pending_first["state"] == "QUEUED"
            assert pending_first["attempt_count"] == 0
            assert pending_first["lease_expires_at"] is None
            assert pending_first["params"]["scheduled_for"] == first_at.isoformat()
            assert _history(client) == []
            _pending_flow(client, first)
            with patch(
                "services.discovery.sources.collect.now",
                return_value=first_at.isoformat(),
            ):
                consume(store, first, registry)
            job, = [
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            ]
            first_job_id = job["id"]
            with store.engine.connect() as connection:
                postings = [dict(row) for row in connection.execute(
                    select(m.postings).where(
                        m.postings.c.source == origin + "/ats/example/jobs",
                        m.postings.c.job_id == first_job_id,
                    )
                ).mappings()]
            assert len(postings) == 1
            assert datetime.fromisoformat(postings[0]["fetched_at"]) == first_at
            first_history = _history(client)
            assert len(first_history) == 1
            assert first_history[0]["id"] == f"{first}:1"
            assert first_history[0]["search_profile_id"] == CAMPAIGN
            assert first_history[0]["status"] == "COMPLETED"
            assert first_history[0]["results"] == 2
            assert first_history[0]["new_jobs"] == 1
            assert first_history[0]["duplicates"] == 0
            assert first_history[0]["posting_activity"] == {
                "new": 2, "unchanged": 0, "updated": 0,
            }
            assert _history(client, search_profile_id=CAMPAIGN) == first_history
            original_flow, app_id, job_id = _finish_first_run(
                store, client, first, registry, origin,
            )
            assert job_id == first_job_id
            assert len(model_requests) == 1
            assert submit_count() == 1
            assert store.count("applications") == 1
            assert store.count("documents") == 2
            assert len(_history(client)) == 1

        # Schedule the second due interval, then lose API/Store while it is pending.
        with open_workspace(url, origin, tmp_path) as (store, client):
            second_at = datetime.now(timezone.utc)
            second = _tick(store, source, second_at)
            assert second != first
            pending_second = _operation(store, second)
            assert pending_second["state"] == "QUEUED"
            assert pending_second["attempt_count"] == 0
            assert pending_second["lease_expires_at"] is None
            assert pending_second["error"] is None
            assert pending_second["params"]["source_id"] == source
            assert pending_second["params"]["search_profile_id"] == CAMPAIGN
            assert pending_second["params"]["scheduled_for"] == second_at.isoformat()
            with store.engine.connect() as connection:
                before_ops = [
                    dict(row) for row in connection.execute(select(m.operations)).mappings()
                ]
            assert len(before_ops) == 6
            repeat = scheduler_tick(store, Mock(), at=second_at)
            assert repeat["saved_searches"]["scheduled"] == []
            assert len(_history(client)) == 1
            assert _history(client)[0]["id"] == f"{first}:1"
            _pending_flow(client, second)
            assert client.get(f"/profiles/fixture/pipeline/{first}/flow").json() == original_flow

        with open_workspace(url, origin, tmp_path) as (store, client):
            assert _operation(store, second) == pending_second
            with store.engine.connect() as connection:
                after_reopen_ops = [
                    dict(row) for row in connection.execute(select(m.operations)).mappings()
                ]
            assert after_reopen_ops == before_ops
            assert len(_history(client)) == 1
            assert _history(client)[0]["id"] == f"{first}:1"
            _pending_flow(client, second)
            assert client.get(f"/profiles/fixture/pipeline/{first}/flow").json() == original_flow
            assert submit_count() == 1
            assert store.count("applications") == 1
            assert store.count("documents") == 2

            # Consume only the second discovery; it refreshes the same posting
            # and records a distinct history run without reusing first-run state.
            consume(store, second, registry)
            with store.engine.connect() as connection:
                postings = [dict(row) for row in connection.execute(
                    select(m.postings).where(
                        m.postings.c.source == origin + "/ats/example/jobs",
                        m.postings.c.job_id == job_id,
                    )
                ).mappings()]
            assert len(postings) == 1
            assert datetime.fromisoformat(postings[0]["fetched_at"]) >= second_at
            assert len(model_requests) == 1
            assert submit_count() == 1
            assert store.count("applications") == 1
            assert store.count("documents") == 2
            assert store.count("job_postings") == 2

        # Final fresh Store/API readback: two distinct history runs, first flow
        # preserved, second discovery-only, no pending-operation loss or duplicate.
        with open_workspace(url, origin, tmp_path) as (store, client):
            items = _history(client, search_profile_id=CAMPAIGN)
            assert len(items) == 2
            by_id = {item["id"]: item for item in items}
            assert set(by_id) == {f"{first}:1", f"{second}:1"}
            assert by_id[f"{first}:1"] == first_history[0]
            later = by_id[f"{second}:1"]
            assert later["search_profile_id"] == CAMPAIGN
            assert later["status"] == "COMPLETED"
            assert later["results"] == 2
            assert later["new_jobs"] == 0
            assert later["duplicates"] == 0
            assert later["posting_activity"]["new"] == 0
            assert sum(later["posting_activity"].values()) == 2
            first_flow = client.get(f"/profiles/fixture/pipeline/{first}/flow").json()
            assert first_flow == original_flow
            second_flow = client.get(f"/profiles/fixture/pipeline/{second}/flow").json()
            assert second_flow["discovery_operation_id"] == second
            assert second_flow["source_id"] == source
            assert second_flow["search_profile_id"] == CAMPAIGN
            assert second_flow["external_submission_enabled"] is False
            assert second_flow["stage_status"] == {
                "discovery": True,
                "evaluation": False,
                "preparation": False,
                "form_fill": False,
                "validation": False,
                "confirmation": False,
                "tracking": False,
            }
            assert second_flow["evaluations"] == []
            assert second_flow["mock_runs"] == []
            assert second_flow["confirmations"] == []
            assert second_flow["tracking"] == []
            analytics = client.get(
                "/analytics/source-attribution", params={"profile_id": "fixture"},
            )
            assert analytics.status_code == 200, analytics.text
            attributed = next(
                row for row in analytics.json()["jobs"] if row["job_id"] == job_id
            )
            assert attributed["application_source"]["application_state"] == "CONFIRMED"
            assert client.get(
                "/profiles/fixture/analytics?days=90"
            ).json()["applications"]["total"] == 1
            assert _operation(store, first)["state"] == "COMPLETED"
            assert _operation(store, second)["state"] == "COMPLETED"
            assert submit_count() == 1
            assert store.count("applications") == 1
            assert store.count("documents") == 2
