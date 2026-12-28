"""Scheduled fixture discovery persists across independent Python processes.

SQLite and the in-memory source adapter are synthetic; no broker or provider
is contacted. This is not a host-restart, process-crash, or Redis/RQ proof.
"""
import json
import os
import socket
import subprocess
import sys
from unittest.mock import patch

from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.discovery.sources.registry import SourceAdapterRegistry
from tests.integration.test_scheduled_fixture_discover_156 import (
    AT, _ScheduledFixtureAdapter,
)
from tests.integration.test_spine import PROFILE


def _child(mode, url, root, operation_id):
    # The synthetic source must never fall through to network transport.
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "non-loopback connection forbidden"
        return connect(sock, address)

    with patch("socket.socket.connect", loopback_only), \
            patch("socket.getaddrinfo", side_effect=AssertionError("network forbidden")):
        if mode == "execute":
            from workers.tasks import execute_operation
            registry = SourceAdapterRegistry((("fixture_scheduled", _ScheduledFixtureAdapter),))
            result = execute_operation(operation_id, source_registry=registry)
        else:
            from fastapi.testclient import TestClient
            from apps.api.main import create_app
            store = Store(url)
            try:
                app = create_app(store, "http://127.0.0.1:1", root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                with TestClient(app) as client:
                    response = client.get(f"/operations/{operation_id}")
                    assert response.status_code == 200, response.text
                    result = response.json()
            finally:
                store.engine.dispose()
        print("RESULT=" + json.dumps(result))


def test_scheduled_operation_survives_process_exit_and_caller_readback(tmp_path):
    url = "sqlite:///" + (tmp_path / "scheduled-process.db").as_posix()
    registry = SourceAdapterRegistry((("fixture_scheduled", _ScheduledFixtureAdapter),))
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        source = configure_source(store, "scheduled-fixture", provider="fixture_scheduled",
                                  registry=registry, poll_interval=300, jitter_seconds=0)
        save_search_profile(store, {"id": "process-search", "profile_id": "fixture",
                                   "name": "Process fixture", "enabled": True,
                                   "source_ids": [source]})
        scheduled = schedule_due_sources(store, at=AT)["scheduled"]
        operation_id, = [row["operation_id"] for row in scheduled if row["source_id"] == source]
    finally:
        store.engine.dispose()

    env = os.environ.copy()
    env.update(MJOBS_DATABASE_URL=url, MJOBS_OPERATION_MODE="FIXTURE",
               MJOBS_MOCK_ORIGIN="http://127.0.0.1:1", MJOBS_OUTPUT_DIR=str(tmp_path))

    def run(mode):
        result = subprocess.run(
            [sys.executable, "-m", "tests.integration.test_scheduled_process_readback_156",
             mode, url, str(tmp_path), operation_id],
            env=env, capture_output=True, text=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        lines = [line.removeprefix("RESULT=") for line in result.stdout.splitlines()
                 if line.startswith("RESULT=")]
        assert len(lines) == 1, result.stdout
        return json.loads(lines[0])

    pending = run("read")
    assert pending["id"] == operation_id
    assert pending["state"] == "QUEUED"
    assert pending["attempt_count"] == 0
    finished = run("execute")
    assert finished["status"] == "COMPLETED"
    assert finished["operation_id"] == operation_id
    completed = run("read")
    assert completed["id"] == operation_id
    assert completed["state"] == "COMPLETED"
    assert completed["attempt_count"] == 1
    assert completed["progress"] == 100
    assert completed["params"] == pending["params"]


if __name__ == "__main__":
    _child(*sys.argv[1:])
