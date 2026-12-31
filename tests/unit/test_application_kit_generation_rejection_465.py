"""Rejected Application Kit generation requests through the mounted API.

Uses only synthetic records and a temporary SQLite database. Invalid
generation inputs are rejected with 422 without writing manifests, documents or
audits. A later valid request through the same normal caller creates the
review-only versioned kit.
"""
import json

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


def _count(store, table):
    with store.engine.connect() as connection:
        return connection.execute(
            select(func.count()).select_from(table)).scalar_one()


def test_invalid_generation_requests_are_rejected_without_writes_then_retry_creates(
        tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'kit-rejection.db').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    version = store.save_profile(PROFILE)
    app_id = identity("kit-rejection-job", "fixture")
    with store.engine.begin() as connection:
        upsert(connection, m.companies, {
            "id": "kit-rejection-co",
            "name": "Synthetic Rejection Co",
            "domain": "example.invalid",
        })
        upsert(connection, m.jobs, {
            "id": "kit-rejection-job",
            "company_id": "kit-rejection-co",
            "requisition": "kit-rejection",
            "title": "Synthetic Kit Rejection Engineer",
            "description": "Responsibilities: Build and maintain Python services.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
        })
        upsert(connection, m.routes, {
            "id": "kit-rejection-route",
            "job_id": "kit-rejection-job",
            "company_id": "kit-rejection-co",
            "provider": "mock-ats",
            "tenant": "kit-rejection",
            "requisition": "kit-rejection",
            "url": "http://127.0.0.1:1/jobs/kit-rejection",
        })
        connection.execute(m.applications.insert().values(
            id=app_id,
            job_id="kit-rejection-job",
            route_id="kit-rejection-route",
            profile_id="fixture",
            profile_version=version,
            state="PREPARED",
            target="MOCK",
            fact_ids=[],
            trace=[],
            created_at="2026-12-27T00:00:00Z",
        ))
    verify_job_company(store, {
        "id": "kit-rejection-job",
        "company_id": "kit-rejection-co",
        "company": "Synthetic Rejection Co",
    })
    set_application_pipeline_status(
        store, "fixture", app_id, "APPLIED", "kit-rejection-status")

    output = tmp_path / "artifacts"
    base = f"/profiles/fixture/applications/{app_id}"
    manifest_url = base + "/application-kit-manifest"
    answer_text = "PRIVATE_SYNTHETIC_REJECTED_ANSWER"
    invalid_payloads = [
        ("unreviewed answer", {
            "generate": True,
            "answers": [{
                "question": "Do you have a disability?",
                "text": answer_text,
                "reviewed": False,
            }],
        }),
        ("blank question", {
            "generate": True,
            "answers": [{
                "question": "   ",
                "text": answer_text,
                "reviewed": True,
            }],
        }),
        ("blank answer", {
            "generate": True,
            "answers": [{
                "question": "Do you have a disability?",
                "text": "   ",
                "reviewed": True,
            }],
        }),
        ("unknown field", {
            "generate": True,
            "answers": [],
            "unexpected": True,
        }),
        ("generate false", {"generate": False, "answers": []}),
        ("generate omitted", {"answers": []}),
        ("empty answer id", {
            "generate": True,
            "answers": [{
                "question": "Do you have a disability?",
                "text": answer_text,
                "answer_id": "",
                "reviewed": True,
            }],
        }),
    ]
    valid_request = {
        "generate": True,
        "answers": [{
            "question": "Do you have a disability?",
            "text": "Synthetic private fixture response",
            "reviewed": True,
        }],
    }

    with TestClient(create_app(
        store, "http://127.0.0.1:1", output,
        "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
    )) as client:
        baseline_counts = (
            _count(store, m.application_kit_manifests),
            _count(store, m.documents),
            _count(store, m.audit),
        )
        for label, payload in invalid_payloads:
            response = client.post(manifest_url, json=payload)
            assert response.status_code == 422, (label, response.text)
            assert _count(store, m.application_kit_manifests) == 0, label
            assert _count(store, m.documents) == 0, label
            assert (
                _count(store, m.application_kit_manifests),
                _count(store, m.documents),
                _count(store, m.audit),
            ) == baseline_counts, label
            with store.engine.connect() as connection:
                kit_audits = connection.execute(select(m.audit).where(
                    m.audit.c.action == "APPLICATION_KIT_PREPARED")).all()
                assert kit_audits == [], label
        assert client.get(base + "/application-kit-manifests/latest").status_code == 404

        response = client.post(manifest_url, json=valid_request)
        assert response.status_code == 200, response.text
        created = response.json()
        assert created["manifest_version"] == 1
        assert created["application_id"] == app_id
        assert created["mode"] == "PREPARATION_ONLY"
        assert created["submission_authorized"] is False
        assert created["send_authorized"] is False
        assert created["review_required"] is True
        for name in ("tailored_resume", "cover_letter", "draft_answers",
                     "follow_up"):
            artifact = created["artifacts"][name]
            assert artifact["artifact_type"] == name
        assert created["artifacts"]["tailored_resume"]["state"] == "ready"
        assert created["artifacts"]["cover_letter"]["state"] == "ready"
        assert "sensitive_review" in created["artifacts"]["draft_answers"]["states"]
        assert "pending_fact" in created["artifacts"]["follow_up"]["states"]
        assert "Synthetic private fixture response" not in response.text
        assert "Do you have a disability" not in response.text
        assert _count(store, m.application_kit_manifests) == 1
        assert _count(store, m.documents) == 3
        latest = client.get(base + "/application-kit-manifests/latest")
        assert latest.status_code == 200
        assert latest.json() == created

        rejected = client.post(manifest_url, json=invalid_payloads[0][1])
        assert rejected.status_code == 422
        assert _count(store, m.application_kit_manifests) == 1
        assert client.get(base + "/application-kit-manifests/latest").json() == created
        stored = client.get(base + "/application-kit-manifests/1").json()
        assert stored == created
        assert json.dumps(stored) == json.dumps(created)

    with store.engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == app_id)).mappings().one()
        assert application["state"] == "PREPARED"
        assert application["submitted_at"] is None
        audits = connection.execute(select(m.audit).where(
            m.audit.c.entity_id == app_id,
            m.audit.c.action == "APPLICATION_KIT_PREPARED",
        )).mappings().all()
        assert len(audits) == 1
        assert audits[0]["payload"]["manifest_version"] == 1
        assert connection.execute(select(m.operations)).all() == []
    store.engine.dispose()
