"""Offline HTTP normal-caller auth-completion expiry refusal tests (MJ-REQ-142).

Refs #143 (stays open). Exercises the mounted completion routes
(PUT/GET/DELETE /profiles/.../manual-auth/reviews/.../completion) against a
synthetic offline SQLite Store without live login, locked session access,
credentials, UI, browser, or external network access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.manual_auth import create_manual_auth_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services import audit_history  # noqa: F401
from services.applications.adapters.workday import WorkdayApplicationAdapter


PROFILE_ID = "p-expiry"
APP_ID = "a-expiry"
REVIEW_OP_ID = "rev-expiry-1"
ROUTE_URL = "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/US/Engineer_R1"
FINGERPRINT = "a" * 64
COMPLETION_URL = (
    f"/profiles/{PROFILE_ID}/applications/{APP_ID}"
    f"/manual-auth/reviews/{REVIEW_OP_ID}/completion"
)
BASE_TIME = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
PROGRESS_TRACE = ["SYNTHETIC_PROGRESS"]
FORBIDDEN_RESPONSE_KEYS = (
    "mock_session",
    "cookies",
    "password",
    "access_token",
    "browser_profile",
    "authenticated_session_available",
)


def _seed_store(tmp_path, *, app_state: str = "AUTH_REQUIRED") -> tuple[Store, str]:
    database = tmp_path / "synthetic-expiry.db"
    url = f"sqlite:///{database.as_posix()}"
    store = Store(url)
    store.migrate()
    normalized = WorkdayApplicationAdapter().normalize_route({
        "provider": "workday",
        "tenant": "acme",
        "requisition": "R1",
        "url": ROUTE_URL,
    })
    assert normalized is not None
    with store.engine.begin() as connection:
        upsert(connection, m.profiles, {
            "id": PROFILE_ID,
            "name": "Synthetic Applicant",
            "email": "p@example.invalid",
            "version": "v1",
        })
        upsert(connection, m.companies, {
            "id": "c-expiry",
            "name": "Synthetic Corp",
            "domain": "example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": "j-expiry",
            "company_id": "c-expiry",
            "requisition": "R1",
            "title": "Synthetic Role",
            "description": "Synthetic",
            "skills": [],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        upsert(connection, m.routes, {
            "id": "r-expiry",
            "job_id": "j-expiry",
            "company_id": "c-expiry",
            "provider": "workday",
            "tenant": normalized["tenant"],
            "requisition": normalized["requisition"],
            "url": normalized["url"],
        })
        upsert(connection, m.applications, {
            "id": APP_ID,
            "job_id": "j-expiry",
            "route_id": "r-expiry",
            "profile_id": PROFILE_ID,
            "profile_version": "v1",
            "state": app_state,
            "target": "REAL",
            "fact_ids": [],
            "trace": list(PROGRESS_TRACE),
            "created_at": BASE_TIME.isoformat(),
            "submitted_at": None,
            "confirmation": None,
        })
        upsert(connection, m.operations, {
            "id": REVIEW_OP_ID,
            "kind": "APPLICATION_FORM_REVIEW",
            "entity_id": APP_ID,
            "params": {
                "profile_id": PROFILE_ID,
                "application_id": APP_ID,
                "route_id": "r-expiry",
                "provider": "workday",
                "route_url": normalized["url"],
                "profile_version": "v1",
                "input_fingerprint": FINGERPRINT,
            },
            "state": "QUEUED",
            "error": None,
            "updated_at": BASE_TIME.isoformat(),
            "attempt_count": 0,
            "progress": 0,
            "retry_count": 0,
            "recovery_metadata": {},
            "cancel_requested": False,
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


def _declare(client: TestClient, *, expires_in_seconds: int = 60) -> dict:
    with patch("services.applications.manual_auth._utc_now", return_value=BASE_TIME):
        response = client.put(
            COMPLETION_URL,
            json={
                "user_completed_authentication": True,
                "expected_route_url": ROUTE_URL,
                "expires_in_seconds": expires_in_seconds,
            },
        )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "USER_DECLARED"
    assert data["authenticated_session_available"] is False
    return data


def _assert_no_session_leak(response) -> None:
    assert "set-cookie" not in {key.lower() for key in response.headers}
    body_text = response.text
    for marker in FORBIDDEN_RESPONSE_KEYS:
        assert marker not in body_text


@pytest.mark.parametrize("delta_seconds", [60, 61, 3600])
def test_expired_declaration_refused_on_get_and_put_preserves_state(
    tmp_path, delta_seconds
):
    """Exact boundary (now == expires_at) and past expiry return 409 without mutating state."""
    store, url = _seed_store(tmp_path, app_state="AUTH_REQUIRED")
    try:
        with _client_for(store, tmp_path) as client:
            declared = _declare(client, expires_in_seconds=60)
            assert declared["expires_at"] == (BASE_TIME + timedelta(seconds=60)).isoformat()

            # Pre-expiry sanity check: declaration is readable while still in AUTH_REQUIRED.
            with patch(
                "services.applications.manual_auth._utc_now",
                return_value=BASE_TIME + timedelta(seconds=59),
            ):
                active = client.get(COMPLETION_URL)
            assert active.status_code == 200, active.text
            assert active.json()["status"] == "USER_DECLARED"
            assert active.json()["authenticated_session_available"] is False

            before_app = store.application(APP_ID)
            before_counts = _counts(store)
            before_audit = _rows(store, m.audit)
            before_ops = _rows(store, m.operations)
            assert before_app["state"] == "AUTH_REQUIRED"
            assert before_app["trace"] == PROGRESS_TRACE
            assert before_app["confirmation"] is None

            expired_now = BASE_TIME + timedelta(seconds=delta_seconds)
            with patch("services.applications.manual_auth._utc_now", return_value=expired_now):
                get_resp = client.get(COMPLETION_URL)
                put_same_resp = client.put(
                    COMPLETION_URL,
                    json={
                        "user_completed_authentication": True,
                        "expected_route_url": ROUTE_URL,
                        "expires_in_seconds": 60,
                    },
                )
                put_extend_resp = client.put(
                    COMPLETION_URL,
                    json={
                        "user_completed_authentication": True,
                        "expected_route_url": ROUTE_URL,
                        "expires_in_seconds": 900,
                    },
                )

            for response in (get_resp, put_same_resp, put_extend_resp):
                assert response.status_code == 409, response.text
                assert response.json() == {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}}
                _assert_no_session_leak(response)

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID) == before_app
            assert _counts(reopened) == before_counts
            assert _rows(reopened, m.audit) == before_audit
            assert _rows(reopened, m.operations) == before_ops
            assert reopened.count("application_attempts") == 0
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("bad_expires_at", "expected_code"),
    [
        ("2026-12-27T13:00:00", "AUTH_COMPLETION_EXPIRED"),
        ("not-a-timestamp", "AUTH_COMPLETION_STALE"),
    ],
)
def test_naive_or_malformed_persisted_expiry_fails_closed(
    tmp_path, bad_expires_at, expected_code
):
    """Timezone-naive expires_at fails as expired; malformed expires_at fails as stale."""
    store, url = _seed_store(tmp_path, app_state="AUTH_REQUIRED")
    try:
        with _client_for(store, tmp_path) as client:
            _declare(client, expires_in_seconds=60)
            audit_rows = _rows(store, m.audit)
            assert len(audit_rows) == 1
            corrupted_payload = {**audit_rows[0]["payload"], "expires_at": bad_expires_at}
            with store.engine.begin() as connection:
                connection.execute(
                    update(m.audit)
                    .where(m.audit.c.id == audit_rows[0]["id"])
                    .values(payload=corrupted_payload)
                )

            before_app = store.application(APP_ID)
            before_counts = _counts(store)
            before_audit = _rows(store, m.audit)

            with patch("services.applications.manual_auth._utc_now", return_value=BASE_TIME):
                get_resp = client.get(COMPLETION_URL)
                put_resp = client.put(
                    COMPLETION_URL,
                    json={
                        "user_completed_authentication": True,
                        "expected_route_url": ROUTE_URL,
                        "expires_in_seconds": 60,
                    },
                )

            for response in (get_resp, put_resp):
                assert response.status_code == 409, response.text
                assert response.json() == {"detail": {"code": expected_code}}
                _assert_no_session_leak(response)

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID) == before_app
            assert _counts(reopened) == before_counts
            assert _rows(reopened, m.audit) == before_audit
            assert reopened.count("application_attempts") == 0
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()


def test_revoking_expired_declaration_prevents_resurrection(tmp_path):
    """DELETE on an expired declaration durably records revocation and blocks subsequent GET/PUT."""
    store, url = _seed_store(tmp_path, app_state="AUTH_REQUIRED")
    try:
        with _client_for(store, tmp_path) as client:
            _declare(client, expires_in_seconds=60)
            expired_now = BASE_TIME + timedelta(seconds=120)
            with patch("services.applications.manual_auth._utc_now", return_value=expired_now):
                expired_get = client.get(COMPLETION_URL)
                assert expired_get.status_code == 409
                assert expired_get.json() == {"detail": {"code": "AUTH_COMPLETION_EXPIRED"}}

                revoke_resp = client.delete(COMPLETION_URL)
                assert revoke_resp.status_code == 200, revoke_resp.text
                assert revoke_resp.json()["status"] == "REVOKED"
                assert revoke_resp.json()["authenticated_session_available"] is False

        store.engine.dispose()
        reopened = Store(url)
        try:
            assert reopened.application(APP_ID)["state"] == "AUTH_REQUIRED"
            assert reopened.application(APP_ID)["trace"] == PROGRESS_TRACE
            assert reopened.application(APP_ID)["confirmation"] is None
            assert reopened.count("application_attempts") == 0
            with _client_for(reopened, tmp_path) as client:
                with patch("services.applications.manual_auth._utc_now", return_value=BASE_TIME):
                    get_after = client.get(COMPLETION_URL)
                    put_after = client.put(
                        COMPLETION_URL,
                        json={
                            "user_completed_authentication": True,
                            "expected_route_url": ROUTE_URL,
                            "expires_in_seconds": 60,
                        },
                    )
            for response in (get_after, put_after):
                assert response.status_code == 409, response.text
                assert response.json() == {"detail": {"code": "AUTH_COMPLETION_REVOKED"}}
                _assert_no_session_leak(response)
        finally:
            reopened.engine.dispose()
    finally:
        store.engine.dispose()
