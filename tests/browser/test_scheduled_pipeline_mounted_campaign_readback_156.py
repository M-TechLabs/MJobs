"""Scheduled search to persisted seven-stage flow to mounted React readback (#156).

Isolated local preview check composed from reviewed 9271454a7 and 9f8a0ddd1
on verified main c65a36a3ed1efe22ded29014255056856c93cf0c, where #2282 merged.
Only fictional seams are substituted:

* the reviewed test-only ``FixtureMockATSRegistry`` subclass from
  ``tests.integration.test_scheduled_continuous_pipeline_156`` (the public
  source registry validation remains unchanged and does not admit ``mock-ats``),
* the loopback fake employer ATS from ``fixtures.mock_server``,
* the loopback Ollama stub ``local_model`` from the reviewed integration test,
* the in-memory RQ stand-in inside the reviewed ``consume`` helper.

The real scheduler, durable outbox/worker, AITaskRouter, review/evaluation/
preparation endpoints, answer review gate, mock-ATS adapter, confirmation,
tracking, SQLite/API reopen, built React app, and headless Chromium all run.
External submission stays OFF and every non-loopback browser request is aborted.
"""
from copy import deepcopy
from pathlib import Path
import socket
import threading
import time
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline_execution import (
    CONFIRMATION_PHASES,
    FORM_FILL_PHASES,
    VALIDATION_PHASES,
)
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.applications.attempt_history import read_attempt_history
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_scheduled_continuous_pipeline_156 import (
    FixtureMockATSRegistry,
    consume,
    local_model,
    open_workspace,
)
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    not (ROOT / "apps/web/dist/index.html").is_file(),
    reason="Build apps/web before browser acceptance",
)


