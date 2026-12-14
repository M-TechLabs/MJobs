"""Synthetic API and SQLite proof for scoped application mode selections."""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alembic import command
from alembic.config import Config

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


def test_profile_scoped_mode_selection_cas_replay_and_reopen_are_side_effect_free():
    with tempfile.TemporaryDirectory(prefix="mjobs-automation-mode-124-") as temporary:
        root = Path(temporary)
        database_url = f"sqlite:///{(root / 'mode.db').as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": database_url}):
            command.upgrade(config, "20261214am01")
        store = Store(database_url)
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        try:
            with fixture_server() as origin:
                discover(store, origin, "fixture")
                job = next(row for row in store.jobs("fixture")
                           if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                api = create_app(store, origin, root, operation_mode="FIXTURE")
                path = f"/profiles/fixture/applications/{application_id}/automation-mode"
                with TestClient(api) as client:
                    before = store.application(application_id)
                    with store.engine.connect() as connection:
                        operations_before = connection.execute(select(func.count()).select_from(
                            m.operations)).scalar_one()
                        attempts_before = connection.execute(select(func.count()).select_from(
                            m.attempts)).scalar_one()
                        audit_before = connection.execute(select(func.count()).select_from(
                            m.audit).where(m.audit.c.entity_id == application_id)).scalar_one()

                    initial = client.get(path)
                    assert initial.status_code == 200, initial.text
                    assert initial.json()["mode"] is None
                    assert initial.json()["revision"] == 0
                    assert initial.json()["external_submission_enabled"] is False
                    options = {item["mode"]: item for item in initial.json()["available_modes"]}
                    assert all(options[name]["available"] for name in (
                        "MANUAL", "ASSISTED", "REVIEW_BEFORE_SUBMIT"))
                    assert options["AUTO_SUBMIT"] == {
                        "mode": "AUTO_SUBMIT", "available": False,
                        "reason": "EXTERNAL_SUBMISSION_DISABLED",
                    }

                    manual_payload = {
                        "mode": "MANUAL", "expected_revision": 0,
                        "request_id": "mode-manual-1",
                    }
                    manual = client.put(path, json=manual_payload)
                    assert manual.status_code == 200, manual.text
                    assert manual.json()["mode"] == "MANUAL"
                    assert manual.json()["revision"] == 1
                    assert manual.json()["replayed"] is False
                    replay = client.put(path, json=manual_payload)
                    assert replay.status_code == 200, replay.text
                    assert replay.json()["revision"] == 1
                    assert replay.json()["replayed"] is True

                    stale = client.put(path, json={
                        "mode": "ASSISTED", "expected_revision": 0,
                        "request_id": "mode-stale",
                    })
                    assert stale.status_code == 409
                    advanced = client.put(path, json={
                        "mode": "ASSISTED", "expected_revision": 1,
                        "request_id": "mode-assisted-2",
                    })
                    assert advanced.status_code == 200, advanced.text
                    assert advanced.json()["mode"] == "ASSISTED"
                    assert advanced.json()["revision"] == 2

                    old_replay = client.put(path, json=manual_payload)
                    assert old_replay.status_code == 200, old_replay.text
                    assert old_replay.json()["mode"] == "MANUAL"
                    assert old_replay.json()["revision"] == 1
                    assert old_replay.json()["replayed"] is True
                    conflict = client.put(path, json={
                        "mode": "REVIEW_BEFORE_SUBMIT", "expected_revision": 0,
                        "request_id": "mode-manual-1",
                    })
                    assert conflict.status_code == 409
                    unavailable = client.put(path, json={
                        "mode": "AUTO_SUBMIT", "expected_revision": 2,
                        "request_id": "mode-auto-unavailable",
                    })
                    assert unavailable.status_code == 409
                    assert unavailable.json()["detail"]["code"] == (
                        "AUTO_SUBMIT_UNAVAILABLE_EXTERNAL_SUBMISSION_DISABLED")
                    foreign = client.get(path.replace("/fixture/", "/other/"))
                    assert foreign.status_code == 404
                    current = client.get(path)
                    assert current.json()["mode"] == "ASSISTED"
                    assert current.json()["revision"] == 2

                    assert store.application(application_id) == before
                    with store.engine.connect() as connection:
                        assert connection.execute(select(func.count()).select_from(
                            m.operations)).scalar_one() == operations_before
                        assert connection.execute(select(func.count()).select_from(
                            m.attempts)).scalar_one() == attempts_before
                        assert connection.execute(select(func.count()).select_from(
                            m.audit).where(m.audit.c.entity_id == application_id)).scalar_one() == audit_before
                        assert connection.execute(select(func.count()).select_from(
                            m.application_automation_mode_changes).where(
                                m.application_automation_mode_changes.c.application_id
                                == application_id)).scalar_one() == 2

            database_url = store.url
            store.engine.dispose()
            reopened = Store(database_url)
            try:
                api = create_app(reopened, "http://127.0.0.1:1", root,
                                 operation_mode="FIXTURE")
                with TestClient(api) as client:
                    readback = client.get(path)
                assert readback.status_code == 200, readback.text
                assert readback.json()["mode"] == "ASSISTED"
                assert readback.json()["revision"] == 2
                assert readback.json()["external_submission_enabled"] is False
            finally:
                reopened.engine.dispose()
        finally:
            store.engine.dispose()
