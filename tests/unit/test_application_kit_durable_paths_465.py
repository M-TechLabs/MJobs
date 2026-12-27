"""Durable Application Kit readback across reopened Stores on disjoint paths.

Two independent synthetic workspaces use separate temporary SQLite databases
and artifact directories. Each prepares an initial review-only version, records
the ordinary user-reported APPLIED status through the mounted API, prepares a
follow-up version, then reopens a fresh Store and API client. Each workspace
reads back both immutable versions, downloads only the exact follow-up bound to
the later version, replays preparation idempotently, and leaves the application
review-only with no submission or queued operation.
"""
from __future__ import annotations

import hashlib
import re
from copy import deepcopy

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE
from services.applications.kit_manifest import _fact_fingerprint


def test_historical_document_facts_survive_profile_changes_and_reopen(tmp_path):
    database, artifacts = _create_workspace(tmp_path, "app-alpha", "Engineer", "synthetic-alpha")
    store = Store(f"sqlite:///{database.as_posix()}")
    base = "/profiles/fixture/applications/app-alpha"
    original = store.profile("fixture")
    fact = next(row for row in original["facts"] if row["fact_id"] == "python")
    expected = _fact_fingerprint(fact)
    with _client(store, artifacts) as client:
        fingerprint = client.get(base + "/application-kit-manifest").json()["job"]["fingerprint"]
        with store.engine.begin() as connection:
            connection.execute(m.documents.insert().values(
                id="synthetic-resume", application_id="app-alpha", kind="resume", version=1,
                profile_version=original["version"], files={}, fact_ids=["python"], sha256={},
                template="fixture", created_at="2026-12-27T00:00:00Z",
                generation_context={"job_fingerprint": fingerprint}))
        before = client.post(base + "/application-kit-manifest").json()
        changed = deepcopy(PROFILE)
        changed["facts"][0]["text"] += " changed"
        store.save_profile(changed)
        after = client.post(base + "/application-kit-manifest").json()
        binding = after["artifacts"]["tailored_resume"]
        assert binding["source_facts"] == [{"fact_id": "python", "fingerprint": expected}]
        assert "stale" in binding["states"]
        assert "stale_source" in binding["states"]
        assert after["manifest_version"] == 2
        assert before["artifacts"]["tailored_resume"]["source_facts"] == binding["source_facts"]
    store.engine.dispose()
    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, artifacts) as client:
            assert client.get(base + "/application-kit-manifests/1").json() == before
            assert client.get(base + "/application-kit-manifests/latest").json() == after
            assert client.post(base + "/application-kit-manifest").json() == after
    finally:
        reopened.engine.dispose()

WORKSPACES = (
    ("app-alpha", "Synthetic Kit Alpha Engineer", "synthetic-alpha"),
    ("app-beta", "Synthetic Kit Beta Engineer", "synthetic-beta"),
)


def _create_workspace(root, application_id, title, tenant):
    database = root / "kit.sqlite"
    artifacts = root / "artifacts"
    store = Store(f"sqlite:///{database.as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    profile_version = store.save_profile(dict(PROFILE))
    company_id = f"{tenant}-company"
    job_id = f"{tenant}-job"
    route_id = f"{tenant}-route"
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": company_id,
            "name": "Synthetic Kit Systems",
            "domain": "kit.example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": job_id,
            "company_id": company_id,
            "requisition": tenant,
            "title": title,
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": route_id,
            "job_id": job_id,
            "company_id": company_id,
            "provider": "workday",
            "tenant": tenant,
            "requisition": tenant,
            "url": f"https://jobs.example.invalid/{tenant}",
        })
        connection.execute(m.applications.insert().values(
            id=application_id,
            job_id=job_id,
            route_id=route_id,
            profile_id="fixture",
            profile_version=profile_version,
            state="PREPARED",
            target="REAL",
            fact_ids=[],
            trace=[],
            created_at="2026-12-27T00:00:00Z",
        ))
    return database, artifacts


def _client(store, artifacts):
    return TestClient(create_app(
        store, "http://127.0.0.1:1", artifacts,
        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
    ))


