"""One due saved search through real routing and reviewed preparation (MJ-REQ-155).

Only the source transport, queue broker, company evidence and model are fixtures.
The scheduler cannot authorize AI spending or document generation.
"""
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from rq.exceptions import NoSuchJobError
from rq.utils import import_attribute

from apps.api.main import create_app
from packages.persistence.store import Store
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_mj_req_155_connected_pipeline import SYNTHETIC_POSTING
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.dispatch import dispatch_pending


@contextmanager
def local_model():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            response = json.dumps({
                "done": True,
                "response": json.dumps({"category": "STRONG", "rationale": "Loopback advisory."}),
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


@contextmanager
def open_workspace(url, root):
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                         operation_mode="FIXTURE")
        with TestClient(app) as client:
            yield store, client
    finally:
        store.engine.dispose()


def consume(store, expected_id=None):
    # Execute only what the production outbox actually delivered to the fake broker.
    with patch("workers.dispatch.Redis"), patch("workers.dispatch.Queue") as queue, \
            patch("workers.dispatch.Job.fetch", side_effect=NoSuchJobError):
        assert dispatch_pending(store, "redis://127.0.0.1:1/0") == {
            "status": "DISPATCHED", "count": int(expected_id is not None)}
    if expected_id is None:
        queue.assert_not_called()
        return
    enqueue = queue.return_value.enqueue
    enqueue.assert_called_once()
    target, operation_id = enqueue.call_args.args
    assert enqueue.call_args.kwargs["job_id"] == operation_id == expected_id
    result = import_attribute(target)(operation_id)
    assert result["status"] == "COMPLETED", result


def test_scheduled_router_review_and_analytics_after_restart(tmp_path, monkeypatch):
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "Unexpected non-local connection"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    url = "sqlite:///" + (tmp_path / "scheduled.db").as_posix()
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
    monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MJOBS_MOCK_ORIGIN", "http://127.0.0.1:1")
    profile = deepcopy(PROFILE)
    profile.setdefault("preferences", {})["application_rules"] = {
        "enabled": True,
        "rules": [{"id": "score", "field": "match_score", "op": "gte", "value": 0}],
    }
    profile["preferences"]["automation_switches"] = {
        "discovery_enabled": True, "company_discovery_enabled": True,
        "ai_processing_enabled": True, "document_generation_enabled": True,
        "application_prep_enabled": True, "auto_submit_enabled": False,
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"jobs": [SYNTHETIC_POSTING, SYNTHETIC_POSTING]}))

    def fixture_collection(*args, **kwargs):
        return collect_source(*args, **kwargs, transport=transport)

    with local_model() as (endpoint, requests):
        monkeypatch.setenv("MJOBS_OLLAMA_BASE_URL", endpoint)
        with open_workspace(url, tmp_path) as (store, client):
            store.save_profile(profile)
            store.save_ai_task_settings("fixture", {
                "job_scoring": {"provider": "ollama", "model": "scheduled-fixture"},
            })
            source = configure_source(store, "scheduled-board", provider="remotive", jitter_seconds=0)
            save_search_profile(store, {
                "id": "due-search", "profile_id": "fixture", "name": "Scheduled search",
                "enabled": True, "include_titles": ["Engineer"], "source_ids": [source],
                "scheduler": {"enabled": True, "interval_seconds": 300},
            })
            tick = scheduler_tick(store, Mock())
            scheduled, = tick["saved_searches"]["scheduled"]
            parent = scheduled["operation_id"]
            with patch("workers.tasks.collect_source", fixture_collection):
                consume(store, parent)
            job, = store.jobs("fixture")
            verify_discovered_jobs(store)
            pipeline = f"/profiles/fixture/pipeline/{parent}"
            review = client.get(pipeline + "/review").json()
            assert review["shortlist_job_ids"] == [job["id"]]
            assert review["candidates"][0]["review_required"] is True
            assert review["candidates"][0]["rules_allowed"] is True
            assert review["external_submission_enabled"] is False
            assert not requests
            intent = {"request_id": "scheduled-evaluation-156",
                      "preview_fingerprint": review["ai_preview"]["fingerprint"]}
            queued = client.post(pipeline + "/evaluate", json=intent)
            assert queued.status_code == 202, queued.text
            evaluation = queued.json()["operation_id"]

        # Lose the API and all database connections with the scoring intent pending.
        with open_workspace(url, tmp_path) as (store, client):
            consume(store, evaluation)
            (path, payload), = requests
            assert path == "/api/generate"
            assert payload["model"] == "scheduled-fixture"
            assert payload["stream"] is False
            assert "category" in payload["format"]["properties"]
            assert SYNTHETIC_POSTING["title"] in payload["prompt"]
            result = client.get(f"/profiles/fixture/ai-cost-plan/operations/{evaluation}").json()["result"]
            assert result["search_scope"]["search_profile_id"] == "due-search"
            assert result["usage"]["sent_attempt_count"] == 1
            assert result["usage"]["providers"] == ["ollama"]
            assert result["usage"]["models"] == ["scheduled-fixture"]
            row, = result["evaluations"]
            assert row["job_id"] == job["id"]
            assert (row["category"], row["rationale"]) == ("STRONG", "Loopback advisory.")
            assert store.count("applications") == store.count("documents") == 0
            application = {"profile_id": "fixture", "job_id": job["id"],
                           "request_id": "scheduled-prepare-156", "ai_evaluation_run_id": evaluation}
            denied = client.post("/applications", json=application)
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"] == "AI_DOCUMENT_CANDIDATE_NOT_REVIEWED"
            reviewed = client.post(
                f"/profiles/fixture/ai-cost-plan/evaluations/{evaluation}/review-documents",
                json={"job_ids": [job["id"]]})
            assert reviewed.status_code == 200, reviewed.text
            prepared = client.post("/applications", json=application)
            assert prepared.status_code == 202, prepared.text
            assert not client.get(pipeline + "/flow").json()["stage_status"]["preparation"]
            consume(store, prepared.json()["operation_id"])

        with open_workspace(url, tmp_path) as (store, client):
            replay = client.post(pipeline + "/evaluate", json=intent).json()
            assert replay["replayed"] and replay["operation_id"] == evaluation
            consume(store, expected_id=None)
            assert len(requests) == 1
            assert store.count("documents") == 2
            analytics = client.get("/analytics/source-attribution?profile_id=fixture").json()
            attributed, = analytics["jobs"]
            assert attributed["job_id"] == job["id"]
            assert attributed["application_source"] == {
                "source": "scheduled-board", "application_state": "PREPARED"}
            assert client.get("/profiles/fixture/analytics?days=90").json()["applications"]["total"] == 1
            flow = client.get(pipeline + "/flow").json()
            assert flow["source_id"] == source and flow["search_profile_id"] == "due-search"
            assert flow["external_submission_enabled"] is False
            assert flow["stage_status"] == {
                "discovery": True, "evaluation": True, "preparation": True,
                "form_fill": False, "validation": False, "confirmation": False, "tracking": False,
            }
