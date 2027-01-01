"""Explicit reviewed answer body lineage persisted in a versioned Application Kit."""
import hashlib
import json

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


QUESTION = "What do you enjoy most about collaborative engineering?"
ANSWER_TEXT = "Synthetic reviewed answer: pairing on small, well-tested services."


def test_explicit_reviewed_answer_body_persists_document_lineage_without_submission(tmp_path):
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
    output = tmp_path / "artifacts"
    base = f"/profiles/fixture/applications/{app_id}"
    url = base + "/application-kit-manifest"
    request = {"generate": True, "expected_profile_version": profile_version, "answers": [
        {"question": QUESTION, "text": ANSWER_TEXT, "reviewed": True},
    ]}

    try:
        with TestClient(create_app(store, "http://127.0.0.1:1", output,
                                   "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
            response = client.post(url, json=request)
            assert response.status_code == 200, response.text
            manifest = response.json()
            assert manifest["manifest_version"] == 1
            assert manifest["mode"] == "PREPARATION_ONLY"
            assert manifest["submission_authorized"] is False
            assert manifest["send_authorized"] is False
            assert manifest["profile"] == {"id": "fixture", "version": profile_version}
            assert manifest["job"]["id"] == "job"

            version_readback = client.get(base + "/application-kit-manifests/1")
            assert version_readback.status_code == 200, version_readback.text
            assert version_readback.json() == manifest
            latest_readback = client.get(base + "/application-kit-manifests/latest")
            assert latest_readback.status_code == 200, latest_readback.text
            assert latest_readback.json() == manifest

            with store.engine.connect() as connection:
                kit_rows = connection.execute(select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                )).mappings().all()
                exported_documents = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                )).mappings().all()
            assert len(kit_rows) == 1
            kit_row = kit_rows[0]
            assert kit_row["manifest_version"] == 1
            assert kit_row["manifest_id"] == manifest["manifest_id"]
            assert kit_row["manifest"] == {
                key: value for key, value in manifest.items()
                if key not in {"application_id", "manifest_version", "created_at"}
            }
            assert kit_row["profile_version"] == profile_version
            assert kit_row["job_id"] == "job"
            assert kit_row["job_fingerprint"] == manifest["job"]["fingerprint"]
            identity_fields = ("schema", "profile", "job", "artifacts",
                               "context_states", "mode")
            canonical = json.dumps(
                {key: manifest[key] for key in identity_fields},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode()
            manifest_digest = hashlib.sha256(canonical).hexdigest()
            assert manifest_digest == manifest["manifest_id"] == manifest["identity_sha256"]
            assert kit_row["manifest_id"] == manifest_digest

            assert len(exported_documents) == 1
            document = dict(exported_documents[0])
            document_id = identity(app_id, "application-answer-export", 1)
            assert document["id"] == document_id
            assert document["version"] == 1
            assert document["profile_version"] == profile_version
            assert document["template"] == "reviewed-application-answers-v1"

            draft = manifest["artifacts"]["draft_answers"]
            assert draft["artifact_type"] == "draft_answers"
            assert draft["artifact_id"] == document["id"]
            assert draft["version"] == document["version"]
            assert draft["profile_id"] == "fixture"
            assert draft["profile_version"] == profile_version
            assert draft["job_id"] == "job"
            assert draft["job_fingerprint"] == manifest["job"]["fingerprint"]
            assert draft["sha256"] == document["sha256"]
            assert draft["source_facts"] == []
            assert draft["state"] == "review_required"
            assert draft["states"] == ["unsupported"]
            assert draft["answers"] == [{
                "answer_id": f"{document_id}#1",
                "version": 1,
                "review_required": False,
            }]
            assert "sensitive_value" not in draft
            assert ANSWER_TEXT not in repr(manifest)
            assert QUESTION not in repr(manifest)

            download = client.get(f"/profiles/fixture/documents/{document_id}/txt")
            assert download.status_code == 200, download.text
            expected_answer_bytes = (
                f"Question: {QUESTION}\nAnswer: {ANSWER_TEXT}\n"
            ).encode("utf-8")
            assert download.content == expected_answer_bytes
            assert hashlib.sha256(expected_answer_bytes).hexdigest() == document["sha256"]["txt"]
            assert hashlib.sha256(expected_answer_bytes).hexdigest() == draft["sha256"]["txt"]

            context = document["generation_context"]
            assert context["mode"] == "REVIEWED_APPLICATION_ANSWERS"
            assert context["application_id"] == app_id
            assert context["profile_id"] == "fixture"
            assert context["profile_version"] == profile_version
            assert context["job_fingerprint"] == manifest["job"]["fingerprint"]
            assert len(context["items"]) == 1
            item = context["items"][0]
            assert item["question"] == QUESTION
            assert item["answer_id"] is None
            assert item["source"] == "Entered and reviewed for this application"
            assert item["confidence"] is None
            assert item["answer_mode"] == "USER_ENTERED"
            assert item["saved_question"] is None
            assert item["match_method"] is None
            assert item["match_score"] is None
            assert "minimum_saved_answer_confidence" in item
            assert "minimum_question_match_confidence" in item
            provenance = context["prompt_provenance"]
            assert provenance["schema_version"] == 1
            assert provenance["kind"] == "IMPLEMENTATION_MANIFEST"
            assert provenance["ai_executed"] is False
            definition = provenance["definition"]
            assert definition["target"] == "screening_answers"
            template = json.loads(definition["template"])
            assert template["template_id"] == "reviewed-application-answers-v1"
            assert template["model_id"] == "manual-reviewed-answers-v1"
            assert template["execution_kind"] == "MANUAL_REVIEWED_EXPORT"

            replay = client.post(url, json=request)
            assert replay.status_code == 200, replay.text
            assert replay.json() == manifest

            with store.engine.connect() as connection:
                assert len(connection.execute(select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == app_id,
                )).all()) == 1
                assert len(connection.execute(select(m.documents).where(
                    m.documents.c.application_id == app_id,
                    m.documents.c.kind == "application-answer-export",
                )).all()) == 1
                application = connection.execute(select(
                    m.applications.c.state, m.applications.c.submitted_at,
                    m.applications.c.confirmation,
                ).where(m.applications.c.id == app_id)).one()
                assert application == ("PREPARED", None, None)
                assert connection.execute(select(m.operations)).all() == []
    finally:
        store.engine.dispose()