def test_reopened_disjoint_workspaces_keep_exact_durable_kit_versions(tmp_path):
    prepared = {}
    for application_id, title, tenant in WORKSPACES:
        root = tmp_path / tenant
        root.mkdir()
        database, artifacts = _create_workspace(root, application_id, title, tenant)
        base = f"/profiles/fixture/applications/{application_id}"
        prepare_url = f"{base}/application-kit-manifest"
        store = Store(f"sqlite:///{database.as_posix()}")
        try:
            with _client(store, artifacts) as client:
                response = client.post(prepare_url)
                assert response.status_code == 200, response.text
                first = response.json()
                assert first["manifest_version"] == 1
                assert first["application_id"] == application_id
                assert first["artifacts"]["follow_up"]["state"] == "missing"
                assert first["mode"] == "PREPARATION_ONLY"
                assert first["submission_authorized"] is False
                assert first["send_authorized"] is False

                tracked = client.put(f"{base}/tracking/status", json={
                    "status": "APPLIED",
                    "request_id": f"{tenant}-applied",
                })
                assert tracked.status_code == 200, tracked.text
                assert tracked.json()["status"] == "APPLIED"

                response = client.post(prepare_url)
                assert response.status_code == 200, response.text
                second = response.json()
                assert second["manifest_version"] == 2
                assert second["manifest_id"] != first["manifest_id"]
                assert second["mode"] == "PREPARATION_ONLY"
                assert second["submission_authorized"] is False
                assert second["send_authorized"] is False
                follow_up = second["artifacts"]["follow_up"]
                assert follow_up["state"] == "review_required"
                assert "pending_fact" in follow_up["states"]
                assert re.fullmatch(r"[0-9a-f]{64}", follow_up["sha256"]["txt"])
                for name, artifact in second["artifacts"].items():
                    if artifact["state"] == "missing":
                        continue
                    assert artifact["job_id"] == f"{tenant}-job", name
                    assert artifact["profile_id"] == "fixture", name
                    assert artifact["job_fingerprint"] == second["job"]["fingerprint"], name
        finally:
            store.engine.dispose()

        prepared[application_id] = {
            "database": database,
            "artifacts": artifacts,
            "base": base,
            "prepare_url": prepare_url,
            "versions_url": f"{base}/application-kit-manifests",
            "title": title,
            "tenant": tenant,
            "first": first,
            "second": second,
        }

    paths = [entry["database"] for entry in prepared.values()]
    assert len(set(paths)) == len(paths)
    assert all(path.is_file() for path in paths)

    for application_id, entry in prepared.items():
        store = Store(f"sqlite:///{entry['database'].as_posix()}")
        try:
            with _client(store, entry["artifacts"]) as client:
                versions_url = entry["versions_url"]
                for suffix, expected in (
                    ("/latest", entry["second"]),
                    ("/1", entry["first"]),
                    ("/2", entry["second"]),
                ):
                    readback = client.get(versions_url + suffix)
                    assert readback.status_code == 200, readback.text
                    assert readback.json() == expected
                assert client.get(versions_url + "/3").status_code == 404
                assert client.get(versions_url + "/1/follow-up").status_code == 404
                download = client.get(versions_url + "/2/follow-up")
                assert download.status_code == 200, download.text
                assert hashlib.sha256(download.content).hexdigest() == (
                    entry["second"]["artifacts"]["follow_up"]["sha256"]["txt"]
                )
                assert (
                    f"I applied for the {entry['title']} position".encode()
                    in download.content
                )

                replay = client.post(entry["prepare_url"])
                assert replay.status_code == 200, replay.text
                assert replay.json() == entry["second"]
                assert client.get(versions_url + "/3").status_code == 404

                for other_id in prepared:
                    if other_id == application_id:
                        continue
                    foreign = f"/profiles/fixture/applications/{other_id}"
                    assert client.get(foreign + "/application-kit-manifest").status_code == 404
                    assert client.get(foreign + "/application-kit-manifests/latest").status_code == 404

            with store.engine.connect() as connection:
                rows = connection.execute(select(
                    m.application_kit_manifests.c.manifest_version,
                    m.application_kit_manifests.c.application_id,
                ).where(
                    m.application_kit_manifests.c.application_id == application_id,
                ).order_by(m.application_kit_manifests.c.manifest_version)).all()
                assert rows == [(1, application_id), (2, application_id)]
                audits = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "APPLICATION_KIT_PREPARED",
                )).mappings().all()
                assert len(audits) == 2
                assert sorted(
                    row["payload"]["manifest_version"] for row in audits
                ) == [1, 2]
                assert all(row["payload"]["submission_authorized"] is False for row in audits)
                assert all(row["payload"]["send_authorized"] is False for row in audits)
                application = connection.execute(select(
                    m.applications.c.state,
                    m.applications.c.submitted_at,
                    m.applications.c.confirmation,
                ).where(m.applications.c.id == application_id)).one()
                assert tuple(application) == ("PREPARED", None, None)
                assert connection.execute(select(m.operations.c.id)).first() is None
        finally:
            store.engine.dispose()
