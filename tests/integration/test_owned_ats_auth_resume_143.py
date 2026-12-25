"""Integration tests for owned native fixture AUTH_REQUIRED and resume (MJ-REQ-142 / #143).

Added as a separate file to stay clear of PR #1947-held manual-auth integration tests.
Uses local synthetic fixtures and headless Chromium only; no external network or GUI windows.
"""
from __future__ import annotations

from copy import deepcopy
from unittest.mock import patch

import pytest
from fastapi.responses import HTMLResponse, Response
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.browser_profiles import browser_profile_path
from services.applications.manual_auth import _manual_login_url, _resolve_auth_attempt
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.discovery.pipeline import MockClient, discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    record_mock_slot_reviews,
)
from tests.integration.test_owned_ats_execution import execute_native_operation, run_native
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


@pytest.mark.parametrize("provider", ["greenhouse", "lever"])
def test_native_auth_barrier_persists_progress_allows_manual_signin_lookup_and_resumes(
    tmp_path, provider
):
    store = Store(f"sqlite:///{(tmp_path / 'native-auth.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        for row in profile["answers"]:
            row["question"] = MOCK_ANSWER_SLOTS[row["id"]]
        profile = profile_with_exact_country_marked_ordinary(profile)
        store.save_profile(profile)

        state = {"auth_expired": False, "posts": 0}
        server_app = create_mock_app(tmp_path / "receipts.json", scenario="native-" + provider)

        @server_app.middleware("http")
        async def auth_barrier_middleware(request, call_next):
            if request.method == "POST" and request.url.path.endswith("/submit"):
                state["posts"] += 1
            if (request.method == "GET"
                    and request.url.path == f"/ats/native/{provider}/B"
                    and state["auth_expired"]):
                return HTMLResponse(
                    '<!doctype html><html><body>'
                    '<h1 data-auth-required="true">Sign in required</h1>'
                    '<a href="/ats/login/B">Sign in manually</a>'
                    '</body></html>',
                    status_code=200,
                )
            response = await call_next(request)
            content = b"".join([chunk async for chunk in response.body_iterator])
            return Response(
                content,
                status_code=response.status_code,
                headers={k: v for k, v in response.headers.items() if k != "content-length"},
            )

        with patch("fixtures.mock_server.create_mock_app", return_value=server_app), \
                fixture_server(receipt_file=tmp_path / "receipts.json",
                               scenario="native-" + provider) as origin:
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            app_id = prepare(store, job["id"], "fixture", tmp_path)
            record_mock_slot_reviews(store, app_id, origin)

            with TestClient(create_app(store, origin, tmp_path, operation_mode="FIXTURE")) as client:
                case = {
                    "store": store,
                    "origin": origin,
                    "root": tmp_path,
                    "app_id": app_id,
                    "client": client,
                    "provider": provider,
                    "job_id": job["id"],
                    "faults": state,
                }

                # Expire login before the first owned native fixture run.
                state["auth_expired"] = True
                blocked, _ = run_native(case, "native-auth-blocked-143", submit=False)
                assert blocked["state"] == "AUTH_REQUIRED"
                assert "AUTH_REQUIRED" in blocked["trace"]
                assert state["posts"] == 0

                with store.engine.connect() as connection:
                    attempt = connection.execute(
                        select(m.attempts)
                        .where(m.attempts.c.application_id == app_id)
                        .order_by(m.attempts.c.started_at.desc(), m.attempts.c.id.desc())
                        .limit(1)
                    ).mappings().one()
                assert attempt["state"] == "AUTH_REQUIRED"
                assert "NAVIGATE:COMPLETED" in attempt["steps"]
                assert "DETECT_FORM:FAILED" in attempt["steps"]

                # Manual sign-in eligibility resolves strictly to the local fixture login URL.
                profile_dir = browser_profile_path(tmp_path / app_id, initialize=True)
                assert profile_dir.is_dir()
                resolved = _resolve_auth_attempt(store, app_id, attempt["id"], tmp_path)
                assert resolved is not None
                resolved_route, resolved_profile = resolved
                assert resolved_route["provider"] == "mock-ats"
                assert resolved_profile.resolve() == profile_dir.resolve()
                mock_client = MockClient(origin)
                try:
                    assert _manual_login_url(
                        origin, resolved_route["requisition"], mock_client
                    ) == f"{origin}/ats/login/B"
                finally:
                    mock_client.close()

                # After manual sign-in clears the barrier, explicit resume completes dry-run.
                state["auth_expired"] = False
                resumed, _ = run_native(case, "native-auth-resumed-143", submit=False)
                assert resumed["state"] == "DRY_RUN_COMPLETE"
                assert state["posts"] == 0
    finally:
        store.engine.dispose()
