"""One scheduled saved search through the continuous pipeline to analytics (#156).

Only the source transport (a loopback fixture ATS), the loopback model endpoint
and the in-memory broker stand-in are synthetic. The real scheduler, durable
outbox/worker, AITaskRouter, review/evaluation/preparation endpoints, answer
review gate, headless mock-ATS adapter, confirmation, tracking and analytics all
run; the API and SQLite store are reopened between stages. External submission
stays off and every network connection is restricted to loopback.

Bounded scope: the fixture ATS is injected through a test-only
``FixtureMockATSRegistry`` subclass (the public source adapter registry rejects
the hyphenated ``mock-ats`` provider id), and the model is the loopback Ollama
stub in ``local_model``. Production provider and registry rules are unchanged;
this file is the only change.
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
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.discovery.scheduler import scheduler_tick
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.discovery.sources.contract import SearchBatch, SourceCompany, SourceItem
from services.discovery.sources.registry import SourceAdapterRegistry
from services.discovery.sources.remoteok import RemoteOK
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.dispatch import dispatch_pending


class FixtureMockATSAdapter(RemoteOK):
    """Serve the loopback fixture ATS as a scheduled mock-ats job source."""

    def __init__(self, tenant, origin, *, transport=None, check=None):
        super().__init__(
            tenant=tenant, transport=transport, check=check,
            request_timeout=10, rate_limit=60, concurrency=1,
        )
        self.origin = origin.rstrip("/")

    def search(self, tag=None, search_term=None, limit=None):
        response = httpx.get(
            self.origin + "/ats/example/jobs", timeout=10, trust_env=False,
        )
        response.raise_for_status()
        rows = response.json()["jobs"]
        company = SourceCompany(
            identity_parts=("fixture-mock-ats", "example-systems"),
            name=rows[0]["company"],
            domain=self.origin + "/company",
        )
        items = []
        for row in rows:
            raw = {
                "id": row["requisition"],
                "position": row["title"],
                "company": row["company"],
                "location": row["location"],
                "description": row["description"],
                "url": row["application_url"],
                "tags": row.get("skills", []),
                "date": None,
            }
            items.append(SourceItem(raw, company))
        return SearchBatch(
            endpoint=self.origin + "/ats/example/jobs",
            items=tuple(items),
            complete_inventory=True,
        )

    def normalize(self, raw):
        job = super().normalize(raw)
        job["attributes"].update(
            fictional=True, provider="mock-ats", tenant=self.tenant,
        )
        return job


class FixtureMockATSRegistry(SourceAdapterRegistry):
    """Test registry exposing the local fixture ATS under its existing identity.

    The mock ATS already owns the ``mock-ats`` route contract used by the
    application adapter, but the public source registry rejects hyphenated
    provider ids. This fixture-only extension lets the real scheduler collect
    from the loopback fixture ATS without changing production registration.
    """

    def __init__(self, origin):
        super().__init__(())
        self._origin = origin

    def create(self, source, *, transport=None, check=None):
        if source.get("provider") == "mock-ats":
            return FixtureMockATSAdapter(
                source.get("tenant", "example"), self._origin,
                transport=transport, check=check,
            )
        return super().create(source, transport=transport, check=check)


@contextmanager
def local_model():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, json.loads(body)))
            response = json.dumps({
                "done": True,
                "response": json.dumps({
                    "category": "STRONG",
                    "rationale": "Loopback advisory for the scheduled pipeline.",
                }),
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
def open_workspace(url, origin, root):
    store = Store(url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        app = create_app(
            store, origin, root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            yield store, client
    finally:
        store.engine.dispose()


def consume(store, expected_id=None, source_registry=None):
    """Run only the durable outbox delivery through the real worker target."""
    with patch("workers.dispatch.Redis"), patch("workers.dispatch.Queue") as queue, \
            patch("workers.dispatch.Job.fetch", side_effect=NoSuchJobError):
        assert dispatch_pending(store, "redis://127.0.0.1:1/0") == {
            "status": "DISPATCHED", "count": int(expected_id is not None),
        }
    if expected_id is None:
        queue.assert_not_called()
        return
    enqueue = queue.return_value.enqueue
    enqueue.assert_called_once()
    target, operation_id = enqueue.call_args.args
    assert enqueue.call_args.kwargs["job_id"] == operation_id == expected_id
    options = {"source_registry": source_registry} if source_registry else {}
    result = import_attribute(target)(operation_id, **options)
    assert result["status"] == "COMPLETED", result


def test_scheduled_continuous_pipeline_survives_restarts_without_fake_router(
        tmp_path, monkeypatch):
    connect = socket.socket.connect

    def loopback_only(sock, address):
        assert address[0] == "127.0.0.1", "Unexpected non-local connection"
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    url = "sqlite:///" + (tmp_path / "scheduled.db").as_posix()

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

    with fixture_server() as origin, local_model() as (model_endpoint, model_requests):
        registry = FixtureMockATSRegistry(origin)
        monkeypatch.setenv("MJOBS_DATABASE_URL", url)
        monkeypatch.setenv("MJOBS_OPERATION_MODE", "FIXTURE")
        monkeypatch.setenv("MJOBS_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("MJOBS_MOCK_ORIGIN", origin)
        monkeypatch.setenv("MJOBS_OLLAMA_BASE_URL", model_endpoint)

        def request_counts():
            return httpx.get(
                origin + "/_test/request-counts", trust_env=False, timeout=10,
            ).json()

        # 1. Real scheduler enqueues one due saved search for the mock-ats source.
        with open_workspace(url, origin, tmp_path) as (store, client):
            store.save_profile(profile)
            store.save_ai_task_settings("fixture", {
                "job_scoring": {"provider": "ollama", "model": "scheduled-fixture"},
            })
            source = configure_source(
                store, "example", provider="mock-ats",
                registry=registry, jitter_seconds=0,
            )
            save_search_profile(store, {
                "id": "due-search", "profile_id": "fixture",
                "name": "Scheduled pipeline search", "enabled": True,
                "include_titles": ["Data Engineer"], "source_ids": [source],
                "scheduler": {"enabled": True, "interval_seconds": 300},
            })
            tick = scheduler_tick(store, Mock())
            scheduled, = tick["saved_searches"]["scheduled"]
            assert scheduled["source_id"] == source
            assert scheduled["search_profile_id"] == "due-search"
            parent = scheduled["operation_id"]

        # 2. Reopen, consume the real outbox and discover through the mock-ats route.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, parent, source_registry=registry)
            job = next(
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            )
            assert job["requisition"] == "B"
            verify_job_company(store, job)
            pipeline = f"/profiles/fixture/pipeline/{parent}"
            review = client.get(pipeline + "/review").json()
            assert review["shortlist_job_ids"] == [job["id"]]
            assert review["candidates"][0]["review_required"] is True
            assert review["candidates"][0]["rules_allowed"] is True
            assert review["external_submission_enabled"] is False
            assert review["documents_created"] == 0
            assert not model_requests
            intent = {
                "request_id": "scheduled-evaluation-156",
                "preview_fingerprint": review["ai_preview"]["fingerprint"],
            }
            queued = client.post(pipeline + "/evaluate", json=intent)
            assert queued.status_code == 202, queued.text
            evaluation = queued.json()["operation_id"]

        # 3. Reopen, run the real AITaskRouter/Ollama path, review documents and
        #    queue preparation.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, evaluation, source_registry=registry)
            (path, payload), = model_requests
            assert path == "/api/generate"
            assert payload["model"] == "scheduled-fixture"
            assert payload["stream"] is False
            assert "category" in payload["format"]["properties"]
            assert job["title"] in payload["prompt"]
            result = client.get(
                f"/profiles/fixture/ai-cost-plan/operations/{evaluation}"
            ).json()["result"]
            assert result["search_scope"]["search_profile_id"] == "due-search"
            assert result["usage"]["sent_attempt_count"] == 1
            assert result["usage"]["providers"] == ["ollama"]
            assert result["usage"]["models"] == ["scheduled-fixture"]
            row, = result["evaluations"]
            assert row["job_id"] == job["id"]
            assert (row["category"], row["rationale"]) == (
                "STRONG", "Loopback advisory for the scheduled pipeline.",
            )
            assert store.count("applications") == store.count("documents") == 0
            application = {
                "profile_id": "fixture", "job_id": job["id"],
                "request_id": "scheduled-prepare-156",
                "ai_evaluation_run_id": evaluation,
            }
            denied = client.post("/applications", json=application)
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"] == "AI_DOCUMENT_CANDIDATE_NOT_REVIEWED"
            reviewed = client.post(
                f"/profiles/fixture/ai-cost-plan/evaluations/{evaluation}/review-documents",
                json={"job_ids": [job["id"]]},
            )
            assert reviewed.status_code == 200, reviewed.text
            prepared = client.post("/applications", json=application)
            assert prepared.status_code == 202, prepared.text
            app_id = prepared.json()["application_id"]
            assert not client.get(pipeline + "/flow").json()["stage_status"]["preparation"]
            prepared_operation = prepared.json()["operation_id"]

        # 4. Reopen while preparation is queued; the durable worker completes it.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, prepared_operation, source_registry=registry)
            assert store.application(app_id)["state"] == "PREPARED"
            assert store.count("documents") == 2

        # 5. Reopen, record explicit answer review, refuse unconfirmed submission,
        #    and enqueue a dry run through the pipeline.
        with open_workspace(url, origin, tmp_path) as (store, client):
            record_mock_slot_reviews(store, app_id, origin)
            refused = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={
                    "request_id": "scheduled-submit-refused-156",
                    "submit": True, "confirm_mock_submission": False,
                },
            )
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == "PIPELINE_MOCK_CONFIRMATION_REQUIRED"
            assert request_counts()["submit"] == 0
            dry = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={"request_id": "scheduled-dry-run-156", "submit": False},
            )
            assert dry.status_code == 202, dry.text
            assert dry.json()["external_submission_enabled"] is False
            dry_operation = dry.json()["operation_id"]

        # 6. Reopen, execute the dry run (form fill + validation), then queue one
        #    explicit mock confirmation.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, dry_operation, source_registry=registry)
            dry_app = client.get(f"/profiles/fixture/applications/{app_id}").json()
            assert dry_app["state"] == "DRY_RUN_COMPLETE"
            assert dry_app["question_preflight"]["result"] == "PASS"
            assert request_counts()["submit"] == 0
            submit = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={
                    "request_id": "scheduled-mock-submit-156",
                    "submit": True, "confirm_mock_submission": True,
                },
            )
            assert submit.status_code == 202, submit.text
            assert submit.json()["external_submission_enabled"] is False
            submit_operation = submit.json()["operation_id"]

        # 7. Reopen, run the one confirmed mock submission, then tracking.
        with open_workspace(url, origin, tmp_path) as (store, client):
            consume(store, submit_operation, source_registry=registry)
            assert request_counts()["submit"] == 1
            confirmed = store.application(app_id)
            assert confirmed["state"] == "CONFIRMED"
            assert confirmed["confirmation"]["submission_count"] == 1
            from services.discovery.pipeline_execution import (
                CONFIRMATION_PHASES, FORM_FILL_PHASES, VALIDATION_PHASES,
            )
            attempts = read_attempt_history(
                store, "fixture", app_id
            )["attempts"]
            submitted_attempt = next(
                item for item in attempts if item["mode"] == "MOCK_SUBMISSION"
            )
            for phase in (*FORM_FILL_PHASES, *VALIDATION_PHASES, *CONFIRMATION_PHASES):
                assert f"{phase}:COMPLETED" in submitted_attempt["steps"]

            forged = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={
                    "request_id": "scheduled-track-forged-156",
                    "status": "APPLIED", "user_reported": False,
                },
            )
            assert forged.status_code == 409, forged.text
            assert forged.json()["detail"]["code"] == (
                "PIPELINE_TRACKING_USER_CONFIRMATION_REQUIRED"
            )
            track_mock = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={"request_id": "scheduled-track-mock-156"},
            )
            assert track_mock.status_code == 200, track_mock.text
            assert track_mock.json()["pipeline_tracking_attribution"] == "MOCK_CONFIRMATION"
            assert track_mock.json()["tracking"]["status"] is None
            assert track_mock.json()["external_submission_enabled"] is False
            track_user = client.post(
                f"{pipeline}/applications/{app_id}/track",
                json={
                    "request_id": "scheduled-track-user-156",
                    "status": "APPLIED", "user_reported": True,
                },
            )
            assert track_user.status_code == 200, track_user.text
            assert track_user.json()["tracking"]["status"] == "APPLIED"
            assert track_user.json()["tracking"]["attribution"] == "USER_REPORTED"

        # 8. Reopen for final flow/analytics readback and idempotent replay.
        with open_workspace(url, origin, tmp_path) as (store, client):
            confirmed = store.application(app_id)
            assert confirmed["state"] == "CONFIRMED"
            assert confirmed["confirmation"]["submission_count"] == 1
            flow = client.get(pipeline + "/flow").json()
            assert flow["source_id"] == source
            assert flow["search_profile_id"] == "due-search"
            assert flow["external_submission_enabled"] is False
            assert flow["stage_status"] == {
                "discovery": True, "evaluation": True, "preparation": True,
                "form_fill": True, "validation": True,
                "confirmation": True, "tracking": True,
            }
            assert [item["mode"] for item in flow["mock_runs"]] == [
                "DRY_RUN", "MOCK_SUBMISSION",
            ]
            assert flow["mock_runs"][0]["form_fill_completed"] is True
            assert flow["mock_runs"][0]["validation_completed"] is True
            assert flow["mock_runs"][0]["confirmation_verified"] is False
            assert flow["mock_runs"][1]["form_fill_completed"] is True
            assert flow["mock_runs"][1]["validation_completed"] is True
            assert flow["mock_runs"][1]["confirmation_verified"] is True
            assert flow["confirmations"][0]["state"] == "CONFIRMED"
            assert flow["confirmations"][0]["confirmation_reference"] == (
                confirmed["confirmation"]["reference_number"]
            )
            assert flow["confirmations"][0]["submission_count"] == 1
            assert any(
                event["manual_tracking"]["status"] == "APPLIED"
                and event["manual_tracking"]["attribution"] == "USER_REPORTED"
                for event in flow["tracking"]
            )

            replay = client.post(pipeline + "/evaluate", json=intent).json()
            assert replay["replayed"] and replay["operation_id"] == evaluation
            consume(store, expected_id=None)
            replayed_submit = client.post(
                f"{pipeline}/applications/{app_id}/mock-run",
                json={
                    "request_id": "scheduled-mock-submit-156",
                    "submit": True, "confirm_mock_submission": True,
                },
            )
            assert replayed_submit.status_code == 202, replayed_submit.text
            assert replayed_submit.json()["replayed"] is True
            consume(store, expected_id=None)
            assert len(model_requests) == 1
            assert request_counts()["submit"] == 1

            analytics = client.get(
                "/analytics/source-attribution", params={"profile_id": "fixture"}
            ).json()
            attributed = next(
                row for row in analytics["jobs"] if row["job_id"] == job["id"]
            )
            assert attributed["job_id"] == job["id"]
            assert attributed["application_source"]["application_state"] == "CONFIRMED"
            assert attributed["application_source"]["source"] == "example"
            assert client.get(
                "/profiles/fixture/analytics?days=90"
            ).json()["applications"]["total"] == 1
            assert client.get(
                f"/profiles/other/pipeline/{parent}/flow"
            ).status_code == 404
