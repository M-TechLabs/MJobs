"""Fresh PERSONAL SQLite workspace through one scheduled discovery.

The API runs in process. Only Lever HTTP is simulated. The local worker
consumes the scheduler's operation directly without Redis or RQ.
"""
from contextlib import contextmanager

import httpx
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_sources
from tests.unit.test_lever_source import posting
from workers.tasks import execute_operation


def test_fresh_profile_to_first_scheduled_discovery(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "PERSONAL")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MJOBS_REDIS_URL", "redis://127.0.0.1:1/0")
    forbidden = []

    def deny(*args, **kwargs):
        forbidden.append("unexpected external I/O")
        raise AssertionError(forbidden[-1])

    for target in ("socket.getaddrinfo", "socket.create_connection",
                   "socket.socket.connect_ex", "subprocess.Popen"):
        monkeypatch.setattr(target, deny)

    requests = []
    listing = posting(site="fictional-labs")
    inventory = "https://api.lever.co/v0/postings/fictional-labs?mode=json&skip=0&limit=100"

    def offline(_transport, request):
        requests.append((request.method, str(request.url)))
        assert requests == [("GET", inventory)]
        return httpx.Response(200, json=[listing])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", offline)

    @contextmanager
    def workspace(*, fresh=False):
        store = Store(url)
        try:
            if fresh:
                store.migrate()
            with TestClient(create_app(store, "", tmp_path, operation_mode="PERSONAL")) as client:
                # Windows asyncio creates a loopback socketpair when TestClient starts.
                with monkeypatch.context() as guard:
                    guard.setattr("socket.socket.connect", deny)
                    settings = client.get("/settings").raise_for_status().json()
                    assert settings["external_submission_enabled"] is False
                    yield store, client
        finally:
            store.engine.dispose()

    profile = {"id": "avery", "name": "Avery Example", "email": "avery@example.test"}
    source = {"provider": "lever", "tenant": "global:fictional-labs", "enabled": True,
              "poll_interval": 900, "jitter_seconds": 0}
    cadence = {"enabled": True, "interval_seconds": 1800}
    with workspace(fresh=True) as (_, client):
        assert client.get("/profiles").raise_for_status().json()["profiles"] == []
        assert client.get("/sources").raise_for_status().json()["sources"] == []
        created = client.put("/profiles", json=profile).raise_for_status().json()
        source_id = client.put("/sources", json=source).raise_for_status().json()["id"]
        search = {
            "id": "python-roles", "profile_id": profile["id"], "name": "Python roles",
            "enabled": True, "source_ids": [source_id], "include_titles": ["Python Engineer"],
            "scheduler": cadence,
        }
        assert client.put("/search-profiles", json=search).raise_for_status().json()["id"] == search["id"]

    with workspace() as (store, client):
        saved = client.get("/profiles/avery").raise_for_status().json()
        assert saved["version"] == created["version"]
        assert profile.items() <= saved.items()
        [board] = client.get("/sources").raise_for_status().json()["sources"]
        assert board["id"] == source_id and source.items() <= board.items()
        saved_search = client.get("/search-profiles/python-roles").raise_for_status().json()
        for key in ("profile_id", "enabled", "source_ids"):
            assert saved_search[key] == search[key]
        assert saved_search["criteria"]["include_titles"] == search["include_titles"]
        assert saved_search["criteria"]["scheduler"] == cadence
        tick = schedule_due_sources(store)
        assert tick["scheduled"] == []
        [scheduled] = tick["saved_searches"]["scheduled"]
        assert scheduled["source_id"] == source_id
        assert scheduled["search_profile_id"] == search["id"]

    assert requests == []
    operation_id = scheduled["operation_id"]
    with monkeypatch.context() as guard:
        guard.setattr("socket.socket.connect", deny)
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    with workspace() as (_, client):
        operation = client.get(f"/operations/{operation_id}").raise_for_status().json()
        assert (operation["kind"], operation["state"]) == ("DISCOVER", "COMPLETED")
        [run] = client.get("/profiles/avery/search-history").raise_for_status().json()["items"]
        assert run["search_profile_id"] == search["id"]
        assert (run["status"], run["new_jobs"]) == ("COMPLETED", 1)
        [job] = client.get("/jobs", params={
            "profile_id": profile["id"], "search_profile_id": search["id"],
        }).raise_for_status().json()["jobs"]
        assert job["title"] == listing["text"]
        assert job["attributes"]["native_posting_id"] == listing["id"]
    assert requests == [("GET", inventory)]
    assert forbidden == []
