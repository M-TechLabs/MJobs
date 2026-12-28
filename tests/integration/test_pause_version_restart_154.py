"""Synthetic regression for a persisted profile pause across a restart (MJ-REQ-153)."""
from copy import deepcopy

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


def test_reopened_pause_rejects_old_switch_version_and_resumes_once(tmp_path):
    url = f"sqlite:///{(tmp_path / 'pause.db').as_posix()}"
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(deepcopy(PROFILE))
    path = "/profiles/fixture/automation-switches"
    with TestClient(create_app(store, "http://127.0.0.1:9", tmp_path, operation_mode="FIXTURE")) as client:
        original = client.get(path).json()
        paused = {**original["switches"], "paused": True}
        first = client.put(path, json={"expected_version": original["version"], "switches": paused})
        assert first.status_code == 200, first.text
        assert first.json()["switches"] == paused
    store.engine.dispose()

    reopened = Store(url)
    try:
        with TestClient(create_app(reopened, "http://127.0.0.1:9", tmp_path, operation_mode="FIXTURE")) as client:
            current = client.get(path).json()
            assert current["switches"] == paused
            stale = client.put(path, json={
                "expected_version": original["version"],
                "switches": original["switches"],
            })
            assert stale.status_code == 409, stale.text
            assert client.get(path).json() == current
            resumed = client.put(path, json={
                "expected_version": current["version"],
                "switches": {**original["switches"], "paused": False},
            })
            assert resumed.status_code == 200, resumed.text
            assert resumed.json()["switches"] == original["switches"]
    finally:
        reopened.engine.dispose()
