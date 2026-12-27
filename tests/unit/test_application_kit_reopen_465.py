"""Application Kit version readback after reopening a synthetic workspace."""

import hashlib

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE


def test_reopened_kit_keeps_both_versions_after_user_reports_applied(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'kit.db').as_posix()}"
    output_dir = tmp_path / "artifacts"
    base = "/profiles/fixture/applications/app"
    prepare_url = f"{base}/application-kit-manifest"
    versions_url = f"{base}/application-kit-manifests"
    store = Store(database_url)
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile_version = store.save_profile(dict(PROFILE))
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "co", "name": "Synthetic Co", "domain": "example.invalid",
            })
            upsert(connection, m.jobs, {
                "id": "job", "company_id": "co", "requisition": "r", "title": "Engineer",
                "description": "Synthetic role", "skills": [], "location": "Remote",
                "remote_type": "REMOTE",
            })
            upsert(connection, m.routes, {
                "id": "route", "job_id": "job", "company_id": "co", "provider": "workday",
                "tenant": "t", "requisition": "r", "url": "https://jobs.example.invalid/r",
            })
            connection.execute(m.applications.insert().values(
                id="app", job_id="job", route_id="route", profile_id="fixture",
                profile_version=profile_version, state="PREPARED", target="REAL",
                fact_ids=[], trace=[], created_at="2026-12-18T00:00:00Z",
            ))

        with TestClient(create_app(store, "http://127.0.0.1:1", output_dir,
                                   "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
            prepared = client.post(prepare_url)
            assert prepared.status_code == 200, prepared.text
            first = prepared.json()
            assert first["manifest_version"] == 1
            assert first["artifacts"]["follow_up"]["state"] == "missing"

            tracked = client.put(f"{base}/tracking/status", json={
                "status": "APPLIED", "request_id": "synthetic-kit-applied",
            })
            assert tracked.status_code == 200, tracked.text
            assert tracked.json()["status"] == "APPLIED"

            prepared = client.post(prepare_url)
            assert prepared.status_code == 200, prepared.text
            second = prepared.json()
            assert second["manifest_version"] == 2
            assert second["manifest_id"] != first["manifest_id"]
            follow_up = second["artifacts"]["follow_up"]
            assert "pending_fact" in follow_up["states"]
            for manifest in (first, second):
                assert manifest["submission_authorized"] is manifest["send_authorized"] is False
    finally:
        store.engine.dispose()

    reopened = Store(database_url)
    try:
        with TestClient(create_app(reopened, "http://127.0.0.1:1", output_dir,
                                   "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
            for suffix, expected in (("1", first), ("2", second), ("latest", second)):
                readback = client.get(f"{versions_url}/{suffix}")
                assert readback.status_code == 200, readback.text
                assert readback.json() == expected

            assert client.get(f"{versions_url}/1/follow-up").status_code == 404
            download = client.get(f"{versions_url}/2/follow-up")
            assert download.status_code == 200, download.text
            assert hashlib.sha256(download.content).hexdigest() == follow_up["sha256"]["txt"]

            replay = client.post(prepare_url)
            assert replay.status_code == 200, replay.text
            assert replay.json() == second
            assert client.get(f"{versions_url}/3").status_code == 404

        with reopened.engine.connect() as connection:
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at, m.applications.c.confirmation,
            ).where(m.applications.c.id == "app")).one()
            assert application == ("PREPARED", None, None)
            assert connection.execute(select(m.operations.c.id)).first() is None
    finally:
        reopened.engine.dispose()
