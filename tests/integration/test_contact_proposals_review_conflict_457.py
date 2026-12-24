"""Review-time cross-request conflict regressions for MJ-REF-046 (SQLite only)."""
from sqlalchemy import select

import pytest

from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.company_discovery import contact_proposals as cp
from tests.integration.test_spine import PROFILE


SCOPE = {
    "company_id": "company-synthetic",
    "company_purpose": "Synthetic hiring company",
    "job_id": "job-synthetic",
    "job_role": "Reliability Engineer",
}


def _store(tmp_path):
    url = f"sqlite:///{(tmp_path / 'contact-review-conflict.db').as_posix()}"
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now()})
    store.save_profile(dict(PROFILE))
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert().values(
            id="company-synthetic", name="Synthetic Hiring Company",
            domain="careers.example.test"))
        connection.execute(m.jobs.insert().values(
            id="job-synthetic", company_id="company-synthetic", requisition="REQ-SYNTHETIC",
            title="Reliability Engineer", description="Synthetic reliability role.",
            skills=[], location="Remote", remote_type="REMOTE", attributes={}))
        connection.execute(m.matches.insert().values(
            id="fixture-job-match", profile_id="fixture", job_id="job-synthetic",
            profile_version="fixture-v1", score=90.0, missing=[], components={}))
    return store


def _body(name, request_id):
    return {**SCOPE, "evidence": [{
        **SCOPE, "profile_id": "fixture",
        "source_reference": "https://careers.example.test/role",
        "observed_at": "2026-12-14T15:00:00Z",
        "attributed_name": name,
        "role_excerpt": f"{name} for the reliability team.",
    }], "request_id": request_id}


def _create(store, name, request_id):
    result = cp.create_contact_proposals(store, "fixture", _body(name, request_id))
    return result["proposals"][0]["id"]


def _review(store, proposal_id, request_id):
    return cp.review_contact_proposal(
        store, "fixture", proposal_id, user_reviewed=True,
        reviewed_at="2026-12-14T15:05:00Z", request_id=request_id)


def _contacts(store):
    with store.engine.connect() as connection:
        return [row["name"] for row in connection.execute(select(
            m.professional_contacts).where(m.professional_contacts.c.profile_id == "fixture"))
            .mappings()]


def _disposition(store, proposal_id):
    return cp.read_contact_proposal(store, "fixture", proposal_id)["disposition"]


def test_legacy_pair_second_review_is_refused_after_first_user_review(tmp_path, monkeypatch):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "legacy-riley")
    assert _review(store, riley, "legacy-riley-review")["disposition"] == "USER_REVIEWED"

    # Simulate a pair committed before the create-time cross-check existed.
    monkeypatch.setattr(cp, "_other_request_rows", lambda *args, **kwargs: [])
    casey = _create(store, "Casey Example", "legacy-casey")
    monkeypatch.undo()
    assert _disposition(store, casey) == "AWAITING_USER_REVIEW"

    with pytest.raises(ValueError, match="CONTACT_PROPOSAL_CONFLICTING_IDENTITIES"):
        _review(store, casey, "legacy-casey-review")
    assert _disposition(store, casey) == "AWAITING_USER_REVIEW"
    assert _contacts(store) == ["Riley Example"]

    # The reviewed record remains an idempotent replay.
    replay = _review(store, riley, "legacy-riley-replay")
    assert replay["disposition"] == "USER_REVIEWED"
    assert _contacts(store) == ["Riley Example"]


def test_stale_downgrade_snapshot_cannot_overwrite_user_reviewed_row(tmp_path):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "stale-riley")
    with store.engine.connect() as connection:
        stale = list(connection.execute(select(m.contact_proposals).where(
            m.contact_proposals.c.id == riley)).mappings())
    assert stale[0]["disposition"] == "AWAITING_USER_REVIEW"

    assert _review(store, riley, "stale-riley-review")["disposition"] == "USER_REVIEWED"

    # A concurrent writer that read the row before the review still applies its
    # downgrade; the conditional UPDATE must leave the USER_REVIEWED row intact.
    with store.engine.begin() as connection:
        cp._flag_other_request_conflicts(connection, stale, now())
    assert _disposition(store, riley) == "USER_REVIEWED"
    assert "CONFLICTING_IDENTITIES" not in cp.read_contact_proposal(
        store, "fixture", riley)["review_reasons"]


def test_review_blocks_when_other_request_names_different_person_after_create(tmp_path):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "race-riley")
    casey = _create(store, "Casey Example", "race-casey")
    # The create-time check already moved Riley into review.
    assert _disposition(store, riley) == "REVIEW_REQUIRED"
    assert _disposition(store, casey) == "REVIEW_REQUIRED"
    with pytest.raises(ValueError):
        _review(store, casey, "race-casey-review")
    assert _contacts(store) == []
