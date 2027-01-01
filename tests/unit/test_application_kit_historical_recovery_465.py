"""Durable saved-kit artifact recovery after ordinary profile and job edits.

Uses only synthetic local records and the mounted API. A complete kit is
generated, then the current profile and job snapshots change and the SQLite
Store is reopened. The saved manifest stays readable and every bound immutable
artifact remains downloadable with its exact recorded digest while the current
preview honestly reports stale lineage. Follow-up bytes are refused after a
job input change rather than regenerated from a different draft.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


PROFILE_ID = "fixture"
JOB_ID = "kit-historical-job"
COMPANY_ID = "kit-historical-company"
ROUTE_ID = "kit-historical-route"
APPLICATION_ID = identity(JOB_ID, PROFILE_ID)
TITLE = "Synthetic Historical Kit Engineer"
ANSWER_TEXT = "PRIVATE_SYNTHETIC_HISTORICAL_ANSWER"


def _client(store, output):
    return TestClient(create_app(
        store, "http://127.0.0.1:1", output,
        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
    ))


def test_reopened_saved_kit_artifacts_download_after_profile_and_job_changes(tmp_path):
    database = tmp_path / "kit-historical.sqlite"
    output = tmp_path / "artifacts"
    store = Store(f"sqlite:///{database.as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    profile = deepcopy(PROFILE)
    profile["id"] = PROFILE_ID
    profile["name"] = "Synthetic Historical Applicant"
    version = store.save_profile(profile)
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": COMPANY_ID,
            "name": "Synthetic Historical Systems",
            "domain": "kit-historical.example.test",
        })
        upsert(connection, m.jobs, {
            "id": JOB_ID,
            "company_id": COMPANY_ID,
            "requisition": "kit-historical-465",
            "title": TITLE,
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
            "attributes": {},
        })
        upsert(connection, m.routes, {
            "id": ROUTE_ID,
            "job_id": JOB_ID,
            "company_id": COMPANY_ID,
            "provider": "mock-ats",
            "tenant": "kit-historical-465",
            "requisition": "kit-historical-465",
            "url": "http://127.0.0.1:1/jobs/kit-historical-465",
        })
        connection.execute(m.applications.insert().values(
            id=APPLICATION_ID,
            job_id=JOB_ID,
            route_id=ROUTE_ID,
            profile_id=PROFILE_ID,
            profile_version=version,
            state="PREPARED",
            target="MOCK",
            fact_ids=[],
            trace=[],
            document_version=1,
            created_at="2026-12-27T00:00:00Z",
        ))
    verify_job_company(store, {
        "id": JOB_ID,
        "company_id": COMPANY_ID,
        "company": "Synthetic Historical Systems",
    })
    set_application_pipeline_status(
        store, PROFILE_ID, APPLICATION_ID, "APPLIED", "kit-historical-status")
    base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"
    request = {"generate": True, "answers": [{
        "question": "Do you have a disability?",
        "text": ANSWER_TEXT,
        "reviewed": True,
    }]}

    with _client(store, output) as client:
        prepared = client.post(manifest_url, json=request)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["tailored_resume"]["state"] == "ready"
        assert first["artifacts"]["cover_letter"]["state"] == "ready"
        assert first["artifacts"]["follow_up"]["state"] == "review_required"
        for name in ("tailored_resume", "cover_letter", "draft_answers"):
            assert first["artifacts"][name]["sha256"], name
        follow_up = client.get(versions_url + "/1/follow-up")
        assert follow_up.status_code == 200, follow_up.text
        assert hashlib.sha256(follow_up.content).hexdigest() == (
            first["artifacts"]["follow_up"]["sha256"]["txt"])

        changed = deepcopy(profile)
        changed["name"] = "Synthetic Historical Applicant Edited"
        changed["facts"][0]["text"] += " edited after kit preparation"
        new_profile_version = store.save_profile(changed)
        assert new_profile_version != version
        with store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == JOB_ID,
            ).values(title=TITLE + " II"))
        preview = client.get(manifest_url)
        assert preview.status_code == 200, preview.text
        stale = preview.json()
        assert stale["profile"]["version"] == new_profile_version
        assert stale["job"]["fingerprint"] != first["job"]["fingerprint"]
        assert "stale" in stale["artifacts"]["tailored_resume"]["states"]
        assert "stale_source" in stale["artifacts"]["cover_letter"]["states"]
        assert stale["artifacts"]["draft_answers"]["state"] == "review_required"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            historical = client.get(versions_url + "/1")
            assert historical.status_code == 200, historical.text
            assert historical.json() == first
            assert client.get(versions_url + "/latest").json() == first
            for name in ("tailored_resume", "cover_letter", "draft_answers"):
                artifact = first["artifacts"][name]
                for fmt, digest in artifact["sha256"].items():
                    response = client.get(
                        f"/profiles/{PROFILE_ID}/documents/"
                        f"{artifact['artifact_id']}/{fmt}")
                    assert response.status_code == 200, (name, fmt, response.text)
                    assert hashlib.sha256(response.content).hexdigest() == digest
            answers = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{first['artifacts']['draft_answers']['artifact_id']}/txt")
            assert ANSWER_TEXT.encode("utf-8") in answers.content
            follow_changed = client.get(versions_url + "/1/follow-up")
            assert follow_changed.status_code == 409
            assert follow_changed.json()["detail"]["code"] == (
                "APPLICATION_KIT_FOLLOW_UP_CHANGED")
        with reopened.engine.connect() as connection:
            rows = connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == APPLICATION_ID,
            )).scalars().all()
            assert rows == [1]
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(
                m.applications.c.id == APPLICATION_ID,
            )).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id).where(
                m.operations.c.entity_id == APPLICATION_ID,
            )).first() is None
    finally:
        reopened.engine.dispose()
