"""Offline supported-state manual-auth refusal and progress preservation (#143)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.manual_auth import create_manual_auth_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services import audit_history  # noqa: F401


APP_ID = "a"
PROFILE_ID = "p"
ATTEMPT_ID = "1" * 32
MANUAL_AUTH_URL = f"/profiles/{PROFILE_ID}/applications/{APP_ID}/manual-auth"
PROGRESS_STEPS = [
    "NAVIGATE:COMPLETED",
    "DETECT_FORM:COMPLETED",
    "FILL_CONTACT:COMPLETED",
]


def _seed_store(tmp_path, *, state: str, attempt_state: str | None = None):
    database = tmp_path / "synthetic.db"
    url = f"sqlite:///{database.as_posix()}"
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    with store.engine.begin() as connection:
        upsert(connection, m.profiles, {
            "id": PROFILE_ID,
            "name": "Synthetic",
            "email": "p@example.invalid",
            "version": "v1",
        })
        upsert(connection, m.companies, {
            "id": "c",
            "name": "Synthetic",
            "domain": "example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": "j",
            "company_id": "c",
            "requisition": "R",
            "title": "Role",
            "description": "Synthetic",
            "skills": [],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        upsert(connection, m.routes, {
            "id": "r",
            "job_id": "j",
            "company_id": "c",
            "provider": "mock-ats",
            "tenant": "synthetic",
            "requisition": "R",
            "url": "https://example.invalid/apply",
        })
        upsert(connection, m.applications, {
            "id": APP_ID,
            "job_id": "j",
            "route_id": "r",
            "profile_id": PROFILE_ID,
            "profile_version": "v1",
            "state": state,
            "target": "MOCK",
            "fact_ids": [],
            "trace": ["SYNTHETIC_PROGRESS"],
            "created_at": "2026-12-27T00:00:00Z",
            "submitted_at": None,
            "confirmation": None,
        })
        if attempt_state is not None:
            upsert(connection, m.attempts, {
                "id": ATTEMPT_ID,
                "application_id": APP_ID,
                "state": attempt_state,
                "steps": list(PROGRESS_STEPS),
                "started_at": "2026-12-27T00:00:00Z",
            })
    return store, url


def _client_for(store: Store, tmp_path) -> TestClient:
    app = FastAPI()
    app.include_router(create_manual_auth_router(
        store, "https://example.invalid", tmp_path, "FIXTURE",
    ))
    return TestClient(app)


def _rows(store: Store, table) -> list[dict]:
    with store.engine.connect() as connection:
        return [
            dict(row) for row in connection.execute(
                select(table).order_by(table.c.id)
            ).mappings()
        ]


def _counts(store: Store) -> dict[str, int]:
    return {
        name: store.count(name)
        for name in ("application_attempts", "worker_operations", "audit_events")
    }


def _assert_refusal_preserved(
    tmp_path,
    store: Store,
    url: str,
    *,
    state: str,
    attempt_state: str | None,
    body: dict | None,
    expected_detail: str,
):
    before_application = store.application(APP_ID)
    before_attempts = _rows(store, m.attempts)
    before_counts = _counts(store)
    assert before_application["state"] == state
    assert before_application["trace"] == ["SYNTHETIC_PROGRESS"]
    assert before_application["confirmation"] is None
    if attempt_state is not None:
        assert [row["state"] for row in before_attempts] == [attempt_state]
        assert before_attempts[0]["steps"] == PROGRESS_STEPS
    else:
        assert before_attempts == []

    with (
        patch("apps.api.manual_auth.open_mock_authentication") as opener,
        patch("apps.api.manual_auth.admit_inline") as admit,
    ):
        with _client_for(store, tmp_path) as client:
            if body is None:
                response = client.post(MANUAL_AUTH_URL)
            else:
                response = client.post(MANUAL_AUTH_URL, json=body)
        assert response.status_code == 409
        assert response.json() == {"detail": expected_detail}
        opener.assert_not_called()
        admit.assert_not_called()

    store.engine.dispose()
    reopened = Store(url)
    try:
        assert reopened.application(APP_ID) == before_application
        assert _rows(reopened, m.attempts) == before_attempts
        assert _counts(reopened) == before_counts
        assert reopened.application(APP_ID)["confirmation"] is None
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(
    ("attempt_state", "body", "expected_detail"),
    [
        (
            None,
            None,
            "No current user-intervention attempt is available",
        ),
        (
            "COMPLETED",
            None,
            "No current user-intervention attempt is available",
        ),
        (
            "AUTH_REQUIRED",
            {"expected_attempt_id": "0" * 32},
            "The stopped attempt changed; reload before opening it",
        ),
    ],
)
def test_supported_auth_required_refusals_preserve_progress(
    tmp_path, attempt_state, body, expected_detail
):
    store, url = _seed_store(
        tmp_path, state="AUTH_REQUIRED", attempt_state=attempt_state,
    )
    try:
        _assert_refusal_preserved(
            tmp_path,
            store,
            url,
            state="AUTH_REQUIRED",
            attempt_state=attempt_state,
            body=body,
            expected_detail=expected_detail,
        )
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("attempt_state", "body", "expected_detail"),
    [
        (
            None,
            {"expected_attempt_id": ATTEMPT_ID},
            "No current user-intervention attempt is available",
        ),
        (
            "AUTH_REQUIRED",
            {"expected_attempt_id": ATTEMPT_ID},
            "No current user-intervention attempt is available",
        ),
        (
            "USER_INTERVENTION_REQUIRED",
            {"expected_attempt_id": "0" * 32},
            "The stopped attempt changed; reload before opening it",
        ),
    ],
)
def test_supported_intervention_refusals_require_current_challenge_attempt(
    tmp_path, attempt_state, body, expected_detail
):
    store, url = _seed_store(
        tmp_path, state="USER_INTERVENTION_REQUIRED", attempt_state=attempt_state,
    )
    try:
        _assert_refusal_preserved(
            tmp_path,
            store,
            url,
            state="USER_INTERVENTION_REQUIRED",
            attempt_state=attempt_state,
            body=body,
            expected_detail=expected_detail,
        )
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("state", "body"),
    [
        ("AUTH_REQUIRED", None),
        ("AUTH_REQUIRED", {}),
        ("USER_INTERVENTION_REQUIRED", None),
        ("USER_INTERVENTION_REQUIRED", {}),
    ],
)
def test_supported_manual_auth_requires_stopped_attempt_binding_before_progress_changes(
    tmp_path, state, body
):
    store, url = _seed_store(tmp_path, state=state, attempt_state=state)
    try:
        before_application = store.application(APP_ID)
        before_attempts = _rows(store, m.attempts)
        before_counts = _counts(store)
        with (
            patch("apps.api.manual_auth.open_mock_authentication") as opener,
            patch("apps.api.manual_auth.admit_inline") as admit,
        ):
            with _client_for(store, tmp_path) as client:
                response = (
                    client.post(MANUAL_AUTH_URL) if body is None
                    else client.post(MANUAL_AUTH_URL, json=body)
                )
            assert response.status_code == 422
            assert response.json() == {
                "detail": {"code": "MANUAL_AUTH_REQUEST_INVALID"},
            }
            opener.assert_not_called()
            admit.assert_not_called()

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID) == before_application
            assert _rows(reopened, m.attempts) == before_attempts
            assert _counts(reopened) == before_counts
            assert reopened.application(APP_ID)["confirmation"] is None
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("state", "expected_status", "challenge"),
    [
        ("AUTH_REQUIRED", "MANUAL_AUTH_WINDOW_CLOSED", False),
        ("USER_INTERVENTION_REQUIRED", "MANUAL_INTERVENTION_WINDOW_CLOSED", True),
    ],
)
def test_supported_manual_auth_window_handoff_preserves_progress(
    tmp_path, state, expected_status, challenge
):
    store, url = _seed_store(tmp_path, state=state, attempt_state=state)
    try:
        before_application = store.application(APP_ID)
        before_attempts = _rows(store, m.attempts)
        with patch(
            "apps.api.manual_auth.open_mock_authentication",
            return_value="MANUAL_AUTH_WINDOW_CLOSED",
        ) as opener:
            with _client_for(store, tmp_path) as client:
                response = client.post(
                    MANUAL_AUTH_URL,
                    json={"expected_attempt_id": ATTEMPT_ID},
                )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": expected_status,
            "application_id": APP_ID,
            "attempt_id": ATTEMPT_ID,
        }
        opener.assert_called_once()
        assert opener.call_args.kwargs["application_id"] == APP_ID
        assert opener.call_args.kwargs["attempt_id"] == ATTEMPT_ID
        assert opener.call_args.kwargs["mock_origin"] == "https://example.invalid"
        assert Path(opener.call_args.kwargs["output_dir"]) == tmp_path
        assert opener.call_args.kwargs["challenge_intervention"] is challenge
        assert "mock_session" not in response.text
        assert "fixture-password" not in response.text
        assert "set-cookie" not in {key.lower() for key in response.headers}

        operations = _rows(store, m.operations)
        assert [
            (row["kind"], row["entity_id"], row["state"], row["error"])
            for row in operations
        ] == [("MANUAL_AUTH", APP_ID, "COMPLETED", None)]
        assert store.application(APP_ID) == before_application
        assert _rows(store, m.attempts) == before_attempts
        assert store.application(APP_ID)["confirmation"] is None

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID) == before_application
            assert _rows(reopened, m.attempts) == before_attempts
            assert reopened.count("application_attempts") == 1
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("state", ["AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED"])
def test_supported_manual_auth_unavailable_refusal_preserves_progress(
    tmp_path, state
):
    store, url = _seed_store(tmp_path, state=state, attempt_state=state)
    try:
        before_application = store.application(APP_ID)
        before_attempts = _rows(store, m.attempts)
        before_attempt_count = store.count("application_attempts")
        with patch(
            "apps.api.manual_auth.open_mock_authentication",
            return_value="OPEN_UNAVAILABLE",
        ) as opener:
            with _client_for(store, tmp_path) as client:
                response = client.post(
                    MANUAL_AUTH_URL,
                    json={"expected_attempt_id": ATTEMPT_ID},
                )
        assert response.status_code == 503
        assert response.json() == {
            "detail": "Manual sign-in window is unavailable on this runtime",
        }
        opener.assert_called_once()
        assert opener.call_args.kwargs["challenge_intervention"] is (
            state == "USER_INTERVENTION_REQUIRED"
        )
        operations = _rows(store, m.operations)
        assert [
            (row["kind"], row["entity_id"], row["state"], row["error"])
            for row in operations
        ] == [("MANUAL_AUTH", APP_ID, "FAILED", "MANUAL_AUTH_UNAVAILABLE")]
        assert store.application(APP_ID) == before_application
        assert _rows(store, m.attempts) == before_attempts
        assert store.count("application_attempts") == before_attempt_count
        assert store.application(APP_ID)["confirmation"] is None
        assert store.application(APP_ID)["submitted_at"] is None

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID) == before_application
            assert _rows(reopened, m.attempts) == before_attempts
            assert reopened.count("application_attempts") == before_attempt_count
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()
