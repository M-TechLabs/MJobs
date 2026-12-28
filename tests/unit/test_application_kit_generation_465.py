"""Application Kit generation through the mounted API, using only synthetic inputs."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


def test_kit_generates_four_artifacts_and_retries_only_failed_answer_export(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'kit.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    version = store.save_profile(PROFILE)
    app_id = identity("job", "fixture")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {"id": "co", "name": "Synthetic Co", "domain": "example.invalid"})
        upsert(connection, m.jobs, {
            "id": "job", "company_id": "co", "requisition": "r", "title": "Engineer",
            "description": "Responsibilities: Build and maintain Python services.", "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": "route", "job_id": "job", "company_id": "co", "provider": "mock-ats",
            "tenant": "t", "requisition": "r", "url": "http://127.0.0.1:1/jobs/r",
        })
        connection.execute(m.applications.insert().values(
            id=app_id, job_id="job", route_id="route", profile_id="fixture",
            profile_version=version, state="PREPARED", target="MOCK",
            fact_ids=[], trace=[], created_at="2026-12-18T00:00:00Z",
        ))
    verify_job_company(store, {"id": "job", "company_id": "co", "company": "Synthetic Co"})
    set_application_pipeline_status(store, "fixture", app_id, "APPLIED", "kit-status")
    output = tmp_path / "artifacts"
    request = {"generate": True, "answers": [
        {"question": "Do you have a disability?", "text": "Private fixture response", "reviewed": True},
    ]}
    base = f"/profiles/fixture/applications/{app_id}"
    url = base + "/application-kit-manifest"

    with TestClient(create_app(store, "http://127.0.0.1:1", output,
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        assert client.post(url.replace("/fixture/", "/other/"), json=request).status_code == 404
        assert client.get(url).json()["artifacts"]["tailored_resume"]["state"] == "missing"
        with patch("services.documents.answers.export_answers",
                   side_effect=OSError("private local path")):
            response = client.post(url, json=request)
        assert response.status_code == 200, response.text
        partial = response.json()
        assert partial["manifest_version"] == 1
        assert partial["artifacts"]["draft_answers"]["state"] == "missing"
        assert partial["artifacts"]["draft_answers"]["states"] == ["generation_failed"]
        assert partial["artifacts"]["draft_answers"]["generation_error"] == "ANSWER_EXPORT_FAILED"
        assert "private local path" not in response.text
        for name in ("tailored_resume", "cover_letter", "follow_up"):
            assert partial["artifacts"][name].get("sha256", {}).get("txt"), partial["artifacts"][name].get("generation_error")

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(lambda _: client.post(url, json=request), range(2)))
        response, concurrent = responses
        assert response.status_code == 200, response.text
        complete = response.json()
        assert concurrent.status_code == 200, concurrent.text
        assert concurrent.json() == complete
        assert complete["manifest_version"] == 2
        assert complete["manifest_id"] != partial["manifest_id"]
        assert complete["submission_authorized"] is complete["send_authorized"] is False
        assert complete["review_required"] is True
        for name in ("tailored_resume", "cover_letter", "follow_up"):
            assert complete["artifacts"][name] == partial["artifacts"][name]
        assert complete["artifacts"]["tailored_resume"]["state"] == "ready"
        assert complete["artifacts"]["cover_letter"]["state"] == "ready"
        assert "pending_fact" in complete["artifacts"]["follow_up"]["states"]
        answers = complete["artifacts"]["draft_answers"]
        assert "sensitive_review" in answers["states"]
        assert "generation_failed" not in answers["states"]
        assert answers["sensitive_value"] == "[REDACTED]"
        assert "Private fixture response" not in response.text
        assert "Do you have a disability" not in response.text

        for name in ("tailored_resume", "cover_letter", "draft_answers"):
            artifact = complete["artifacts"][name]
            for fmt, digest in artifact["sha256"].items():
                download = client.get(f"/profiles/fixture/documents/{artifact['artifact_id']}/{fmt}")
                assert download.status_code == 200, download.text
                assert hashlib.sha256(download.content).hexdigest() == digest
        follow_up = client.get(base + "/application-kit-manifests/2/follow-up")
        assert follow_up.status_code == 200, follow_up.text
        assert hashlib.sha256(follow_up.content).hexdigest() == complete["artifacts"]["follow_up"]["sha256"]["txt"]
        assert b"I applied for the Engineer position" in follow_up.content

        identity_fields = ("schema", "profile", "job", "artifacts", "context_states", "mode")
        canonical = json.dumps({key: complete[key] for key in identity_fields},
                               ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(canonical).hexdigest() == complete["manifest_id"] == complete["identity_sha256"]
        assert client.post(url, json=request).json() == complete
        assert client.get(base + "/application-kit-manifests/1").json() == partial
        assert client.get((base + "/application-kit-manifests/2/follow-up").replace(
            "/fixture/", "/other/")).status_code == 404
        with store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == "job").values(title="Lead Engineer"))
        assert client.get(base + "/application-kit-manifests/2/follow-up").status_code == 409
        assert client.get(base + "/application-kit-manifests/2").json() == complete
        preview = client.get(url).json()
        for name in ("tailored_resume", "cover_letter", "draft_answers"):
            assert "stale" in preview["artifacts"][name]["states"]

    with store.engine.connect() as connection:
        assert len(connection.execute(select(m.documents)).all()) == 3
        assert connection.execute(select(m.applications.c.state)).scalar_one() == "PREPARED"
    store.engine.dispose()
    reopened = Store(f"sqlite:///{(tmp_path / 'kit.db').as_posix()}")
    try:
        with TestClient(create_app(reopened, "http://127.0.0.1:1", output,
                                   "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
            assert client.get(base + "/application-kit-manifests/1").json() == partial
            assert client.get(base + "/application-kit-manifests/2").json() == complete
            for name in ("tailored_resume", "cover_letter", "draft_answers"):
                artifact = complete["artifacts"][name]
                for fmt, digest in artifact["sha256"].items():
                    downloaded = client.get(f"/profiles/fixture/documents/{artifact['artifact_id']}/{fmt}")
                    assert downloaded.status_code == 200
                    assert hashlib.sha256(downloaded.content).hexdigest() == digest
            # A changed job blocks regenerated follow-up bytes for the old kit.
            assert client.get(base + "/application-kit-manifests/2/follow-up").status_code == 409
    finally:
        reopened.engine.dispose()


def test_failed_edited_answer_export_never_binds_prior_export_to_new_kit(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'kit.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    profile_version = store.save_profile(dict(PROFILE))
    app_id = identity("job", "fixture")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {"id": "co", "name": "Synthetic Co", "domain": "example.invalid"})
        upsert(connection, m.jobs, {
            "id": "job", "company_id": "co", "requisition": "r", "title": "Engineer",
            "description": "Responsibilities: Build and maintain Python services.", "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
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
    output = tmp_path / "artifacts"
    base = f"/profiles/fixture/applications/{app_id}"
    url = base + "/application-kit-manifest"
    question = "Preferred working language?"
    first_answer = "English fixture"
    edited_answer = "English and Spanish fixture"
    first_bytes = f"Question: {question}\nAnswer: {first_answer}\n".encode("utf-8")

    def request(text):
        return {"generate": True, "answers": [
            {"question": question, "text": text, "reviewed": True},
        ]}

    with TestClient(create_app(store, "http://127.0.0.1:1", output,
                              "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
        first_response = client.post(url, json=request(first_answer))
        assert first_response.status_code == 200, first_response.text
        first = first_response.json()
        assert first["manifest_version"] == 1
        first_draft = first["artifacts"]["draft_answers"]
        first_document_id = first_draft["artifact_id"]
        assert first_draft["sha256"]["txt"] == hashlib.sha256(first_bytes).hexdigest()
        assert client.get(
            f"/profiles/fixture/documents/{first_document_id}/txt"
        ).content == first_bytes

        with patch("services.documents.answers.export_answers",
                   side_effect=OSError("private failure")):
            failed_response = client.post(url, json=request(edited_answer))
        assert failed_response.status_code == 200, failed_response.text
        second = failed_response.json()
        assert second["manifest_version"] == 2
        assert second["manifest_id"] != first["manifest_id"]
        assert second["mode"] == "PREPARATION_ONLY"
        assert second["submission_authorized"] is second["send_authorized"] is False
        assert second["review_required"] is True
        assert "private failure" not in failed_response.text
        for name in ("tailored_resume", "cover_letter", "follow_up"):
            assert second["artifacts"][name] == first["artifacts"][name]
        failed_draft = second["artifacts"]["draft_answers"]
        assert failed_draft["state"] == "missing"
        assert failed_draft["states"] == ["generation_failed"]
        assert failed_draft["review_required"] is True
        assert failed_draft["generation_error"] == "ANSWER_EXPORT_FAILED"
        for field in ("artifact_id", "version", "sha256"):
            assert field not in failed_draft

        assert client.get(base + "/application-kit-manifests/1").json() == first
        assert client.get(base + "/application-kit-manifests/latest").json() == second
        prior = client.get(f"/profiles/fixture/documents/{first_document_id}/txt")
        assert prior.status_code == 200
        assert prior.content == first_bytes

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
    assert rows[0]["manifest"] == {
        key: value for key, value in first.items()
        if key not in {"application_id", "manifest_version", "created_at"}
    }
    assert rows[1]["manifest"] == {
        key: value for key, value in second.items()
        if key not in {"application_id", "manifest_version", "created_at"}
    }
    assert [row["id"] for row in exports] == [first_document_id]
    assert [row["version"] for row in exports] == [1]
    assert exports[0]["sha256"]["txt"] == first_draft["sha256"]["txt"]
    assert application == ("PREPARED", None, None)
    store.engine.dispose()
