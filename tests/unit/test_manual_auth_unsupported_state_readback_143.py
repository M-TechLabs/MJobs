"""Offline refusal witness for MJ-REQ-142 (Refs #143, stays open)."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.manual_auth import create_manual_auth_router
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services import audit_history  # noqa: F401


@pytest.mark.parametrize("state", ["PREPARED", "FAILED", "SUBMISSION_UNCONFIRMED"])
def test_unsupported_state_refusal_preserves_durable_application(tmp_path, state):
    database = tmp_path / "synthetic.db"
    url = f"sqlite:///{database.as_posix()}"
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        upsert(connection, m.profiles, {"id": "p", "name": "Synthetic", "email": "p@example.invalid", "version": "v1"})
        upsert(connection, m.companies, {"id": "c", "name": "Synthetic", "domain": "example.invalid"})
        upsert(connection, m.jobs, {"id": "j", "company_id": "c", "requisition": "R", "title": "Role", "description": "Synthetic", "skills": [], "location": "Remote", "remote_type": "REMOTE", "attributes": {}})
        upsert(connection, m.routes, {"id": "r", "job_id": "j", "company_id": "c", "provider": "mock-ats", "tenant": "synthetic", "requisition": "R", "url": "https://example.invalid/apply"})
        upsert(connection, m.applications, {"id": "a", "job_id": "j", "route_id": "r", "profile_id": "p", "profile_version": "v1", "state": state, "target": "MOCK", "fact_ids": [], "trace": ["SYNTHETIC_PROGRESS"], "created_at": "2026-12-27T00:00:00Z", "submitted_at": None, "confirmation": None})
    before = store.application("a")
    counts = {name: store.count(name) for name in ("application_attempts", "worker_operations", "audit_events")}
    app = FastAPI()
    app.include_router(create_manual_auth_router(store, "https://example.invalid", tmp_path, "FIXTURE"))
    with patch("apps.api.manual_auth.open_mock_authentication") as opener, patch("apps.api.manual_auth.admit_inline") as admit:
        with TestClient(app) as client:
            response = client.post("/profiles/p/applications/a/manual-auth")
        assert response.status_code == 409
        assert response.json() == {"detail": "Application is not waiting for user intervention"}
        opener.assert_not_called()
        admit.assert_not_called()
    store.engine.dispose()
    reopened = Store(url)
    try:
        assert reopened.application("a") == before
        assert {name: reopened.count(name) for name in counts} == counts
        assert reopened.application("a")["confirmation"] is None
    finally:
        reopened.engine.dispose()
