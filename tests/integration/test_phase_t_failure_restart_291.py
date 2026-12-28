"""Phase T failure and restart witness through the mounted public API.

This ordinary-caller witness drives the mounted FastAPI app through mock
discovery, company/ATS discovery and enrollment, preparation, explicit
per-application answer review and a mock submission whose confirmation-receipt
read is forced to fail. It verifies durable dead-lettered failure readback and
blocked blind retry, restarts the API/store, then reconciles confirmation from
the provider receipt through the public route without relaunching a browser or
submitting a second time. Only a loopback fixture/proxy and fresh temporary
SQLite storage are used; no Docker, external provider or real submission is
involved.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
import socket
import threading
import time
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


@contextmanager
def receipt_outage_proxy(upstream, state):
    app = FastAPI()

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    async def forward(path: str, request: Request):
        if (request.method == "GET"
                and path.startswith("ats/receipts/")
                and state["enabled"]):
            state["hits"] += 1
            return Response(
                status_code=503,
                content=json.dumps({"detail": state["sentinel"]}).encode("utf-8"),
                media_type="application/json",
            )
        headers = {
            key: value for key, value in request.headers.items()
            if key.lower() not in {"content-length", "accept-encoding"}
        }
        async with httpx.AsyncClient(
                timeout=15, follow_redirects=False, trust_env=False) as client:
            response = await client.request(
                request.method,
                upstream.rstrip("/") + "/" + path,
                params=request.query_params,
                headers=headers,
                content=await request.body(),
            )
        excluded = {
            "content-encoding", "content-length", "transfer-encoding", "connection",
        }
        forwarded = {
            key: value for key, value in response.headers.items()
            if key.lower() not in excluded
        }
        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=forwarded,
        )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("Receipt outage proxy failed to start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        if thread.is_alive():
            raise RuntimeError("Receipt outage proxy failed to stop")


def _worker_env(store, origin, output):
    return {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_MOCK_ORIGIN": origin,
        "MJOBS_OUTPUT_DIR": str(output),
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }


def _complete(store, origin, output, operation_id):
    with patch.dict(os.environ, _worker_env(store, origin, output), clear=False):
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    return result


def test_phase_t_failed_confirmation_restart_reconciles_once(tmp_path):
    database = tmp_path / "phase-t-failure-restart.db"
    output = tmp_path / "documents"
    database_url = f"sqlite:///{database.as_posix()}"
    store = Store(database_url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile_id = "phase-t-291-restart-" + uuid4().hex[:10]
        profile["id"] = profile_id
        outage = {
            "enabled": False,
            "hits": 0,
            "sentinel": "PRIVATE_RECEIPT_OUTAGE_SENTINEL",
        }
        with fixture_server() as upstream:
            with receipt_outage_proxy(upstream, outage) as origin:
                with TestClient(create_app(
                        store, origin, output, operation_mode="FIXTURE")) as client:
                    created = client.put("/profiles", json=profile)
                    created.raise_for_status()

                    discovery = client.post("/discovery", json={
                        "profile_id": profile_id,
                        "request_id": "phase-t-291-failure-discovery",
                    })
                    assert discovery.status_code == 202, discovery.text
                    _complete(store, origin, output, discovery.json()["operation_id"])

                    listed = client.get("/jobs", params={"profile_id": profile_id})
                    listed.raise_for_status()
                    job = next(
                        row for row in listed.json()["jobs"]
                        if row["requisition"] == "B"
                    )
                    identity = client.post(
                        f"/profiles/{profile_id}/jobs/{job['id']}"
                        "/fixture-company-identity",
                        json={"confirmed_company_name": job["company"]},
                    )
                    identity.raise_for_status()

                    prepared = client.post("/applications", json={
                        "profile_id": profile_id,
                        "job_id": job["id"],
                        "request_id": "phase-t-291-failure-prepare",
                    })
                    assert prepared.status_code == 202, prepared.text
                    application_id = prepared.json()["application_id"]
                    _complete(store, origin, output, prepared.json()["operation_id"])
                    documents = client.get(
                        f"/profiles/{profile_id}/applications/{application_id}/documents"
                    )
                    documents.raise_for_status()
                    assert {row["kind"] for row in documents.json()["documents"]} == {
                        "resume", "cover-letter",
                    }

                    preflight = client.post(
                        f"/profiles/{profile_id}/applications/{application_id}/mock-run",
                        json={"submit": False},
                    )
                    assert preflight.status_code == 202, preflight.text
                    with patch.dict(
                            os.environ, _worker_env(store, origin, output), clear=False):
                        blocked = execute_operation(preflight.json()["operation_id"])
                    assert blocked["status"] == "BLOCKED", blocked
                    blocked_app = client.get(
                        f"/profiles/{profile_id}/applications/{application_id}"
                    )
                    blocked_app.raise_for_status()
                    question_preflight = blocked_app.json()["question_preflight"]
                    assert question_preflight["reason"] == (
                        "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED"
                    )
                    assert httpx.get(
                        upstream + "/_test/request-counts", trust_env=False
                    ).json() == {"review": 0, "submit": 0}

                    fingerprint = question_preflight["metadata_fingerprint"]
                    for question_id, label in (
                        ("country", "Country"),
                        ("remote", "Remote role"),
                        ("fixture_question", "Approved fixture answer"),
                    ):
                        review = client.post(
                            f"/profiles/{profile_id}/applications/{application_id}"
                            "/answers/review",
                            json={
                                "question_id": question_id,
                                "question": label,
                                "answer_id": question_id,
                                "form_fingerprint": fingerprint,
                            },
                        )
                        assert review.status_code == 201, review.text

                    outage["enabled"] = True
                    submitted = client.post(
                        f"/profiles/{profile_id}/applications/{application_id}/mock-run",
                        json={"submit": True},
                    )
                    assert submitted.status_code == 202, submitted.text
                    operation_id = submitted.json()["operation_id"]
                    with patch.dict(
                            os.environ, _worker_env(store, origin, output), clear=False):
                        failed = execute_operation(operation_id)
                    assert failed["status"] == "DEAD_LETTERED", failed
                    assert outage["hits"] >= 1
                    sentinel = outage["sentinel"]
                    assert outage["hits"] == 2, (
                        "verification and reconciliation receipt reads must fail"
                    )

                    op_response = client.get(f"/operations/{operation_id}")
                    op_response.raise_for_status()
                    operation = op_response.json()
                    assert (
                        operation["state"], operation["error"],
                        operation["attempt_count"], operation["retry_count"],
                    ) == ("DEAD_LETTERED", "ValueError", 1, 0)
                    assert operation["recovery_metadata"] == {
                        "action": "MANUAL_REVIEW",
                    }
                    assert operation["completed_at"]
                    assert operation["dead_lettered_at"]
                    assert sentinel not in json.dumps(operation)

                    dlq_response = client.get(
                        "/operations/dead-letter-queue",
                        params={"profile_id": profile_id},
                    )
                    dlq_response.raise_for_status()
                    dead_letter_queue = dlq_response.json()
                    assert dead_letter_queue["count"] == 1
                    dead_letter, = dead_letter_queue["operations"]
                    assert dead_letter["id"] == operation_id
                    assert dead_letter["retryable"] is False
                    assert dead_letter["retry_blocked_reason"] == (
                        "RECONCILIATION_REQUIRED"
                    )
                    assert sentinel not in json.dumps(dead_letter_queue)

                    refused_retry = client.post(
                        f"/operations/{operation_id}/retry")
                    assert refused_retry.status_code == 409, refused_retry.text
                    assert refused_retry.json()["detail"]["code"] == (
                        "RECONCILIATION_REQUIRED"
                    )

                    app_response = client.get(
                        f"/profiles/{profile_id}/applications/{application_id}")
                    app_response.raise_for_status()
                    uncertain_app = app_response.json()
                    assert uncertain_app["state"] == "SUBMISSION_UNCONFIRMED"
                    assert uncertain_app["confirmation"] is None
                    assert len(uncertain_app["attempts"]) == 1
                    assert uncertain_app["attempts"][0]["state"] == (
                        "SUBMISSION_UNCONFIRMED"
                    )
                    assert sentinel not in json.dumps(uncertain_app)
                    attempts_before = [
                        dict(row) for row in uncertain_app["attempts"]
                    ]

                    assert httpx.get(
                        upstream + "/_test/request-counts", trust_env=False
                    ).json() == {"review": 1, "submit": 1}
                    receipt = httpx.get(
                        upstream + f"/ats/receipts/{application_id}",
                        trust_env=False,
                    )
                    receipt.raise_for_status()
                    assert receipt.json()["submission_count"] == 1

                # Restart the mounted API and store against the same durable
                # SQLite database; the loopback fixture remains the provider.
                store.engine.dispose()
                restarted_store = Store(database_url)
                try:
                    with TestClient(create_app(
                            restarted_store, origin, output,
                            operation_mode="FIXTURE")) as client:
                        persisted = client.get(
                            f"/operations/{operation_id}")
                        persisted.raise_for_status()
                        persisted_operation = persisted.json()
                        assert (
                            persisted_operation["state"],
                            persisted_operation["error"],
                            persisted_operation["attempt_count"],
                        ) == ("DEAD_LETTERED", "ValueError", 1)

                        persisted_app = client.get(
                            f"/profiles/{profile_id}/applications/{application_id}")
                        persisted_app.raise_for_status()
                        persisted_read = persisted_app.json()
                        assert persisted_read["state"] == "SUBMISSION_UNCONFIRMED"
                        assert [
                            dict(row) for row in persisted_read["attempts"]
                        ] == attempts_before

                        outage["enabled"] = False
                        with patch(
                                "services.applications.mock_adapter.sync_playwright",
                                side_effect=AssertionError(
                                    "Receipt-only confirmation check must not "
                                    "open Chromium")):
                            checked = client.post(
                                f"/profiles/{profile_id}/applications/"
                                f"{application_id}/confirmation-check",
                                json={"request_id": "phase-t-291-failure-check"},
                            )
                        assert checked.status_code == 200, checked.text
                        result = checked.json()
                        assert result["status"] == "CONFIRMED"
                        assert result["application_state"] == "CONFIRMED"
                        assert result["provider_receipt_verified"] is True
                        assert result["confirmation_source"] == "RECEIPT_LOOKUP"
                        assert result["browser_started"] is False
                        assert result["submission_attempted"] is False

                        confirmed_response = client.get(
                            f"/profiles/{profile_id}/applications/{application_id}")
                        confirmed_response.raise_for_status()
                        confirmed = confirmed_response.json()
                        assert confirmed["state"] == "CONFIRMED"
                        assert confirmed["confirmation"]["submission_count"] == 1
                        assert confirmed["confirmation"]["receipt"].startswith(
                            "MOCK-")
                        assert [
                            dict(row) for row in confirmed["attempts"]
                        ] == attempts_before

                        replay = client.post(
                            f"/profiles/{profile_id}/applications/"
                            f"{application_id}/confirmation-check",
                            json={"request_id": "phase-t-291-failure-check"},
                        )
                        assert replay.status_code == 200, replay.text
                        replayed = replay.json()
                        assert replayed["replayed"] is True
                        assert replayed["check_id"] == result["check_id"]

                        dlq_after = client.get(
                            "/operations/dead-letter-queue",
                            params={"profile_id": profile_id},
                        )
                        dlq_after.raise_for_status()
                        after_row, = dlq_after.json()["operations"]
                        assert after_row["id"] == operation_id
                        assert after_row["retryable"] is False
                        assert after_row["retry_blocked_reason"] == (
                            "APPLICATION_ALREADY_CONFIRMED"
                        )
                        retry_after = client.post(
                            f"/operations/{operation_id}/retry")
                        assert retry_after.status_code == 409, retry_after.text
                        assert retry_after.json()["detail"]["code"] == (
                            "APPLICATION_ALREADY_CONFIRMED"
                        )

                        assert httpx.get(
                            upstream + "/_test/request-counts", trust_env=False
                        ).json() == {"review": 1, "submit": 1}
                        final_receipt = httpx.get(
                            upstream + f"/ats/receipts/{application_id}",
                            trust_env=False,
                        )
                        final_receipt.raise_for_status()
                        assert final_receipt.json()["submission_count"] == 1
                        settings = client.get("/settings")
                        settings.raise_for_status()
                        assert settings.json()[
                            "external_submission_enabled"
                        ] is False
                finally:
                    restarted_store.engine.dispose()
    finally:
        store.engine.dispose()
