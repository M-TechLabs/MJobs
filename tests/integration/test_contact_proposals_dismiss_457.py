"""Conflict resolution by user dismissal for MJ-REF-046 proposals (SQLite only)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.contact_proposals import create_contact_proposals_router
from services.company_discovery import contact_proposals as cp
from tests.integration.test_contact_proposals_review_conflict_457 import (
    _body,
    _contacts,
    _create,
    _review,
    _store,
)


def _dismiss(store, proposal_id, profile_id="fixture"):
    return cp.dismiss_contact_proposal(
        store, profile_id, proposal_id, user_reviewed=True,
        dismissed_at="2026-12-14T15:10:00Z")


def _read(store, proposal_id):
    return cp.read_contact_proposal(store, "fixture", proposal_id)


def test_dismissing_the_wrong_name_releases_the_other_for_explicit_review(tmp_path):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "dismiss-riley")
    casey = _create(store, "Casey Example", "dismiss-casey")

    dismissed = _dismiss(store, casey)
    assert dismissed["dismissed_at"] == "2026-12-14T15:10:00+00:00"
    assert dismissed["crm_handoff"] is None
    assert dismissed["attributed_name"] == "Casey Example"
    assert dismissed["outbound_action"] == "NONE"

    released = _read(store, riley)
    assert released["disposition"] == "AWAITING_USER_REVIEW"
    assert released["review_reasons"] == []
    assert released["crm_handoff"]["status"] == "NOT_REVIEWED"
    assert released["crm_handoff"]["candidate"]["user_reviewed"] is False
    assert _contacts(store) == []

    with pytest.raises(ValueError, match="CONTACT_PROPOSAL_NOT_ELIGIBLE_FOR_REVIEW"):
        _review(store, casey, "dismiss-casey-review")
    assert _review(store, riley, "dismiss-riley-review")["disposition"] == "USER_REVIEWED"
    assert _contacts(store) == ["Riley Example"]

    # A dismissed name no longer conflicts with later matching evidence.
    again = _create(store, "Riley Example", "dismiss-riley-again")
    assert _read(store, again)["disposition"] == "AWAITING_USER_REVIEW"
    # Replaying the dismissed request does not revive it.
    replay = cp.create_contact_proposals(
        store, "fixture", _body("Casey Example", "dismiss-casey"))["proposals"][0]
    assert replay["dismissed_at"] and replay["crm_handoff"] is None


def test_conflict_stays_while_two_names_remain_and_other_reasons_are_kept(tmp_path):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "three-riley")
    casey = _create(store, "Casey Example", "three-casey")
    incomplete = _body("Riley Example", "three-incomplete")
    incomplete["evidence"][0]["role_excerpt"] = None
    partial = cp.create_contact_proposals(
        store, "fixture", incomplete)["proposals"][0]["id"]
    morgan = _create(store, "Morgan Example", "three-morgan")

    _dismiss(store, casey)
    for proposal_id in (riley, partial, morgan):
        assert "CONFLICTING_IDENTITIES" in _read(store, proposal_id)["review_reasons"]

    _dismiss(store, morgan)
    assert _read(store, riley)["disposition"] == "AWAITING_USER_REVIEW"
    held = _read(store, partial)
    assert held["disposition"] == "REVIEW_REQUIRED"
    assert held["review_reasons"] == ["MISSING_ROLE_EXCERPT"]
    assert held["crm_handoff"] is None


def test_dismissal_requires_a_user_and_cannot_undo_a_crm_save(tmp_path):
    store = _store(tmp_path)
    riley = _create(store, "Riley Example", "guard-riley")
    with pytest.raises(ValueError, match="CONTACT_PROPOSAL_REVIEW_REQUIRED"):
        cp.dismiss_contact_proposal(store, "fixture", riley, user_reviewed=False,
                                    dismissed_at="2026-12-14T15:10:00Z")
    _review(store, riley, "guard-riley-review")

    app = FastAPI()
    app.include_router(create_contact_proposals_router(store))
    client = TestClient(app)
    body = {"user_reviewed": True, "dismissed_at": "2026-12-14T15:10:00Z"}
    path = "/profiles/fixture/contact-proposals/{}/dismiss"
    assert client.post(path.format(riley), json=body).status_code == 409
    assert client.post(path.format("missing"), json=body).status_code == 404

    casey = _create(store, "Casey Example", "guard-casey")
    response = client.post(path.format(casey), json=body)
    assert response.status_code == 200
    first = response.json()
    later = client.post(path.format(casey), json={
        **body, "dismissed_at": "2026-12-15T00:00:00Z"}).json()
    assert later["dismissed_at"] == first["dismissed_at"]
    assert _contacts(store) == ["Riley Example"]
