"""Synthetic operation privacy and audit readback on disposable PostgreSQL."""
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.operations.progress import record_operation_progress


@pytest.mark.skipif(not os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                    reason="Requires guarded disposable PostgreSQL")
def test_postgres_projection_and_progress_audit(tmp_path: Path):
    store = Store(os.environ["MJOBS_TEST_POSTGRES_URL"])
    client = None
    sentinel = "SYNTHETIC_PRIVATE_POSTGRES_172"
    try:
        m.metadata.create_all(store.engine)
        store.bind_workspace_mode("FIXTURE")
        store.save_profile({"id": "fixture-172", "name": "Synthetic",
                            "email": "synthetic-172@example.test", "answers": [], "facts": []})
        params = {"preparation_priority": {"policy": sentinel, "tier": 1}}
        metadata = {"action": "RETRY", "reason_code": sentinel}
        with store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id="operation-pg-172", kind="PREPARE", entity_id="fixture-172",
                params=params, state="QUEUED", updated_at="2026-12-27T00:00:00Z",
                attempt_count=0, progress=0, retry_count=0, cancel_requested=False,
                recovery_metadata=metadata,
            ))
        client = TestClient(create_app(store, "http://127.0.0.1:1", tmp_path, operation_mode="FIXTURE"))
        response = client.get("/operations/operation-pg-172")
        assert response.status_code == 200
        assert sentinel not in response.text
        assert response.json()["params"]["preparation_priority"] == {"tier": 1}
        record_operation_progress(store, "operation-pg-172", current_step="PREPARING", progress=1)
        with store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == "operation-pg-172")).mappings().one()
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "operation-pg-172",
                m.audit.c.action == "OPERATION_PROGRESS_UPDATED")).scalar_one()
        assert row["params"] == params
        assert row["recovery_metadata"] == metadata
        assert audit["recovery_summary"] == "RETRY"
        assert sentinel not in json.dumps(audit)
    finally:
        if client is not None:
            client.close()
        store.engine.dispose()
