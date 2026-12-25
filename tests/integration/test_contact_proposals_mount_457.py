import json
from pathlib import Path

from fastapi.testclient import TestClient

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from packages.persistence.store import now
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "20261216fs01"
CONTACT_PROPOSALS = "20261218cp01"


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
    store.save_profile({**PROFILE, "id": "fixture-other"})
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
        conflict_body = json.loads(json.dumps(body))
        conflict_body["evidence"][0]["attributed_name"] = "Different Synthetic Name"
        assert client.post(owner, json=conflict_body).status_code == 409
        assert client.get("/profiles/fixture-other/contact-proposals").json()["proposals"] == []
        assert client.get(f"/profiles/fixture-other/contact-proposals/{proposal_id}").status_code == 404
        assert client.post(
            f"/profiles/fixture-other/contact-proposals/{proposal_id}/review",
            json={"user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
                  "request_id": "foreign-review"}).status_code == 404

        readback = client.get(f"{owner}/{proposal_id}")
        assert readback.status_code == 200
        assert readback.json()["source_reference"] == evidence["source_reference"]
        assert readback.json()["disposition"] == "AWAITING_USER_REVIEW"

        review_path = f"{owner}/{proposal_id}/review"
        assert client.post(review_path, json={
            "user_reviewed": False,
            "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": "invalid-review",
        }).status_code == 422
        assert client.post(review_path, json={
            "user_reviewed": True,
            "reviewed_at": "not-a-time",
            "request_id": "invalid-time",
        }).status_code == 422
        assert client.post(review_path, json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": "prohibited-action",
            "send_outreach": True,
        }).status_code == 422

        reviewed = client.post(f"{owner}/{proposal_id}/review", json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": "proposal-synthetic-review",
        })
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["disposition"] == "USER_REVIEWED"
        assert reviewed.json()["crm_contact_id"]
        assert reviewed.json()["outbound_action"] == "NONE"
        proposal_state = client.get(f"{owner}/{proposal_id}").json()["crm_handoff"]["candidate"]
        assert proposal_state["user_reviewed"] is True
        assert proposal_state["reviewed_at"] == "2026-12-14T15:05:00+00:00"
        assert client.get(f"{owner}/{proposal_id}").json()["crm_handoff"]["status"] == "USER_REVIEWED_CANDIDATE"

        assert client.post(review_path, json={
            "user_reviewed": False,
            "reviewed_at": "2026-12-14T15:06:00Z",
            "request_id": "invalid-replay",
        }).status_code == 422
        assert client.post(review_path, json={
            "user_reviewed": True,
            "reviewed_at": "not-a-time",
            "request_id": "invalid-replay-time",
        }).status_code == 422

        contacts_before_failure = client.get(
            "/profiles/fixture/professional-contacts").json()["contacts"]
        missing_company_body = json.loads(json.dumps(body))
        missing_company_body["request_id"] = "missing-company-proposal"
        missing_company_body["company_id"] = "unlinked-company"
        missing_company_body["evidence"][0]["company_id"] = "unlinked-company"
        missing_company = client.post(owner, json=missing_company_body)
        assert missing_company.status_code == 201
        missing_company_id = missing_company.json()["proposals"][0]["id"]
        failed_review = client.post(f"{owner}/{missing_company_id}/review", json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:07:00Z",
            "request_id": "missing-company-review",
        })
        assert failed_review.status_code == 404
        assert client.get(f"{owner}/{missing_company_id}").json()["disposition"] == "AWAITING_USER_REVIEW"
        assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == contacts_before_failure

        legacy_long_label_body = json.loads(json.dumps(body))
        legacy_long_label_body["request_id"] = "legacy-long-label-proposal"
        legacy_proposal = client.post(owner, json=legacy_long_label_body)
        assert legacy_proposal.status_code == 201
        legacy_id = legacy_proposal.json()["proposals"][0]["id"]
        legacy = client.get(f"{owner}/{legacy_id}").json()
        legacy["scope"]["company_purpose"] = "x" * 201
        with store.engine.begin() as connection:
            connection.execute(m.contact_proposals.update().where(
                m.contact_proposals.c.id == legacy_id).values(
                    company_purpose="x" * 201,
                    proposal_json=json.dumps({
                        key: value for key, value in legacy.items()
                        if key not in {"id", "profile_id", "request_id", "expires_at",
                                       "reviewed_at", "crm_contact_id"}
                    }, sort_keys=True, ensure_ascii=False, separators=(",", ":")),
                ))
        failed_review = client.post(f"{owner}/{legacy_id}/review", json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:08:00Z",
            "request_id": "legacy-long-label-review",
        })
        assert failed_review.status_code == 422
        assert client.get(f"{owner}/{legacy_id}").json()["disposition"] == "AWAITING_USER_REVIEW"
        assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == contacts_before_failure

        contacts = client.get("/profiles/fixture/professional-contacts")
        assert contacts.status_code == 200
        assert any(contact["name"] == "Riley Example"
                   for contact in contacts.json()["contacts"])
        assert all(contact["email"] == "" for contact in contacts.json()["contacts"])
    store.engine.dispose()