def test_scheduled_saved_search_reaches_mounted_campaign_flow_readback(
    tmp_path, monkeypatch,
):
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "Unexpected non-local connection"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    url = "sqlite:///" + (tmp_path / "scheduled-mounted-readback.db").as_posix()

    profile = deepcopy(PROFILE)
    profile.setdefault("preferences", {})["application_rules"] = {
        "enabled": True,
        "rules": [{"id": "score", "field": "match_score", "op": "gte", "value": 0}],
    }
    profile["preferences"]["automation_switches"] = {
        "discovery_enabled": True, "company_discovery_enabled": True,
        "ai_processing_enabled": True, "document_generation_enabled": True,
        "application_prep_enabled": True, "auto_submit_enabled": False,
    }

    with fixture_server() as origin, local_model() as (model_endpoint, model_requests):
        registry = FixtureMockATSRegistry(origin)
        monkeypatch.setenv("MJOBS_DATABASE_URL", url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_MOCK_ORIGIN", origin)
        monkeypatch.setenv("MJOBS_OLLAMA_BASE_URL", model_endpoint)

        def request_counts():
            return httpx.get(
                origin + "/_test/request-counts", trust_env=False, timeout=10,
            ).json()

        # 1. Real scheduler enqueues one due saved search for the test-only seam.
        with open_workspace(url, origin, tmp_path) as (store, client):
            store.save_profile(profile)
            store.save_profile({**deepcopy(profile), "id": "other",
                                "email": "other@example.test"})
            store.save_ai_task_settings("fixture", {
                "job_scoring": {"provider": "ollama", "model": "scheduled-fixture"},
            })
            source = configure_source(
                store, "example", provider="mock-ats",
                registry=registry, jitter_seconds=0,
            )
            save_search_profile(store, {
                "id": "due-search", "profile_id": "fixture",
                "name": "Scheduled pipeline search", "enabled": True,
                "include_titles": ["Data Engineer"], "source_ids": [source],
                "scheduler": {"enabled": True, "interval_seconds": 300},
                "campaign_configuration": {
                    "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                    "automation_policy": {"allow_scheduled_discovery": True},
                    "limits": {"company": 5},
                },
            })
            tick = scheduler_tick(store, Mock())
            scheduled, = tick["saved_searches"]["scheduled"]
            assert scheduled["source_id"] == source
            assert scheduled["search_profile_id"] == "due-search"
            parent = scheduled["operation_id"]

        # 2. Reopen, consume discovery, verify company, preview review and queue evaluation.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, parent, source_registry=registry)
            job = next(
                row for row in store.jobs("fixture") if row["requisition"] == "B"
            )
            assert job["requisition"] == "B"
            verify_job_company(store, job)
            pipeline = f"/profiles/fixture/pipeline/{parent}"
            review = client.get(pipeline + "/review").json()
            assert review["shortlist_job_ids"] == [job["id"]]
            assert review["candidates"][0]["review_required"] is True
            assert review["candidates"][0]["rules_allowed"] is True
            assert review["external_submission_enabled"] is False
            assert review["documents_created"] == 0
            assert not model_requests
            intent = {
                "request_id": "preview-scheduled-evaluation-156",
                "preview_fingerprint": review["ai_preview"]["fingerprint"],
            }
            queued = client.post(pipeline + "/evaluate", json=intent)
            assert queued.status_code == 202, queued.text
            evaluation = queued.json()["operation_id"]

        # 3. Reopen, run loopback model evaluation, review documents, queue preparation.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, evaluation, source_registry=registry)
            (path, payload), = model_requests
            assert path == "/api/generate"
            assert payload["model"] == "scheduled-fixture"
            assert payload["stream"] is False
            assert job["title"] in payload["prompt"]
            result = client.get(
                f"/profiles/fixture/ai-cost-plan/operations/{evaluation}"
            ).json()["result"]
            assert result["search_scope"]["search_profile_id"] == "due-search"
            assert result["usage"]["sent_attempt_count"] == 1
            assert store.count("applications") == store.count("documents") == 0
            application = {
                "profile_id": "fixture", "job_id": job["id"],
                "request_id": "preview-scheduled-prepare-156",
                "ai_evaluation_run_id": evaluation,
            }
            denied = client.post("/applications", json=application)
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"] == "AI_DOCUMENT_CANDIDATE_NOT_REVIEWED"
            reviewed = client.post(
                f"/profiles/fixture/ai-cost-plan/evaluations/{evaluation}/review-documents",
                json={"job_ids": [job["id"]]},
            )
            assert reviewed.status_code == 200, reviewed.text
            prepared = client.post("/applications", json=application)
            assert prepared.status_code == 202, prepared.text
            app_id = prepared.json()["application_id"]
            prepared_operation = prepared.json()["operation_id"]
            assert not client.get(pipeline + "/flow").json()["stage_status"]["preparation"]

        # 4. Reopen while preparation is queued; the durable worker completes it.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, prepared_operation, source_registry=registry)
            assert store.application(app_id)["state"] == "PREPARED"
            assert store.count("documents") == 2

        # 5. Reopen, record answer review, refuse unconfirmed submit, queue dry run.
        with open_workspace(url, origin, tmp_path) as (store, client):
            record_mock_slot_reviews(store, app_id, origin)
            refused = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={
                    "request_id": "preview-scheduled-submit-refused-156",
                    "submit": True, "confirm_mock_submission": False,
                },
            )
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == "PIPELINE_MOCK_CONFIRMATION_REQUIRED"
            assert request_counts()["submit"] == 0
            dry = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={"request_id": "preview-scheduled-dry-run-156", "submit": False},
            )
            assert dry.status_code == 202, dry.text
            assert dry.json()["external_submission_enabled"] is False
            dry_operation = dry.json()["operation_id"]

        # 6. Reopen, run dry run, then queue one explicit mock confirmation.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, dry_operation, source_registry=registry)
            dry_app = client.get(f"/profiles/fixture/applications/{app_id}").json()
            assert dry_app["state"] == "DRY_RUN_COMPLETE"
            assert dry_app["question_preflight"]["result"] == "PASS"
            assert request_counts()["submit"] == 0
            submit = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={
                    "request_id": "preview-scheduled-mock-submit-156",
                    "submit": True, "confirm_mock_submission": True,
                },
            )
            assert submit.status_code == 202, submit.text
            assert submit.json()["external_submission_enabled"] is False
            submit_operation = submit.json()["operation_id"]

        # 7. Reopen, run confirmed mock submission, then truthful tracking.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, submit_operation, source_registry=registry)
            assert request_counts()["submit"] == 1
            confirmed = store.application(app_id)
            assert confirmed["state"] == "CONFIRMED"
            assert confirmed["confirmation"]["submission_count"] == 1
            reference = confirmed["confirmation"]["reference_number"]
            attempts = read_attempt_history(store, "fixture", app_id)["attempts"]
            submitted_attempt = next(
                item for item in attempts if item["mode"] == "MOCK_SUBMISSION"
            )
            for phase in (*FORM_FILL_PHASES, *VALIDATION_PHASES, *CONFIRMATION_PHASES):
                assert f"{phase}:COMPLETED" in submitted_attempt["steps"]
            forged = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={
                    "request_id": "preview-scheduled-track-forged-156",
                    "status": "APPLIED", "user_reported": False,
                },
            )
            assert forged.status_code == 409, forged.text
            assert forged.json()["detail"]["code"] == (
                "PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED"
            )
            track_mock = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={"request_id": "preview-scheduled-track-mock-156"},
            )
            assert track_mock.status_code == 200, track_mock.text
            assert track_mock.json()["pipeline_tracking_attribution"] == "MOCK_CONFIRMATION"
            assert track_mock.json()["tracking"]["status"] is None
            track_user = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={
                    "request_id": "preview-scheduled-track-user-156",
                    "status": "APPLIED", "user_reported": True,
                },
            )
            assert track_user.status_code == 200, track_user.text
            assert track_user.json()["tracking"]["status"] == "APPLIED"
            assert track_user.json()["tracking"]["attribution"] == "USER_REPORTED"

        # 8. Open a fresh API/Store server over the persisted SQLite file and
        #    inspect the mounted React analytics readback.
        sock = bound_browser_socket()
        web_origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        fresh_store = Store(url)
        server = uvicorn.Server(uvicorn.Config(
            create_app(fresh_store, origin, tmp_path,
                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
            log_level="error", timeout_graceful_shutdown=3,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                                  daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.02)

        flow_path = f"/profiles/fixture/pipeline/{parent}/flow"
        external_requests = []
        observed_requests = []
        page_errors = []
        console_errors = []
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()
                try:
                    def local_only(route):
                        request = route.request
                        parts = urlsplit(request.url)
                        if (parts.scheme in ("http", "https")
                                and parts.netloc != urlsplit(web_origin).netloc):
                            external_requests.append(request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    context.on("request", lambda request: observed_requests.append(
                        (request.method, urlsplit(request.url).path)))
                    page = context.new_page()
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    page.on("console", lambda message: console_errors.append(message.text)
                            if message.type == "error" else None)
                    page.set_default_timeout(15000)
                    page.goto(web_origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                        "fixture")

                    # Fresh API persisted flow readback and campaign attribution.
                    flow_api = page.request.get(f"{web_origin}{flow_path}")
                    assert flow_api.status == 200, flow_api.text()
                    flow_body = flow_api.json()
                    assert flow_body["external_submission_enabled"] is False
                    assert flow_body["stage_status"] == {
                        "discovery": True, "evaluation": True,
                        "preparation": True, "form_fill": True,
                        "validation": True, "confirmation": True,
                        "tracking": True,
                    }
                    assert any(
                        row["application_id"] == app_id
                        and row["mode"] == "MOCK_SUBMISSION"
                        and row["form_fill_completed"] is True
                        and row["validation_completed"] is True
                        and row["confirmation_verified"] is True
                        for row in flow_body["mock_runs"]
                    )
                    assert any(
                        row["application_id"] == app_id
                        and row["state"] == "CONFIRMED"
                        and row["confirmation_reference"] == reference
                        and row["submission_count"] == 1
                        for row in flow_body["confirmations"]
                    )
                    assert any(
                        row["application_id"] == app_id
                        and row["pipeline_tracking_status"] == "APPLIED"
                        and row["pipeline_tracking_attribution"] == "USER_REPORTED"
                        for row in flow_body["tracking"]
                    )
                    other_flow = page.request.get(
                        f"{web_origin}/profiles/other/pipeline/{parent}/flow")
                    assert other_flow.status == 404

                    analytics_api = page.request.get(
                        f"{web_origin}/profiles/fixture/campaign-analytics")
                    assert analytics_api.status == 200, analytics_api.text()
                    group = next(
                        item for item in analytics_api.json()["campaigns"]
                        if item["campaign_name"] == "Scheduled pipeline search"
                    )
                    assert group["campaign_id"] == "due-search"
                    assert any(
                        row["run_id"] == f"{parent}:1"
                        for row in group["drilldown"]["search_runs"]
                    )

                    page.get_by_role("button", name="Sources", exact=True).click()
                    region = page.get_by_role("region", name="Campaign analytics")
                    expect(region.get_by_role(
                        "heading", name="Scheduled pipeline search", exact=True
                    )).to_be_visible()
                    daily = region.get_by_role(
                        "region", name="Daily campaign event totals")
                    daily.get_by_text("Search run records", exact=True).click()
                    runs = daily.get_by_role("list", name="Search runs")
                    expected_run = f"{parent}:1"
                    run = runs.get_by_role("listitem").filter(has_text=expected_run)
                    expect(run).to_have_count(1)
                    show = run.get_by_role(
                        "button",
                        name=f"Show continuous-flow readback for run {expected_run}",
                    )
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == flow_path
                    ) as readback:
                        show.click()
                    assert readback.value.status == 200, readback.value.text()
                    details = run.get_by_role(
                        "group",
                        name=f"Persisted continuous-flow readback for run {expected_run}",
                    )
                    expect(details).to_be_visible()
                    expect(details).to_contain_text(
                        f"Persisted readback for discovery operation {parent}. External submission: off."
                    )
                    stages = details.locator(".campaign-flow-stage")
                    expect(stages).to_have_count(7)
                    for stage in (
                        "discovery", "evaluation", "preparation", "form_fill",
                        "validation", "confirmation", "tracking",
                    ):
                        block = details.locator(f"[data-flow-stage='{stage}']")
                        expect(block).to_have_attribute("data-flow-recorded", "true")
                        expect(block).to_contain_text("Recorded")
                    expect(details).not_to_contain_text("Not recorded")
                    expect(details).to_contain_text("Associated application identifiers")
                    expect(details).to_contain_text(f"Application {app_id}")
                    expect(details).to_contain_text(f"job {job['id']}")
                    expect(details).to_contain_text("Mock run: MOCK_SUBMISSION")
                    expect(details).to_contain_text(
                        f"Confirmation: CONFIRMED · reference {reference} · submission count 1"
                    )
                    expect(details).to_contain_text("Tracking: APPLIED · USER_REPORTED")

                    page.wait_for_timeout(300)
                    assert [
                        path for _, path in observed_requests if path == flow_path
                    ] == [flow_path]
                    assert external_requests == []
                    assert not any(
                        path.endswith("/collect") or path.endswith("/mock-run")
                        or path.endswith("/track") or "submit" in path.casefold()
                        or "apply" in path.casefold()
                        for _, path in observed_requests
                    ), observed_requests
                    assert page_errors == []
                    assert not [
                        message for message in console_errors
                        if "same key" in message or 'unique "key"' in message
                    ], console_errors
                    assert request_counts()["submit"] == 1
                finally:
                    context.close()
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                server.force_exit = True
                thread.join(timeout=5)
            sock.close()
            fresh_store.engine.dispose()
        assert not thread.is_alive(), "Isolated scheduled preview API did not stop"
