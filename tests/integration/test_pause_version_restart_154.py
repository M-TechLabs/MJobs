"""Synthetic regression for stale pause writes across a restart (MJ-REQ-153)."""
from copy import deepcopy

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


def test_old_switch_version_cannot_pause_again_after_resume_and_reopen(tmp_path):
    url = f"sqlite:///{(tmp_path / 'pause.db').as_posix()}"
    store = Store(url)
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    store.save_profile(deepcopy(PROFILE))
    path = "/profiles/fixture/automation-switches"
    with TestClient(create_app(store, "http://127.0.0.1:9", tmp_path, operation_mode="FIXTURE")) as client:
        original = client.get(path).json()
        paused = {**original["switches"], "application_prep_enabled": False}
        first = client.put(path, json={"expected_version": original["version"], "switches": paused})
        assert first.status_code == 200, first.text
        resumed = client.put(path, json={"expected_version": first.json()["version"], "switches": original["switches"]})
        assert resumed.status_code == 200, resumed.text
    store.engine.dispose()

    reopened = Store(url)
    try:
        with TestClient(create_app(reopened, "http://127.0.0.1:9", tmp_path, operation_mode="FIXTURE")) as client:
            current = client.get(path).json()
            assert current["switches"] == original["switches"]
            stale = client.put(path, json={"expected_version": original["version"], "switches": paused})
            assert stale.status_code == 409, stale.text
    finally:
        reopened.engine.dispose()