def test_contact_proposal_expiry_and_input_label_bounds(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contact-proposal-expiry.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now(),
        })
    store.save_profile(dict(PROFILE))
    app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                     operation_mode="FIXTURE")
    owner = "/profiles/fixture/contact-proposals"
    body = {
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "evidence": [{
            "profile_id": "fixture",
            "company_id": "company-synthetic",
            "company_purpose": "Synthetic company",
            "job_id": "job-synthetic",
            "job_role": "Reliability Engineer",
            "source_reference": "https://careers.example.test/role",
            "observed_at": "2026-12-14T15:00:00Z",
            "attributed_name": "Riley Example",
            "role_excerpt": "Hiring manager for reliability.",
        }],
        "request_id": "over-length-label",
    }
    with TestClient(app) as client:
        over_length = json.loads(json.dumps(body))
        over_length["company_purpose"] = "x" * 201
        assert client.post(owner, json=over_length).status_code == 422
        created = client.post(owner, json=body)
        assert created.status_code == 201
        proposal_id = created.json()["proposals"][0]["id"]
        with store.engine.begin() as connection:
            connection.execute(m.contact_proposals.update().where(
                m.contact_proposals.c.id == proposal_id).values(
                    expires_at="2000-01-01T00:00:00+00:00"))
        expired = client.post(f"{owner}/{proposal_id}/review", json={
            "user_reviewed": True,
            "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": "expired-review",
        })
        assert expired.status_code == 422
        assert client.get(f"{owner}/{proposal_id}").json()["disposition"] == "AWAITING_USER_REVIEW"
    store.engine.dispose()


def test_contact_proposal_rejects_credential_url_when_observed_at_is_omitted(
        tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contact-proposal-credential-url.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now(),
        })
    store.save_profile(dict(PROFILE))
    app = create_app(store, "http://127.0.0.1:1", tmp_path, "redis://127.0.0.1:1/0",
                     operation_mode="FIXTURE")
    owner = "/profiles/fixture/contact-proposals"
    body = {
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
        "evidence": [{
            "profile_id": "fixture",
            "company_id": "company-synthetic",
            "company_purpose": "Synthetic company",
            "job_id": "job-synthetic",
            "job_role": "Reliability Engineer",
            "source_reference": "https://synthetic-user:synthetic-password@careers.example.test/role",
            "attributed_name": "Riley Example",
            "role_excerpt": "Hiring manager for reliability.",
        }],
        "request_id": "credential-url-without-observation-time",
    }
    with TestClient(app) as client:
        response = client.post(owner, json=body)
        assert response.status_code == 422
        assert "synthetic-user" not in response.text
        assert "synthetic-password" not in response.text
    with store.engine.connect() as connection:
        rows = list(connection.execute(m.contact_proposals.select()).mappings())
    assert rows == []
    store.engine.dispose()


def test_contact_proposal_migration_downgrade_refuses_evidence_loss(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contact-proposal-migration.db').as_posix()}"
    monkeypatch.setenv("MJOBS_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, PREVIOUS)
    store = Store(url)
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now(),
        })
    store.save_profile(dict(PROFILE))
    command.upgrade(config, CONTACT_PROPOSALS)
    assert "contact_proposals" in inspect(store.engine).get_table_names()
    with store.engine.begin() as connection:
        connection.execute(m.contact_proposals.insert().values(
            id="migration-proposal",
            profile_id="fixture",
            company_id="company-synthetic",
            company_purpose="Synthetic company",
            job_id="job-synthetic",
            job_role="Synthetic role",
            request_id="migration-request",
            evidence_json="[]",
            proposal_json="{}",
            disposition="REVIEW_REQUIRED",
            expires_at="2026-12-31T00:00:00+00:00",
            created_at=now(),
            updated_at=now(),
        ))
    import pytest
    with pytest.raises(RuntimeError, match="Refusing to discard contact proposal evidence"):
        command.downgrade(config, PREVIOUS)
    assert "contact_proposals" in inspect(store.engine).get_table_names()
    with store.engine.begin() as connection:
        connection.execute(m.contact_proposals.delete().where(
            m.contact_proposals.c.id == "migration-proposal"))
    command.downgrade(config, PREVIOUS)
    assert "contact_proposals" not in inspect(store.engine).get_table_names()
    store.engine.dispose()
