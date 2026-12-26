"""Bounded public-source proposal workflow for MJ-REF-046 (SQLite only)."""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.contact_proposals import create_contact_proposals_router
from apps.api.professional_contacts import create_professional_contacts_router
from fixtures.public_contact_source_client import FixturePublicSourceFactory
from packages.persistence import models as m
from packages.persistence.store import Store, now
from tests.integration.test_spine import PROFILE


SCOPE = {
    "company_id": "company-synthetic",
    "company_purpose": "Synthetic hiring company",
    "job_id": "job-synthetic",
    "job_role": "Reliability Engineer",
}
OWNER = "/profiles/fixture/contact-proposals"


def _store(tmp_path):
    url = f"sqlite:///{(tmp_path / 'public-contact-proposals.db').as_posix()}"
    store = Store(url)
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.workspace_identity.insert(), {
            "id": "workspace", "operation_mode": "FIXTURE", "bound_at": now()})
    store.save_profile(dict(PROFILE))
    store.save_profile({**PROFILE, "id": "fixture-other"})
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


def _client(store, factory):
    app = FastAPI()
    app.include_router(create_contact_proposals_router(
        store, public_client_factory=factory))
    app.include_router(create_professional_contacts_router(store))
    return TestClient(app)


def _source(source_id, url, *, enabled=True, source_type="EMPLOYER_TEAM_PAGE"):
    return {"source_id": source_id, "source_type": source_type,
            "url": url, "enabled": enabled}


def _body(request_id, *sources):
    return {**SCOPE, "request_id": request_id, "sources": list(sources)}


