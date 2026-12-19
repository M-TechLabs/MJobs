from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from packages.persistence.store import now
from tests.integration.test_spine import PROFILE


def test_contact_proposal_persistence_review_crm_handoff_and_no_outbound(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contact-proposals.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace",
            "operation_mode": "FIXTURE",
            "bound_at": now(),
        })
    store.save_profile(dict(PROFILE))
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert().values(
            id="company-synthetic",
            name="Synthetic Hiring Company",
            domain="careers.example.test",
        ))
        connection.execute(m.jobs.insert().values(
            id="job-synthetic",
            company_id="company-synthetic",
            requisition="REQ-SYNTHETIC",
            title="Reliability Engineer",
            description="Synthetic reliability role.",
            skills=[],
            location="Remote",
            remote_type="REMOTE",
            attributes={},
        ))
        connection.execute(m.matches.insert().values(
            id="fixture-job-match",
            profile_id="fixture",
            job_id="job-synthetic",
            profile_version="fixture-v1",
            score=90.0,
            missing=[],
            components={},
        ))
    app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                     operation_mode="FIXTURE")
    evidence = {
        "profile_id": "fixture",
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic hiring company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "source_reference": "https://careers.example.test/role",
        "observed_at": "2026-12-14T15:00:00Z",
        "attributed_name": "Riley Example",
        "role_excerpt": "Hiring manager for the reliability team.",
    }
    owner = "/profiles/fixture/contact-proposals"
    body = {
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic hiring company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "evidence": [evidence],
        "request_id": "proposal-synthetic-create",
    }
    with TestClient(app) as client:
        created = client.post(owner, json=body)
        assert created.status_code == 201, created.text
        replay = client.post(owner, json=body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["proposals"][0]["id"] == created.json()["proposals"][0]["id"]

        proposal_id = created.json()["proposals"][0]["id"]
        readback = client.get(f"{owner}/{proposal_id}")
        assert readback.status_code == 200
        assert readback.json()["source_reference"] == evidence["source_reference"]
        assert readback.json()["disposition"] == "AWAITING_USER_REVIEW"

        reviewed = client.post(f"{owner}/{proposal_id}/review", json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": "proposal-synthetic-review",
        })
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["disposition"] == "USER_REVIEWED"
        assert reviewed.json()["crm_contact_id"]
        assert reviewed.json()["outbound_action"] == "NONE"

        contacts = client.get("/profiles/fixture/professional-contacts")
        assert contacts.status_code == 200
        assert any(contact["name"] == "Riley Example"
                   for contact in contacts.json()["contacts"])
        assert all(contact["email"] == "" for contact in contacts.json()["contacts"])
    store.engine.dispose()
