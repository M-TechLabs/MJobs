"""Phase T application and confirmation proof through the mounted public API.

This distinct normal-caller test continues a prepared synthetic mock
application through the per-application answer review gate, a non-submitting
dry run, an explicit hypothetical mock submission, confirmation readback and
idempotent retry. It uses a mounted FastAPI TestClient, the public JSON routes,
the real ``workers.tasks`` operation entrypoint, an owned loopback fixture
server and fresh temporary SQLite storage. No Docker, external provider, live
account or real employer submission is used.
"""
from copy import deepcopy
import os
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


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


def test_phase_t_ordinary_api_application_and_confirmation_291(tmp_path):
    database = tmp_path / "phase-t-apply.db"
    output = tmp_path / "documents"
    store = Store(f"sqlite:///{database.as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile_id = "phase-t-291-" + uuid4().hex[:12]
        profile["id"] = profile_id
        request_counts = lambda: httpx.get(
            origin + "/_test/request-counts", trust_env=False
        ).json()
        with fixture_server() as origin:
            with TestClient(create_app(
                store, origin, output, operation_mode="FIXTURE"
            )) as client:
                created = client.put("/profiles", json=profile)
                created.raise_for_status()

                discovery = client.post("/discovery", json={
                    "profile_id": profile_id,
                    "request_id": "phase-t-291-discovery",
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
                    f"/profiles/{profile_id}/jobs/{job['id']}/fixture-company-identity",
                    json={"confirmed_company_name": job["company"]},
                )
                identity.raise_for_status()

                prepared = client.post("/applications", json={
                    "profile_id": profile_id,
                    "job_id": job["id"],
                    "request_id": "phase-t-291-prepare",
                })
                assert prepared.status_code == 202, prepared.text
                application_id = prepared.json()["application_id"]
                _complete(store, origin, output, prepared.json()["operation_id"])
                documents = client.get(
                    f"/profiles/{profile_id}/applications/{application_id}/documents"
                )
                documents.raise_for_status()
                document_rows = documents.json()["documents"]
                assert {row["kind"] for row in document_rows} == {
                    "resume", "cover-letter",
                }
                resume = next(row for row in document_rows if row["kind"] == "resume")
                download = client.get(
                    f"/profiles/{profile_id}/documents/{resume['id']}/txt"
                )
                download.raise_for_status()
                assert "Python" in download.text

                # A saved-answer dry run stops at per-application review and
                # never posts a mock form review or submission.
                preflight = client.post(
                    f"/profiles/{profile_id}/applications/{application_id}/mock-run",
                    json={"submit": False},
                )
                assert preflight.status_code == 202, preflight.text
                with patch.dict(
                    os.environ, _worker_env(store, origin, output), clear=False
                ):
                    blocked = execute_operation(preflight.json()["operation_id"])
                assert blocked["status"] == "BLOCKED", blocked
                blocked_read = client.get(
                    f"/profiles/{profile_id}/applications/{application_id}"
                )
                blocked_read.raise_for_status()
                blocked_app = blocked_read.json()
                assert blocked_app["state"] == "REVIEW_REQUIRED"
                question_preflight = blocked_app["question_preflight"]
                assert question_preflight["reason"] == (
                    "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED"
                )
                assert question_preflight["metadata_fingerprint"]
                assert request_counts() == {"review": 0, "submit": 0}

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

                submitted = client.post(
                    f"/profiles/{profile_id}/applications/{application_id}/mock-run",
                    json={"submit": True},
                )
                assert submitted.status_code == 202, submitted.text
                operation_id = submitted.json()["operation_id"]
                _complete(store, origin, output, operation_id)
                assert request_counts() == {"review": 1, "submit": 1}
                confirmed_read = client.get(
                    f"/profiles/{profile_id}/applications/{application_id}"
                )
                confirmed_read.raise_for_status()
                confirmed_app = confirmed_read.json()
                assert confirmed_app["state"] == "CONFIRMED"
                confirmation = confirmed_app["confirmation"]
                assert confirmation["submission_count"] == 1
                assert confirmation["receipt"].startswith("MOCK-")
                assert confirmed_app["attempts"]

                retry = client.post(
                    f"/profiles/{profile_id}/applications/{application_id}/mock-run",
                    json={"submit": True},
                )
                assert retry.status_code == 202, retry.text
                assert retry.json()["operation_id"] == operation_id
                retried_read = client.get(
                    f"/profiles/{profile_id}/applications/{application_id}"
                )
                retried_read.raise_for_status()
                assert retried_read.json()["confirmation"]["submission_count"] == 1
                assert request_counts() == {"review": 1, "submit": 1}
                settings = client.get("/settings")
                settings.raise_for_status()
                assert settings.json()["external_submission_enabled"] is False
    finally:
        store.engine.dispose()
