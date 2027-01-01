"""Phase T mock runtime acceptance through the mounted public HTTP API.

This is a distinct normal caller from the direct-service fixture slice: a
mounted FastAPI `TestClient`, the public JSON routes and the real local worker
entrypoint drive an owned synthetic mock server and SQLite database. It covers
mock discovery, company/ATS discovery and enrollment, employer enumeration,
deduplication, scoring, document preparation and readback. No browser,
external provider, Docker or real application submission is used.
"""
from copy import deepcopy
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


def _complete(store, origin, output, operation_id):
    with patch.dict(os.environ, {
        "MJOBS_DATABASE_URL": store.url,
        "MJOBS_MOCK_ORIGIN": origin,
        "MJOBS_OUTPUT_DIR": str(output),
        "MJOBS_OPERATION_MODE": "FIXTURE",
    }, clear=False):
        result = execute_operation(operation_id)
    assert result["status"] == "COMPLETED", result
    return result


def test_phase_t_public_api_mock_runtime_readback(tmp_path):
    database = tmp_path / "phase-t-api.db"
    output = tmp_path / "documents"
    store = Store(f"sqlite:///{database.as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        with fixture_server() as origin:
            with TestClient(create_app(store, origin, output, operation_mode="FIXTURE")) as client:
                profile = client.put("/profiles", json=deepcopy(PROFILE))
                profile.raise_for_status()

                admitted = client.post("/discovery", json={
                    "profile_id": "fixture", "request_id": "phase-t-api-discovery",
                })
                assert admitted.status_code == 202, admitted.text
                discovery_id = admitted.json()["operation_id"]
                assert client.get(f"/operations/{discovery_id}").json()["state"] == "QUEUED"
                _complete(store, origin, output, discovery_id)
                assert client.get(f"/operations/{discovery_id}").json()["state"] == "COMPLETED"

                listed = client.get("/jobs", params={"profile_id": "fixture"})
                listed.raise_for_status()
                jobs = {row["requisition"]: row for row in listed.json()["jobs"]}
                assert set(jobs) == {"A", "B"}
                job_a, job_b = jobs["A"], jobs["B"]
                assert job_a["posting_count"] == 3
                assert job_b["posting_count"] == 1
                assert job_a["match_score"] == 100
                assert job_b["match_score"] == 100

                detail_a = client.get(f"/jobs/{job_a['id']}", params={"profile_id": "fixture"})
                detail_a.raise_for_status()
                payload_a = detail_a.json()
                assert {row["source_job_id"] for row in payload_a["postings"]} == {
                    "board-A", "board-A-syndicated", "employer-A",
                }
                assert payload_a["provider"] == "mock-ats"
                assert payload_a["application_url"] == origin + "/ats/apply/A"
                assert payload_a["match"]["score"] == 100
                assert "components" in payload_a["match"]

                detail_b = client.get(f"/jobs/{job_b['id']}", params={"profile_id": "fixture"})
                detail_b.raise_for_status()
                payload_b = detail_b.json()
                assert len(payload_b["postings"]) == 1
                assert payload_b["postings"][0]["source_job_id"] == "employer-B"
                assert payload_b["postings"][0]["source"] == origin + "/ats/example/jobs"
                assert payload_b["application_url"] == origin + "/ats/apply/B"

                sources = client.get("/company-sources/view", params={"profile_id": "fixture"})
                sources.raise_for_status()
                source_rows = sources.json()["company_sources"]
                assert len(source_rows) == 1
                assert source_rows[0]["provider"] == "mock-ats"
                assert source_rows[0]["tenant"] == "example"
                assert source_rows[0]["career_url"] == origin + "/company/careers"

                routes = client.get(f"/jobs/{job_a['id']}/routes", params={"profile_id": "fixture"})
                routes.raise_for_status()
                selected = routes.json()["selected"]
                assert len(selected) == 1
                assert selected[0]["preferred_route"]["provider"] == "mock-ats"

                confirmed = client.post(
                    f"/profiles/fixture/jobs/{job_b['id']}/fixture-company-identity",
                    json={"confirmed_company_name": job_b["company"]},
                )
                confirmed.raise_for_status()

                prepared = client.post("/applications", json={
                    "profile_id": "fixture",
                    "job_id": job_b["id"],
                    "request_id": "phase-t-api-prepare",
                })
                assert prepared.status_code == 202, prepared.text
                application_id = prepared.json()["application_id"]
                preparation_id = prepared.json()["operation_id"]
                _complete(store, origin, output, preparation_id)
                documents = client.get(f"/profiles/fixture/applications/{application_id}/documents")
                documents.raise_for_status()
                rows = documents.json()["documents"]
                assert {row["kind"] for row in rows} == {"resume", "cover-letter"}
                resume = next(row for row in rows if row["kind"] == "resume")
                download = client.get(f"/profiles/fixture/documents/{resume['id']}/txt")
                download.raise_for_status()
                assert "Python" in download.text

                settings = client.get("/settings")
                settings.raise_for_status()
                assert settings.json()["external_submission_enabled"] is False
    finally:
        store.engine.dispose()