def test_public_source_proposal_review_enters_crm_without_outbound_or_refetch(tmp_path):
    store = _store(tmp_path)
    url = "https://careers.example.test/team"
    factory = FixturePublicSourceFactory({url: "team_page_complete.html"})
    client = _client(store, factory)
    body = _body("public-create-1", _source("careers-team", url))

    created = client.post(f"{OWNER}/public-sources", json=body)
    assert created.status_code == 201, created.text
    result = created.json()
    assert result["outbound_action"] == "NONE"
    assert result["request_id"] == "public-create-1"
    assert result["sources"][0]["status"] == "FETCHED"
    proposal = result["proposals"][0]
    proposal_id = proposal["id"]
    assert proposal["attributed_name"] == "Riley Example"
    assert proposal["role_excerpt"] == "Riley Example, hiring manager for the reliability team."
    assert proposal["source_reference"] == url
    assert proposal["disposition"] == "AWAITING_USER_REVIEW"
    assert proposal["uncertainty"] == {"level": "LOW", "reasons": []}
    assert proposal["origin"]["source_id"] == "careers-team"
    assert len(factory.client_creations) == 1
    assert len(factory.get_calls) == 1
    assert factory.closed == [url]

    # Idempotent replay returns the stored proposal without another fetch.
    replay = client.post(f"{OWNER}/public-sources", json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["proposals"][0]["id"] == proposal_id
    assert len(factory.client_creations) == 1
    assert len(factory.get_calls) == 1
    conflict = client.post(
        f"{OWNER}/public-sources",
        json=_body("public-create-1", _source(
            "careers-team", "https://careers.example.test/other")))
    assert conflict.status_code == 409

    # Other profiles cannot read or review this proposal.
    assert client.get(
        f"/profiles/fixture-other/contact-proposals/{proposal_id}").status_code == 404
    assert client.post(
        f"/profiles/fixture-other/contact-proposals/{proposal_id}/review",
        json={"user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
              "request_id": "foreign-review"}).status_code == 404

    # Nothing entered the CRM before the explicit user review.
    assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == []
    review_path = f"{OWNER}/{proposal_id}/review"
    assert client.post(review_path, json={
        "user_reviewed": False, "reviewed_at": "2026-12-14T15:05:00Z",
        "request_id": "user-not-reviewed"}).status_code == 422
    assert client.post(review_path, json={
        "user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
        "request_id": "outbound-attempt", "send_outreach": True}).status_code == 422

    reviewed = client.post(review_path, json={
        "user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
        "request_id": "public-review-1"})
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["disposition"] == "USER_REVIEWED"
    assert reviewed.json()["outbound_action"] == "NONE"
    assert reviewed.json()["crm_contact_id"]
    readback = client.get(f"{OWNER}/{proposal_id}").json()
    assert readback["origin"]["kind"] == "PUBLIC_SOURCE"
    assert readback["uncertainty"] == {"level": "LOW", "reasons": []}
    candidate = readback["crm_handoff"]["candidate"]
    assert candidate["user_reviewed"] is True
    assert candidate["reviewed_at"] == "2026-12-14T15:05:00+00:00"
    assert readback["crm_handoff"]["status"] == "USER_REVIEWED_CANDIDATE"

    contacts = client.get("/profiles/fixture/professional-contacts").json()["contacts"]
    assert len(contacts) == 1
    contact = contacts[0]
    assert contact["name"] == "Riley Example"
    assert contact["role"] == "Riley Example, hiring manager for the reliability team."
    assert contact["email"] == ""
    assert contact["source_type"] == "CITED_SOURCE"
    assert contact["source_url"] == url
    assert {(link["type"], link["entity_id"]) for link in contact["links"]} == {
        ("company", "company-synthetic"), ("job", "job-synthetic"),
    }
    paths = {getattr(route, "path", "") for route in client.app.routes}
    assert not any("send" in path or "outreach" in path or "submit" in path
                   for path in paths if path.startswith("/profiles"))
    store.engine.dispose()


def test_public_source_conflict_requires_review_and_dismissal_releases_one_name(tmp_path):
    store = _store(tmp_path)
    url = "https://careers.example.test/hiring-team"
    factory = FixturePublicSourceFactory({url: "team_page_conflicting.html"})
    client = _client(store, factory)
    created = client.post(
        f"{OWNER}/public-sources",
        json=_body("public-conflict", _source("hiring-team", url)))
    assert created.status_code == 201, created.text
    proposals = created.json()["proposals"]
    assert {p["attributed_name"] for p in proposals} == {"Riley Example", "Casey Example"}
    assert all(p["disposition"] == "REVIEW_REQUIRED" for p in proposals)
    assert all(p["review_reasons"] == ["CONFLICTING_IDENTITIES"] for p in proposals)
    assert all(p["crm_handoff"] is None for p in proposals)
    assert all(p["uncertainty"]["level"] == "HIGH" for p in proposals)
    by_name = {p["attributed_name"]: p for p in proposals}
    riley, casey = by_name["Riley Example"], by_name["Casey Example"]
    for proposal in proposals:
        response = client.post(f"{OWNER}/{proposal['id']}/review", json={
            "user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
            "request_id": f"conflict-review-{proposal['id']}"})
        assert response.status_code == 422
    assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == []

    dismissed = client.post(f"{OWNER}/{casey['id']}/dismiss", json={
        "user_reviewed": True, "dismissed_at": "2026-12-14T15:10:00Z"})
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["outbound_action"] == "NONE"
    released = client.get(f"{OWNER}/{riley['id']}").json()
    assert released["disposition"] == "AWAITING_USER_REVIEW"
    assert released["review_reasons"] == []
    assert released["uncertainty"]["level"] == "LOW"
    assert released["crm_handoff"]["status"] == "NOT_REVIEWED"
    reviewed = client.post(f"{OWNER}/{riley['id']}/review", json={
        "user_reviewed": True, "reviewed_at": "2026-12-14T15:15:00Z",
        "request_id": "conflict-review-riley"})
    assert reviewed.status_code == 200, reviewed.text
    contacts = client.get("/profiles/fixture/professional-contacts").json()["contacts"]
    assert [contact["name"] for contact in contacts] == ["Riley Example"]
    store.engine.dispose()


def test_public_source_and_user_evidence_share_cross_request_conflict_checks(tmp_path):
    store = _store(tmp_path)
    url = "https://careers.example.test/team"
    factory = FixturePublicSourceFactory({url: "team_page_complete.html"})
    client = _client(store, factory)
    first = client.post(
        f"{OWNER}/public-sources",
        json=_body("public-riley", _source("careers-team", url)))
    assert first.status_code == 201, first.text
    assert first.json()["proposals"][0]["disposition"] == "AWAITING_USER_REVIEW"

    evidence = {
        "profile_id": "fixture", **SCOPE,
        "source_reference": "https://careers.example.test/role",
        "observed_at": "2026-12-14T15:00:00Z",
        "attributed_name": "Casey Example",
        "role_excerpt": "Casey Example, recruiter for the reliability team.",
    }
    second = client.post(OWNER, json={
        **SCOPE, "evidence": [evidence], "request_id": "user-casey"})
    assert second.status_code == 201, second.text
    assert second.json()["proposals"][0]["review_reasons"] == ["CONFLICTING_IDENTITIES"]
    everything = client.get(OWNER).json()["proposals"]
    assert [p["disposition"] for p in everything] == ["REVIEW_REQUIRED", "REVIEW_REQUIRED"]
    assert all("CONFLICTING_IDENTITIES" in p["review_reasons"] for p in everything)
    assert all(p["crm_handoff"] is None for p in everything)

    # Reusing a request ID from the user-evidence path is rejected.
    assert client.post(
        f"{OWNER}/public-sources",
        json=_body("user-casey", _source("careers-team", url))).status_code == 409
    store.engine.dispose()


def test_public_source_missing_identity_and_blocked_source_via_api(tmp_path):
    store = _store(tmp_path)
    missing_url = "https://careers.example.test/recruiting"
    factory = FixturePublicSourceFactory({missing_url: "team_page_missing_name.html"})
    client = _client(store, factory)
    body = _body(
        "public-missing-identity",
        _source("linkedin", "https://www.linkedin.com/in/synthetic-person"),
        _source("recruiting", missing_url),
    )
    created = client.post(f"{OWNER}/public-sources", json=body)
    assert created.status_code == 201, created.text
    result = created.json()
    assert [(row["source_id"], row["status"], row["reason"]) for row in result["sources"]] == [
        ("linkedin", "BLOCKED", "SOURCE_HOST_BLOCKED"),
        ("recruiting", "FETCHED", None),
    ]
    assert factory.client_creations == [missing_url]
    proposal = result["proposals"][0]
    assert proposal["attributed_name"] is None
    assert proposal["role_excerpt"] == "Recruiter for the reliability team."
    assert proposal["review_reasons"] == ["MISSING_ATTRIBUTED_NAME"]
    assert proposal["disposition"] == "REVIEW_REQUIRED"
    assert proposal["crm_handoff"] is None
    assert proposal["uncertainty"] == {"level": "HIGH", "reasons": ["IDENTITY_MISSING"]}
    refused = client.post(f"{OWNER}/{proposal['id']}/review", json={
        "user_reviewed": True, "reviewed_at": "2026-12-14T15:05:00Z",
        "request_id": "missing-identity-review"})
    assert refused.status_code == 422
    assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == []

    # A request with only blocked sources persists nothing and replays without fetching.
    blocked_only = _body(
        "public-blocked-only",
        _source("indeed", "https://www.indeed.com/cmp/synthetic"))
    replay_one = client.post(f"{OWNER}/public-sources", json=blocked_only)
    replay_two = client.post(f"{OWNER}/public-sources", json=blocked_only)
    assert replay_one.status_code == replay_two.status_code == 201
    assert replay_one.json() == replay_two.json()
    assert replay_one.json()["proposals"] == []
    assert replay_one.json()["sources"][0]["status"] == "BLOCKED"
    assert factory.client_creations == [missing_url]
    store.engine.dispose()


def test_public_source_request_limit_via_api_and_validation(tmp_path):
    store = _store(tmp_path)
    urls = [f"https://careers.example.test/team-{index}" for index in range(1, 6)]
    factory = FixturePublicSourceFactory({
        url: "team_page_complete.html" for url in urls
    })
    client = _client(store, factory)
    body = _body(
        "public-request-limit",
        *[_source(f"source-{index}", url) for index, url in enumerate(urls, start=1)])
    created = client.post(f"{OWNER}/public-sources", json=body)
    assert created.status_code == 201, created.text
    assert [row["status"] for row in created.json()["sources"]] == [
        "FETCHED", "FETCHED", "FETCHED", "REQUEST_LIMIT", "REQUEST_LIMIT"]
    assert factory.client_creations == [urls[0]]
    assert factory.get_calls == urls[:3]
    assert factory.closed == [urls[0]]
    assert len(created.json()["proposals"]) == 3

    assert client.post(f"{OWNER}/public-sources", json=_body("no-sources")).status_code == 422
    too_many = _body(
        "too-many-sources",
        *[_source(f"extra-{index}", f"https://careers.example.test/extra-{index}")
          for index in range(6)])
    assert client.post(f"{OWNER}/public-sources", json=too_many).status_code == 422
    with_headers = _body(
        "unsupported-source-field",
        {**_source("headers", urls[0]), "headers": {"Authorization": "synthetic"}})
    assert client.post(f"{OWNER}/public-sources", json=with_headers).status_code == 422
    with_outbound = {
        **_body("outbound-field", _source("team", urls[0])), "send_outreach": True}
    assert client.post(f"{OWNER}/public-sources", json=with_outbound).status_code == 422
    store.engine.dispose()


def test_credential_source_url_is_not_persisted_when_mixed_with_valid_source(tmp_path):
    store = _store(tmp_path)
    valid_url = "https://careers.example.test/team"
    credential_url = "https://synthetic-user:synthetic-pass@careers.example.test/private"
    factory = FixturePublicSourceFactory({valid_url: "team_page_complete.html"})
    client = _client(store, factory)
    body = _body(
        "credential-mixed",
        _source("valid", valid_url),
        _source("credential", credential_url),
    )
    created = client.post(f"{OWNER}/public-sources", json=body)
    assert created.status_code == 201, created.text
    result = created.json()
    by_id = {row["source_id"]: row for row in result["sources"]}
    assert (by_id["valid"]["status"], by_id["valid"]["reason"]) == ("FETCHED", None)
    assert (by_id["credential"]["status"], by_id["credential"]["reason"]) == (
        "BLOCKED", "SOURCE_URL_INVALID")
    assert by_id["credential"]["url"] is None
    assert len(result["proposals"]) == 1
    response_text = json.dumps(result)
    assert "synthetic-pass" not in response_text
    assert "synthetic-user" not in response_text
    assert credential_url not in response_text

    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.contact_proposals).where(
            m.contact_proposals.c.request_id == "credential-mixed")).mappings())
    assert rows
    stored = "\n".join(row["evidence_json"] for row in rows)
    assert "synthetic-pass" not in stored
    assert "synthetic-user" not in stored
    assert credential_url not in stored
    assert valid_url in stored
    assert all(row["proposal_json"].find("synthetic-pass") == -1 for row in rows)

    replay = client.post(f"{OWNER}/public-sources", json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["proposals"][0]["id"] == result["proposals"][0]["id"]
    assert factory.client_creations == [valid_url]
    assert factory.get_calls == [valid_url]
    store.engine.dispose()


def test_deeply_nested_jsonld_is_rejected_via_api_without_server_error(tmp_path):
    store = _store(tmp_path)
    url = "https://careers.example.test/deep-jsonld"
    nested = "[" * 5000 + "]" * 5000
    content = (
        '<!doctype html><html><head><script type="application/ld+json">'
        + nested + "</script></head><body></body></html>"
    ).encode("utf-8")
    factory = FixturePublicSourceFactory({url: content})
    client = _client(store, factory)
    response = client.post(
        f"{OWNER}/public-sources",
        json=_body("deep-jsonld", _source("deep", url)))
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["sources"][0]["status"] == "REJECTED"
    assert result["sources"][0]["reason"] == "PUBLIC_SOURCE_JSON_DEPTH_LIMIT"
    assert result["proposals"] == []
    assert result["outbound_action"] == "NONE"
    assert factory.closed == [url]
    store.engine.dispose()


def test_role_evidence_without_recruiter_label_still_requires_review_and_conflict_gate(tmp_path):
    store = _store(tmp_path)
    url = "https://careers.example.test/engineering"
    factory = FixturePublicSourceFactory({url: "team_page_ambiguous_role.html"})
    client = _client(store, factory)

    created = client.post(
        f"{OWNER}/public-sources",
        json=_body("non-recruiter-role", _source("eng-team", url)))
    assert created.status_code == 201, created.text
    proposal = created.json()["proposals"][0]
    assert proposal["attributed_name"] == "Jordan Example"
    assert proposal["role_excerpt"] == "Engineering Manager"
    assert proposal["disposition"] == "AWAITING_USER_REVIEW"
    assert proposal["review_reasons"] == []
    assert proposal["uncertainty"] == {"level": "LOW", "reasons": []}
    assert proposal["crm_handoff"]["status"] == "NOT_REVIEWED"

    # Nothing enters the CRM until explicit user review.
    assert client.get("/profiles/fixture/professional-contacts").json()["contacts"] == []

    # Conflicting identity without recruiter/hiring-manager wording still requires review.
    conflict_page = (
        '<!doctype html><html><head><script type="application/ld+json">'
        '{"@context":"https://schema.org","@graph":['
        '{"@type":"Person","name":"Jordan Example","jobTitle":"Engineering Manager"},'
        '{"@type":"Person","name":"Casey Example","jobTitle":"Staff Engineer"}'
        ']}</script></head><body></body></html>'
    ).encode("utf-8")
    conflict_url = "https://careers.example.test/engineering-conflict"
    conflict_factory = FixturePublicSourceFactory({conflict_url: conflict_page})
    conflict_client = _client(store, conflict_factory)
    conflicted = conflict_client.post(
        f"{OWNER}/public-sources",
        json=_body("non-recruiter-conflict", _source("eng-conflict", conflict_url)))
    assert conflicted.status_code == 201, conflicted.text
    items = conflicted.json()["proposals"]
    assert {item["attributed_name"] for item in items} == {"Jordan Example", "Casey Example"}
    assert all(item["disposition"] == "REVIEW_REQUIRED" for item in items)
    assert all(item["review_reasons"] == ["CONFLICTING_IDENTITIES"] for item in items)
    assert all(item["crm_handoff"] is None for item in items)
    assert all(item["uncertainty"] == {"level": "HIGH", "reasons": ["IDENTITY_CONFLICT"]}
               for item in items)
    store.engine.dispose()
