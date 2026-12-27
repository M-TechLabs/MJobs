"""Disjoint ordinary-caller binding integrity checks for #465 / MJ-REF-054.

Uses only synthetic local records, temporary SQLite databases and mounted API
clients. Covers failed edited-answer retries and reopened persisted-manifest
lineage validation without provider, network or submission behavior.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


PROFILE_ID = "fixture"
QUESTION = "Preferred working language?"


def _create_application(tmp_path: Path, *, name: str, applied: bool = False):
    root = tmp_path / name
    root.mkdir()
    database = root / "kit.sqlite"
    output = root / "artifacts"
    store = Store(f"sqlite:///{database.as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    version = store.save_profile(dict(PROFILE))
    company_id = f"{name}-co"
    job_id = f"{name}-job"
    route_id = f"{name}-route"
    app_id = identity(name, PROFILE_ID)
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": company_id,
            "name": "Synthetic Binding Co",
            "domain": f"{name}.example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": job_id,
            "company_id": company_id,
            "requisition": name,
            "title": "Synthetic Binding Engineer",
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": route_id,
            "job_id": job_id,
            "company_id": company_id,
            "provider": "mock-ats",
            "tenant": name,
            "requisition": name,
            "url": f"http://127.0.0.1:1/jobs/{name}",
        })
        connection.execute(m.applications.insert().values(
            id=app_id,
            job_id=job_id,
            route_id=route_id,
            profile_id=PROFILE_ID,
            profile_version=version,
            state="PREPARED",
            target="MOCK",
            fact_ids=[],
            trace=[],
            created_at="2026-12-27T00:00:00Z",
        ))
    verify_job_company(store, {
        "id": job_id,
        "company_id": company_id,
        "company": "Synthetic Binding Co",
    })
    if applied:
        set_application_pipeline_status(
            store, PROFILE_ID, app_id, "APPLIED", f"{name}-status")
    return store, database, output, app_id


def _client(store, output):
    return TestClient(create_app(
        store, "http://127.0.0.1:1", output,
        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
    ))


def _insert_mocked_documents(store, app_id):
    from services.applications.kit_manifest import (
        _build_manifest_on_connection,
    )

    with store.engine.connect() as connection:
        manifest = _build_manifest_on_connection(
            store, connection, PROFILE_ID, app_id)
    fingerprint = manifest["job"]["fingerprint"]
    version = store.profile(PROFILE_ID)["version"]
    documents = []
    with store.engine.begin() as connection:
        for kind in ("resume", "cover-letter"):
            document_id = f"{app_id}-{kind}"
            digest = hashlib.sha256(f"synthetic {kind}".encode("utf-8")).hexdigest()
            connection.execute(m.documents.insert().values(
                id=document_id,
                application_id=app_id,
                kind=kind,
                version=1,
                profile_version=version,
                files={},
                fact_ids=["python"],
                sha256={"txt": digest},
                template="fixture",
                created_at="2026-12-27T00:00:00Z",
                generation_context={"job_fingerprint": fingerprint},
            ))
            documents.append((document_id, digest))
    return fingerprint, documents


def test_failed_edited_answer_export_omits_prior_export_across_reopen(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="answer-retry", applied=True)
    _insert_mocked_documents(store, app_id)
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"

    def request(text):
        return {"generate": True, "answers": [{
            "question": QUESTION, "text": text, "reviewed": True,
        }]}

    first_text = "English fixture"
    edited_text = "English and Spanish fixture"
    with _client(store, output) as client:
        first_response = client.post(manifest_url, json=request(first_text))
        assert first_response.status_code == 200, first_response.text
        first = first_response.json()
        assert first["manifest_version"] == 1
        first_draft = first["artifacts"]["draft_answers"]
        first_document_id = first_draft["artifact_id"]
        first_digest = first_draft["sha256"]["txt"]
        assert first_digest == hashlib.sha256(
            f"Question: {QUESTION}\nAnswer: {first_text}\n".encode("utf-8")
        ).hexdigest()
        downloaded = client.get(f"/profiles/{PROFILE_ID}/documents/{first_document_id}/txt")
        assert downloaded.status_code == 200
        assert hashlib.sha256(downloaded.content).hexdigest() == first_digest
        assert first_text.encode("utf-8") in downloaded.content
        assert first["artifacts"]["follow_up"]["state"] == "review_required"
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            with patch(
                "services.documents.answers.export_answers",
                side_effect=OSError("private synthetic storage failure"),
            ):
                failed_response = client.post(manifest_url, json=request(edited_text))
                assert failed_response.status_code == 200, failed_response.text
                second = failed_response.json()
                assert second["manifest_version"] == 2
                assert second["manifest_id"] != first["manifest_id"]
                assert second["mode"] == "PREPARATION_ONLY"
                assert second["submission_authorized"] is False
                assert second["send_authorized"] is False
                assert second["review_required"] is True
                failed_draft = second["artifacts"]["draft_answers"]
                assert failed_draft["state"] == "missing"
                assert failed_draft["states"] == ["generation_failed"]
                assert failed_draft["review_required"] is True
                assert failed_draft["generation_error"] == "ANSWER_EXPORT_FAILED"
                for field in ("artifact_id", "version", "sha256"):
                    assert field not in failed_draft
                assert "private synthetic storage failure" not in failed_response.text
                assert client.post(manifest_url, json=request(edited_text)).json() == second

            assert client.get(base + "/application-kit-manifests/1").json() == first
            assert client.get(base + "/application-kit-manifests/latest").json() == second
            prior = client.get(
                f"/profiles/{PROFILE_ID}/documents/{first_document_id}/txt")
            assert prior.status_code == 200
            assert hashlib.sha256(prior.content).hexdigest() == first_digest

            retried_response = client.post(manifest_url, json=request(edited_text))
            assert retried_response.status_code == 200, retried_response.text
            third = retried_response.json()
            assert third["manifest_version"] == 3
            retried_draft = third["artifacts"]["draft_answers"]
            assert retried_draft["artifact_id"] != first_document_id
            assert retried_draft["version"] == 2
            assert retried_draft["sha256"]["txt"] != first_digest
            assert retried_draft["state"] == "review_required"
            assert "unsupported" in retried_draft["states"]
            assert client.get(base + "/application-kit-manifests/2").json() == second
            payload = client.get(
                f"/profiles/{PROFILE_ID}/documents/"
                f"{retried_draft['artifact_id']}/txt")
            assert payload.status_code == 200
            assert hashlib.sha256(payload.content).hexdigest() == (
                retried_draft["sha256"]["txt"])
    finally:
        reopened.engine.dispose()

    with reopened.engine.connect() as connection:
        rows = connection.execute(select(
            m.application_kit_manifests.c.manifest_version,
        ).where(
            m.application_kit_manifests.c.application_id == app_id,
        ).order_by(m.application_kit_manifests.c.manifest_version)).scalars().all()
        assert rows == [1, 2, 3]
        exports = connection.execute(select(m.documents.c.version).where(
            m.documents.c.application_id == app_id,
            m.documents.c.kind == "application-answer-export",
        ).order_by(m.documents.c.version)).scalars().all()
        assert exports == [1, 2]
        application = connection.execute(select(
            m.applications.c.state, m.applications.c.submitted_at,
        ).where(m.applications.c.id == app_id)).one()
        assert tuple(application) == ("PREPARED", None)
        assert connection.execute(select(m.operations.c.id)).first() is None


def test_reopened_mismatched_persisted_manifest_and_digests_fail_closed(tmp_path):
    store, database, output, app_id = _create_application(
        tmp_path, name="binding-mismatch")
    fingerprint, documents = _insert_mocked_documents(store, app_id)
    document_id, original_digest = documents[0]
    base = f"/profiles/{PROFILE_ID}/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    versions_url = base + "/application-kit-manifests"

    with _client(store, output) as client:
        prepared = client.post(manifest_url)
        assert prepared.status_code == 200, prepared.text
        first = prepared.json()
        assert first["manifest_version"] == 1
        assert first["artifacts"]["tailored_resume"]["state"] == "ready"
        assert first["job"]["fingerprint"] == fingerprint
    store.engine.dispose()

    reopened = Store(f"sqlite:///{database.as_posix()}")
    try:
        with _client(reopened, output) as client:
            assert client.get(versions_url + "/1").json() == first
            with reopened.engine.begin() as connection:
                connection.execute(update(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                    m.application_kit_manifests.c.manifest_version == 1,
                ).values(manifest_id="b" * 64))
            for response in (
                client.get(versions_url + "/latest"),
                client.get(versions_url + "/1"),
                client.post(manifest_url),
            ):
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            with reopened.engine.begin() as connection:
                connection.execute(update(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                    m.application_kit_manifests.c.manifest_version == 1,
                ).values(manifest_id=first["manifest_id"]))
            assert client.get(versions_url + "/1").json() == first

            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == document_id,
                ).values(sha256={"txt": "c" * 64}))
            for response in (
                client.get(versions_url + "/latest"),
                client.get(versions_url + "/1"),
                client.post(manifest_url),
            ):
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")
            preview = client.get(manifest_url)
            assert preview.status_code == 200, preview.text
            assert preview.json()["artifacts"]["tailored_resume"]["sha256"] == {
                "txt": "c" * 64}

            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == document_id,
                ).values(sha256={"txt": original_digest}))
            assert client.get(versions_url + "/latest").json() == first

            with reopened.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == document_id,
                ).values(sha256={"txt": "not-a-digest"}))
            for response in (
                client.get(manifest_url),
                client.get(versions_url + "/latest"),
                client.post(manifest_url),
            ):
                assert response.status_code == 409, response.text
                assert response.json()["detail"]["code"] == (
                    "APPLICATION_KIT_MANIFEST_CHANGED")

        with reopened.engine.connect() as connection:
            assert connection.execute(select(
                m.application_kit_manifests.c.manifest_version,
            ).where(
                m.application_kit_manifests.c.application_id == app_id,
            )).scalars().all() == [1]
            audits = connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == app_id,
                m.audit.c.action == "APPLICATION_KIT_PREPARED",
            )).all()
            assert len(audits) == 1
            application = connection.execute(select(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.applications.c.id == app_id)).one()
            assert tuple(application) == ("PREPARED", None)
            assert connection.execute(select(m.operations.c.id)).first() is None
    finally:
        reopened.engine.dispose()
