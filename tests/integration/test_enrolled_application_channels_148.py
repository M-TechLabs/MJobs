"""Run real enrollment records through channel fan-out and read back histories."""

import os
from copy import deepcopy
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.dedupe.routes import load_job_routes
from tests.integration.enrolled_application_channels_fixture import (
    COMPANY_ID,
    GREENHOUSE_ROUTE,
    JOB_ID,
    ROUTES,
    enroll_channel_boards,
    seed_linked_job,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


@pytest.mark.parametrize("canonical_route_id", [None, GREENHOUSE_ROUTE])
def test_enrolled_channels_keep_separate_history(tmp_path, canonical_route_id):
    db_url = f"sqlite:///{(tmp_path / 'channels.db').as_posix()}"
    dead_origin = "http://127.0.0.1:1"
    routes = {
        JOB_ID if route_id == canonical_route_id else route_id: target
        for route_id, target in ROUTES.items()
    }

    def client(store):
        return TestClient(create_app(
            store, dead_origin, tmp_path, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        ))

    def application_path(application_id):
        return f"/profiles/fixture/applications/{application_id}"

    def read(api, path):
        response = api.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    store = Store(db_url)
    request = {
        "job_id": JOB_ID, "profile_id": "fixture",
        "request_id": "enrolled-channel-fanout", "route_mode": "ALL_DISTINCT",
    }
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile.setdefault("preferences", {})["application_channel_policy"] = "SEPARATE_APPLICATIONS"
        store.save_profile(profile)
        seed_linked_job(store, "fixture", routes)
        with client(store) as api:
            unverified = api.post("/applications", json=request)
            assert unverified.status_code == 409, unverified.text
            assert unverified.json()["detail"] == "APPLICATION_CHANNEL_EVIDENCE_REQUIRED"
            assert store.count("applications") == 0

            enrollments = enroll_channel_boards(store, "fixture")
            assert [(row["provider"], row["tenant"], row["jobs_imported"]) for row in enrollments] == [
                ("greenhouse", "acme", 1), ("lever", "global:acme", 1),
            ]
            with store.engine.connect() as connection:
                for enrollment in enrollments:
                    source, tenant, posting = connection.execute(
                        select(m.company_sources.c.company_id,
                               m.company_ats_tenants.c.tenant_identifier, m.postings.c.job_id)
                        .select_from(m.company_sources
                                     .join(m.company_ats_tenants)
                                     .join(m.postings, m.postings.c.source == m.company_sources.c.endpoint))
                        .where(m.company_sources.c.id == enrollment["company_source_id"])
                    ).one()
                    assert (source, tenant, posting) == (COMPANY_ID, enrollment["tenant"], JOB_ID)
            assert {row["id"]: row["authority"] for row in load_job_routes(store, JOB_ID, "fixture")} == {
                route_id: "VERIFIED_ATS" for route_id in routes
            }

            accepted = api.post("/applications", json=request)
            assert accepted.status_code == 202, accepted.text
            fanout = accepted.json()
            assert set(fanout["route_ids"]) == set(routes)
            assert len(set(fanout["application_ids"])) == 2
            with patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": db_url,
                "MJOBS_OUTPUT_DIR": str(tmp_path),
                "MJOBS_MOCK_ORIGIN": dead_origin,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_NOTIFICATIONS_ENABLED": "0",
            }), patch("workers.tasks.apply_mock", side_effect=AssertionError("Preparation cannot submit")):
                result = execute_operation(fanout["operation_id"])
            assert result["status"] == "COMPLETED", result
            replay = api.post("/applications", json=request)
            assert replay.status_code == 202, replay.text
            assert replay.json()["operation_id"] == fanout["operation_id"]

            expected = {}
            for application_id in fanout["application_ids"]:
                path = application_path(application_id)
                detail = read(api, path)
                provider = routes[detail["route_id"]][0]
                status = {"greenhouse": "READY", "lever": "SAVED"}[provider]
                note = f"Synthetic {provider} history"
                expected[application_id] = (detail["route_id"], detail["channel_identity"], status, note)
                changed = api.put(f"{path}/tracking/status", json={
                    "status": status, "request_id": "same-status-request-key",
                })
                assert changed.status_code == 200, changed.text
                added = api.post(f"{path}/tracking/notes", json={
                    "text": note, "request_id": "same-note-request-key",
                })
                assert added.status_code == 201, added.text
    finally:
        store.engine.dispose()

    reopened = Store(db_url)
    try:
        assert reopened.count("applications") == 2
        assert reopened.count(m.attempts.name) == 0
        assert {value[0] for value in expected.values()} == set(routes)
        proofs = {value[1] for value in expected.values()}
        assert len(proofs) == 2 and None not in proofs
        document_ids = set()
        with client(reopened) as api:
            for application_id, (route_id, proof, status, note) in expected.items():
                path = application_path(application_id)
                detail = read(api, path)
                assert detail["route_id"] == route_id
                assert detail["channel_identity"] == proof
                history = read(api, f"{path}/tracking")
                assert history["status"] == status
                assert [event["type"] for event in history["history"]] == ["status", "note"]
                assert history["history"][0]["status"] == status
                assert [event["text"] for event in history["notes"]] == [note]
                documents = read(api, f"{path}/documents")["documents"]
                assert {"resume", "cover-letter"} <= {doc["kind"] for doc in documents}
                assert {doc["application_id"] for doc in documents} == {application_id}
                ids = {doc["id"] for doc in documents}
                assert document_ids.isdisjoint(ids)
                document_ids.update(ids)
    finally:
        reopened.engine.dispose()
