"""Synthetic ordinary caller proves ambiguous legal version stays blocked."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration import test_legal_all_eight_ordinary_refusal_108 as prior
from workers.tasks import execute_operation


def test_ambiguous_version_blocks_worker_and_replays_after_reopen(tmp_path):
    with fixture_server(close_connections=True) as origin:
        store, application_id, endpoint = prior.AllEightOrdinaryCallerLegalRefusalTests.seed_same_version_run(
            SimpleNamespace(origin=origin), tmp_path)
        try:
            request_id = "synthetic-ambiguous-version"
            with TestClient(create_app(store, origin, tmp_path, operation_mode="FIXTURE")) as client:
                queued = client.post(endpoint, json={"submit": False, "request_id": request_id})
                assert queued.status_code == 202
                operation_id = queued.json()["operation_id"]
            version = store.application(application_id)["profile_version"]
            with store.engine.begin() as connection:
                row = connection.execute(select(m.profile_versions).where(
                    m.profile_versions.c.profile_id == prior.PROFILE_ID,
                    m.profile_versions.c.version == version)).mappings().one()
                duplicate = dict(row)
                duplicate["id"] = "synthetic-ambiguous-version-row"
                connection.execute(m.profile_versions.insert().values(**duplicate))
            store.engine.dispose()
            reopened = Store(store.url)
            try:
                with patch.dict(os.environ, {
                    "MJOBS_OPERATION_MODE": "FIXTURE", "MJOBS_DATABASE_URL": reopened.url,
                    "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0", "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_OUTPUT_DIR": str(tmp_path),
                }), patch("workers.tasks.apply_mock") as adapter, patch(
                    "services.applications.mock_adapter.sync_playwright") as browser:
                    result = execute_operation(operation_id)
                adapter.assert_not_called()
                browser.assert_not_called()
                assert result["status"] == "BLOCKED"
                assert reopened.count("application_attempts") == 0
                with TestClient(create_app(reopened, origin, tmp_path, operation_mode="FIXTURE")) as client:
                    receipt = client.get(f"/profiles/{prior.PROFILE_ID}/applications/{application_id}/mock-runs/{request_id}")
                    assert receipt.status_code == 200
                    assert receipt.json()["error_code"] == "APPLICATION_RUN_INPUT_CHANGED"
                    assert receipt.json()["state"] == "BLOCKED"
                    replay = client.post(endpoint, json={"submit": False, "request_id": request_id})
                    assert replay.status_code == 202
                    assert replay.json()["operation_id"] == operation_id
                    assert replay.json()["replayed"] is True
                assert prior.SAME_VERSION_MARKER not in json.dumps(
                    [result, receipt.json(), replay.json(), prior.table_rows(reopened, m.audit)])
            finally:
                reopened.engine.dispose()
        finally:
            store.engine.dispose()
