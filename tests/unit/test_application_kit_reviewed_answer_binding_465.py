"""Reviewed answer revision and exact export binding for #465."""
import hashlib
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.applications.kit_manifest import prepare_application_kit_manifest_for_application
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


def _kit_fixture(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'kit.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    profile_version = store.save_profile(dict(PROFILE))
    app_id = identity("job", "fixture")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": "co", "name": "Synthetic Co", "domain": "example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": "job", "company_id": "co", "requisition": "r", "title": "Engineer",
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": "route", "job_id": "job", "company_id": "co", "provider": "mock-ats",
            "tenant": "t", "requisition": "r", "url": "http://127.0.0.1:1/jobs/r",
        })
        connection.execute(m.applications.insert().values(
            id=app_id, job_id="job", route_id="route", profile_id="fixture",
            profile_version=profile_version, state="PREPARED", target="MOCK",
            fact_ids=[], trace=[], created_at="2026-12-18T00:00:00Z",
        ))
    verify_job_company(store, {"id": "job", "company_id": "co", "company": "Synthetic Co"})
    set_application_pipeline_status(store, "fixture", app_id, "APPLIED", "kit-status")
    return store, app_id, profile_version


def test_reviewed_answers_require_matching_profile_revision_without_writes(tmp_path):
    store, app_id, version = _kit_fixture(tmp_path)
    url = f"/profiles/fixture/applications/{app_id}/application-kit-manifest"
    request = {"generate": True, "expected_profile_version": version, "answers": [
        {"question": "Preferred language?", "text": "Private fixture response", "reviewed": True},
    ]}
    with TestClient(create_app(store, "http://127.0.0.1:1", tmp_path / "artifacts",
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        changed = store.save_profile(dict(PROFILE, name="Changed fixture"), expected_version=version)
        assert changed != version
        for revision in (version, changed):
            response = client.post(url, json={**request, "expected_profile_version": revision})
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "APPLICATION_KIT_INPUTS_CHANGED"
        with store.engine.connect() as connection:
            assert connection.execute(select(m.documents)).first() is None
            assert connection.execute(select(m.application_kit_manifests)).first() is None
    store.engine.dispose()


def test_legacy_reviewed_answer_request_without_expected_version_stays_accepted(tmp_path):
    store, app_id, version = _kit_fixture(tmp_path)
    url = f"/profiles/fixture/applications/{app_id}/application-kit-manifest"
    request = {"generate": True, "answers": [
        {"question": "Preferred language?", "text": "Private fixture response", "reviewed": True},
    ]}
    with TestClient(create_app(store, "http://127.0.0.1:1", tmp_path / "artifacts",
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        response = client.post(url, json=request)
        assert response.status_code == 200, response.text
        manifest = response.json()
        assert manifest["manifest_version"] == 1
        assert manifest["profile"] == {"id": "fixture", "version": version}
        assert manifest["artifacts"]["draft_answers"]["state"] == "review_required"
    store.engine.dispose()


def test_edited_reviewed_answer_persists_new_exact_version_and_keeps_prior_kit(tmp_path):
    store, app_id, version = _kit_fixture(tmp_path)
    output = tmp_path / "artifacts"
    base = f"/profiles/fixture/applications/{app_id}"
    url = base + "/application-kit-manifest"
    question = "Preferred working language?"
    values = ("English fixture", "English and Spanish fixture")

    def request(text):
        return {"generate": True, "expected_profile_version": version, "answers": [
            {"question": question, "text": text, "reviewed": True},
        ]}

    with TestClient(create_app(store, "http://127.0.0.1:1", output,
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        first = client.post(url, json=request(values[0])).json()
        assert first["manifest_version"] == 1
        first_answers = first["artifacts"]["draft_answers"]
        first_id = first_answers["artifact_id"]
        first_bytes = (
            f"Question: {question}\nAnswer: {values[0]}\n").encode("utf-8")
        assert client.get(
            f"/profiles/fixture/documents/{first_id}/txt").content == first_bytes

        edited_response = client.post(url, json=request(values[1]))
        assert edited_response.status_code == 200, edited_response.text
        edited = edited_response.json()
        assert edited["manifest_version"] == 2
        assert edited["manifest_id"] != first["manifest_id"]
        assert edited["profile"] == first["profile"]
        assert edited["job"] == first["job"]
        edited_answers = edited["artifacts"]["draft_answers"]
        assert edited_answers["version"] == 2
        assert edited_answers["artifact_id"] != first_id
        assert edited_answers["profile_version"] == version
        assert edited_answers["job_fingerprint"] == edited["job"]["fingerprint"]
        edited_bytes = (
            f"Question: {question}\nAnswer: {values[1]}\n").encode("utf-8")
        assert edited_answers["sha256"]["txt"] == hashlib.sha256(edited_bytes).hexdigest()
        assert edited_answers["sha256"]["txt"] != first_answers["sha256"]["txt"]

        assert client.get(base + "/application-kit-manifests/1").json() == first
        assert client.get(base + "/application-kit-manifests/2").json() == edited
        assert client.get(base + "/application-kit-manifests/latest").json() == edited
        assert client.get(
            f"/profiles/fixture/documents/{first_id}/txt").content == first_bytes
        assert client.get(
            f"/profiles/fixture/documents/{edited_answers['artifact_id']}/txt"
        ).content == edited_bytes

    with store.engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(
            select(m.application_kit_manifests).where(
                m.application_kit_manifests.c.application_id == app_id,
            ).order_by(m.application_kit_manifests.c.manifest_version)
        ).mappings()]
        exports = [dict(row) for row in connection.execute(
            select(m.documents).where(
                m.documents.c.application_id == app_id,
                m.documents.c.kind == "application-answer-export",
            ).order_by(m.documents.c.version)
        ).mappings()]
        application = connection.execute(select(
            m.applications.c.state, m.applications.c.submitted_at, m.applications.c.confirmation,
        ).where(m.applications.c.id == app_id)).one()
        assert connection.execute(select(m.operations)).all() == []
        assert connection.execute(select(m.attempts)).all() == []
    assert [row["manifest_version"] for row in rows] == [1, 2]
    assert [row["version"] for row in exports] == [1, 2]
    assert exports[0]["sha256"]["txt"] == first_answers["sha256"]["txt"]
    assert exports[1]["sha256"]["txt"] == edited_answers["sha256"]["txt"]
    assert application == ("PREPARED", None, None)
    store.engine.dispose()


def test_failed_duplicate_answer_export_never_relabels_previous_txt(tmp_path):
    store, app_id, version = _kit_fixture(tmp_path)
    base = f"/profiles/fixture/applications/{app_id}"
    url = base + "/application-kit-manifest"
    answer = {"question": "Preferred language?", "text": "First fixture", "reviewed": True}
    request = {"generate": True, "expected_profile_version": version, "answers": [answer]}
    with TestClient(create_app(store, "http://127.0.0.1:1", tmp_path / "artifacts",
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        first_response = client.post(url, json=request)
        assert first_response.status_code == 200, first_response.text
        first = first_response.json()
        previous = first["artifacts"]["draft_answers"]
        changed = dict(answer, text="Second fixture")
        duplicate = dict(request, answers=[answer, changed])
        duplicate_response = client.post(url, json=duplicate)
        assert duplicate_response.status_code == 200, duplicate_response.text
        failed = duplicate_response.json()
        assert failed["artifacts"]["draft_answers"] == {
            "artifact_type": "draft_answers", "state": "missing", "review_required": True,
            "states": ["generation_failed"], "generation_error": "ANSWER_EXPORT_FAILED",
        }
        assert client.post(url, json=duplicate).json() == failed
        assert client.get(base + "/application-kit-manifests/latest").json() == failed
        assert client.get(base + "/application-kit-manifests/1").json() == first
        history = client.get(f"/profiles/fixture/documents/{previous['artifact_id']}/txt")
        assert history.status_code == 200
        assert hashlib.sha256(history.content).hexdigest() == previous["sha256"]["txt"]
        retry_response = client.post(url, json=dict(request, answers=[changed]))
        assert retry_response.status_code == 200, retry_response.text
        current = retry_response.json()["artifacts"]["draft_answers"]
        assert current["version"] == previous["version"] + 1
        assert current["sha256"]["txt"] != previous["sha256"]["txt"]
        assert "generation_failed" not in current["states"]
    store.engine.dispose()


def test_competing_export_between_generation_and_manifest_cannot_replace_reviewed_txt(tmp_path):
    store, app_id, version = _kit_fixture(tmp_path)
    url = f"/profiles/fixture/applications/{app_id}/application-kit-manifest"
    request = {"generate": True, "expected_profile_version": version, "answers": [
        {"question": "Preferred language?", "text": "Original fixture", "reviewed": True},
    ]}

    with TestClient(create_app(store, "http://127.0.0.1:1", tmp_path / "artifacts",
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        def interleaved_export(*args, **kwargs):
            competing = dict(request["answers"][0], text="Competing fixture")
            result = client.post(f"/profiles/fixture/applications/{app_id}/answers/export", json={
                "profile_id": "fixture", "items": [competing], "citations": [],
            })
            assert result.status_code == 201 and result.json()["version"] == 2, result.text
            return prepare_application_kit_manifest_for_application(*args, **kwargs)

        with patch("services.applications.kit_manifest.prepare_application_kit_manifest_for_application",
                   new=interleaved_export):
            response = client.post(url, json=request)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "APPLICATION_KIT_INPUTS_CHANGED"
        with store.engine.connect() as connection:
            assert connection.execute(select(m.application_kit_manifests)).first() is None
        retry_response = client.post(url, json=request)
        assert retry_response.status_code == 200, retry_response.text
        retry = retry_response.json()
        assert retry["manifest_version"] == 1
        artifact = retry["artifacts"]["draft_answers"]
        assert artifact["version"] == 3
        download = client.get(f"/profiles/fixture/documents/{artifact['artifact_id']}/txt")
        assert b"Original fixture" in download.content and b"Competing fixture" not in download.content
    store.engine.dispose()
