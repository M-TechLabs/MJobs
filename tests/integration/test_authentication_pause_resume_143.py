"""MJ-REQ-142 (#143): an ordinary mock run pauses at AUTH_REQUIRED and resumes
only after separate explicit operator sign-in and rerun actions.

Synthetic loopback fixture and temporary SQLite only. The expired-login barrier
is cleared by the synthetic manual-sign-in stand-in behind the ordinary
``/manual-auth`` action; no provider, real credential, or host browser profile
is used. The mock adapter owns its isolated temporary application profile.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.applications.preflight import latest_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.documents.history import application_documents
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


AUTH_PAUSE_STEPS = [
    "NAVIGATE:COMPLETED",
    "DETECT_FORM:COMPLETED",
    "UPLOAD_RESUME:COMPLETED",
    "FILL_CONTACT:COMPLETED",
    "FILL_LOCATION:COMPLETED",
    "ANSWER_STANDARD:COMPLETED",
]


def temporary_documents(store, application_id, root):
    return [
        (row["id"], row["kind"], row["version"], row["sha256"], row["files"])
        for row in application_documents(store, application_id, root)
    ]


def apply_mock_operations(store, application_id):
    with store.engine.connect() as connection:
        return [
            dict(row) for row in connection.execute(
                select(m.operations).where(
                    m.operations.c.kind == "APPLY_MOCK",
                    m.operations.c.entity_id == application_id,
                )
            ).mappings()
        ]


def test_ordinary_auth_pause_resumes_only_after_explicit_operator_action(tmp_path):
    root = tmp_path
    database = root / "auth-pause.db"
    database_url = f"sqlite:///{database.as_posix()}"
    store = Store(database_url)
    state = {"barrier": True, "barrier_responses": 0}
    server_app = create_mock_app(root / "receipts.json")

    @server_app.middleware("http")
    async def review_auth_barrier(request, call_next):
        if (state["barrier"] and request.method == "POST"
                and request.url.path.startswith("/ats/review/")):
            state["barrier_responses"] += 1
            return HTMLResponse(
                '<!doctype html><html><body>'
                '<h1 data-auth-required="true">Sign in required</h1>'
                '<a href="/ats/login">Sign in manually</a>'
                '</body></html>',
                status_code=200,
            )
        return await call_next(request)

    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(copy.deepcopy(PROFILE))
        with patch("fixtures.mock_server.create_mock_app", return_value=server_app), \
                fixture_server(receipt_file=root / "receipts.json") as origin:
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = store.jobs("fixture")[0]
            application_id = prepare(store, job["id"], "fixture", root)
            record_mock_slot_reviews(store, application_id, origin)
            env = {
                "MJOBS_DATABASE_URL": database_url,
                "MJOBS_OUTPUT_DIR": str(root),
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }
            application_path = f"/profiles/fixture/applications/{application_id}"
            mock_run_path = f"{application_path}/mock-run"
            documents_before = temporary_documents(store, application_id, root)

            with TestClient(create_app(
                    store, origin, root, operation_mode="FIXTURE")) as client:
                queued = client.post(mock_run_path, json={
                    "submit": False, "request_id": "ordinary-auth-pause-143"})
                assert queued.status_code == 202, queued.text
                queued_view = queued.json()
                initial_operation_id = queued_view["operation_id"]
                assert queued_view["replayed"] is False
                assert queued_view["external_submission_enabled"] is False

                with patch.dict(os.environ, env):
                    paused_result = execute_operation(initial_operation_id)
                assert paused_result["status"] == "BLOCKED", paused_result
                assert paused_result["failure"]["code"] == "AUTH_REQUIRED", paused_result
                assert state["barrier_responses"] == 1
                assert __import__("httpx").get(
                    origin + "/_test/request-counts", trust_env=False
                ).json() == {"review": 0, "submit": 0}

                detail = client.get(application_path)
                assert detail.status_code == 200, detail.text
                detail = detail.json()
                assert detail["state"] == "AUTH_REQUIRED"
                assert "AUTH_REQUIRED" in detail["trace"]
                assert [row["category"] for row in detail["review_blockers"]] == ["LOGIN"]
                history = read_attempt_history(store, "fixture", application_id)
                assert history["external_submission_enabled"] is False
                assert len(history["attempts"]) == 1
                paused_attempt = history["attempts"][0]
                assert paused_attempt["state"] == "AUTH_REQUIRED"
                assert paused_attempt["error_code"] == "AUTH_REQUIRED"
                assert paused_attempt["steps"] == AUTH_PAUSE_STEPS
                preflight = latest_preflight(store, application_id)
                assert preflight["result"] == "PASS"
                assert preflight["is_current"] is True
                assert temporary_documents(
                    store, application_id, root) == documents_before
                operations = apply_mock_operations(store, application_id)
                assert len(operations) == 1
                assert operations[0]["state"] == "BLOCKED"
                assert operations[0]["error"] == "AUTH_REQUIRED"

                # Replaying the same client request and the terminal worker job
                # never revives the paused application.
                replayed = client.post(mock_run_path, json={
                    "submit": False, "request_id": "ordinary-auth-pause-143"})
                assert replayed.status_code == 202, replayed.text
                assert replayed.json()["operation_id"] == initial_operation_id
                assert replayed.json()["replayed"] is True
                assert replayed.json()["state"] == "BLOCKED"
                with patch.dict(os.environ, env):
                    duplicate_worker = execute_operation(initial_operation_id)
                assert duplicate_worker["status"] == "ALREADY_CLAIMED_OR_CAPACITY", \
                    duplicate_worker
                assert store.count("application_attempts") == 1
                assert len(apply_mock_operations(store, application_id)) == 1
                assert state["barrier_responses"] == 1
                assert __import__("httpx").get(
                    origin + "/_test/request-counts", trust_env=False
                ).json() == {"review": 0, "submit": 0}

            # The paused state and saved progress survive a store restart.
            store.engine.dispose()
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            assert store.application(application_id)["state"] == "AUTH_REQUIRED"
            assert len(read_attempt_history(
                store, "fixture", application_id)["attempts"]) == 1
            assert latest_preflight(store, application_id)["is_current"] is True
            assert temporary_documents(
                store, application_id, root) == documents_before

            manual_auth_calls = []

            def operator_completes_fixture_sign_in(**kwargs):
                manual_auth_calls.append(kwargs)
                assert store.application(application_id)["state"] == "AUTH_REQUIRED"
                assert store.count("application_attempts") == 1
                assert state["barrier"] is True
                state["barrier"] = False
                return "MANUAL_AUTH_WINDOW_CLOSED"

            with TestClient(create_app(
                    store, origin, root, operation_mode="FIXTURE")) as client:
                with patch(
                    "apps.api.manual_auth.open_mock_authentication",
                    side_effect=operator_completes_fixture_sign_in,
                ) as open_window:
                    opened = client.post(
                        f"{application_path}/manual-auth",
                        json={"expected_attempt_id": paused_attempt["attempt_id"]},
                    )
                assert opened.status_code == 200, opened.text
                assert opened.json() == {
                    "status": "MANUAL_AUTH_WINDOW_CLOSED",
                    "application_id": application_id,
                    "attempt_id": paused_attempt["attempt_id"],
                }
                assert open_window.call_count == 1
                assert len(manual_auth_calls) == 1
                sign_in = manual_auth_calls[0]
                assert sign_in["application_id"] == application_id
                assert sign_in["attempt_id"] == paused_attempt["attempt_id"]
                assert sign_in["mock_origin"] == origin
                assert Path(sign_in["output_dir"]).resolve() == root.resolve()

                # Signing in alone is not a resume: no attempt or new run exists.
                assert store.application(application_id)["state"] == "AUTH_REQUIRED"
                assert store.count("application_attempts") == 1
                assert len(apply_mock_operations(store, application_id)) == 1
                assert read_attempt_history(
                    store, "fixture", application_id)["attempts"] == [paused_attempt]
                assert __import__("httpx").get(
                    origin + "/_test/request-counts", trust_env=False
                ).json() == {"review": 0, "submit": 0}

                # Only a separate explicit rerun admission starts the resumed run.
                resumed = client.post(mock_run_path, json={
                    "submit": False, "request_id": "explicit-auth-resume-143"})
                assert resumed.status_code == 202, resumed.text
                resumed_view = resumed.json()
                assert resumed_view["replayed"] is False
                resumed_operation_id = resumed_view["operation_id"]
                assert resumed_operation_id != initial_operation_id
                assert store.application(application_id)["state"] == "AUTH_REQUIRED"
                assert store.count("application_attempts") == 1
                assert sorted(
                    row["state"] for row in apply_mock_operations(store, application_id)
                ) == ["BLOCKED", "QUEUED"]

                with patch.dict(os.environ, env):
                    resumed_result = execute_operation(resumed_operation_id)
                assert resumed_result["status"] == "COMPLETED", resumed_result
                assert store.application(application_id)["state"] == "DRY_RUN_COMPLETE"
                assert store.application(application_id)["confirmation"] is None
                assert state["barrier_responses"] == 1
                assert __import__("httpx").get(
                    origin + "/_test/request-counts", trust_env=False
                ).json() == {"review": 1, "submit": 0}
                final_history = read_attempt_history(
                    store, "fixture", application_id)["attempts"]
                assert len(final_history) == 2
                assert next(
                    row for row in final_history
                    if row["attempt_id"] == paused_attempt["attempt_id"]
                ) == paused_attempt
                resumed_attempt = next(
                    row for row in final_history
                    if row["attempt_id"] != paused_attempt["attempt_id"]
                )
                assert resumed_attempt["state"] == "DRY_RUN_COMPLETE"
                final_operations = {
                    row["id"]: row
                    for row in apply_mock_operations(store, application_id)
                }
                assert final_operations[initial_operation_id]["state"] == "BLOCKED"
                assert final_operations[initial_operation_id]["error"] == "AUTH_REQUIRED"
                assert final_operations[resumed_operation_id]["state"] == "COMPLETED"
                assert temporary_documents(
                    store, application_id, root) == documents_before

            store.engine.dispose()
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            assert store.application(application_id)["state"] == "DRY_RUN_COMPLETE"
            assert len(read_attempt_history(
                store, "fixture", application_id)["attempts"]) == 2
    finally:
        store.engine.dispose()
