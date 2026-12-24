"""Cross-request conflict checks for MJ-REF-046 contact proposals (SQLite only)."""
from services.company_discovery.contact_proposals import (
    build_contact_proposals,
    create_contact_proposals,
    list_contact_proposals,
)
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


def _evidence(name, request_scope):
    return {
        **request_scope,
        "source_reference": "https://careers.example.test/role",
        "observed_at": "2026-12-14T15:00:00Z",
        "attributed_name": name,
        "role_excerpt": f"{name} for the reliability team.",
    }


def _body(name, request_id, profile_id="fixture"):
    scope = {
        "profile_id": profile_id,
        "company_id": "company-synthetic",
        "company_purpose": "Synthetic hiring company",
        "job_id": "job-synthetic",
        "job_role": "Reliability Engineer",
    }
    return {
        "company_id": scope["company_id"],
        "company_purpose": scope["company_purpose"],
        "job_id": scope["job_id"],
        "job_role": scope["job_role"],
        "evidence": [_evidence(name, scope)],
        "request_id": request_id,
    }


def test_build_flags_name_that_differs_from_other_request_names():
    scope = {"profile_id": "p", "company_id": "c", "company_purpose": "x",
             "job_id": "j", "job_role": "r"}
    evidence = [{**scope, "source_reference": "https://careers.example.test/role",
                 "observed_at": "2026-12-14T15:00:00Z", "attributed_name": "Casey Example",
                 "role_excerpt": "Casey for reliability."}]
    result = build_contact_proposals(**scope, evidence=evidence,
                                     other_request_names=["Riley Example"])
    proposal = result["proposals"][0]
    assert "CONFLICTING_IDENTITIES" in proposal["review_reasons"]
    assert proposal["crm_handoff"] is None
    same = build_contact_proposals(**scope, evidence=evidence,
                                   other_request_names=["Casey Example"])
    assert same["proposals"][0]["disposition"] == "AWAITING_USER_REVIEW"


def test_second_request_with_different_name_flags_both_requests(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'contact-cross.db').as_posix()}"
    store = Store(url)
    store.migrate()
    store.save_profile(dict(PROFILE))
    store.save_profile({**PROFILE, "id": "fixture-other"})

    first = create_contact_proposals(store, "fixture", _body("Riley Example", "req-first"))
    assert [p["disposition"] for p in first["proposals"]] == ["AWAITING_USER_REVIEW"]

    # Same name in a second request does not create a conflict.
    same = create_contact_proposals(store, "fixture", _body("Riley Example", "req-same"))
    assert all("CONFLICTING_IDENTITIES" not in p["review_reasons"] for p in same["proposals"])
    assert all(p["disposition"] == "AWAITING_USER_REVIEW" for p in same["proposals"])

    other = create_contact_proposals(store, "fixture", _body("Casey Example", "req-other"))
    assert all("CONFLICTING_IDENTITIES" in p["review_reasons"] for p in other["proposals"])
    assert all(p["disposition"] == "REVIEW_REQUIRED" for p in other["proposals"])
    assert all(p["crm_handoff"] is None for p in other["proposals"])

    everything = list_contact_proposals(store, "fixture")["proposals"]
    by_request = {}
    for proposal in everything:
        by_request.setdefault(proposal["request_id"], []).append(proposal)
    for request_id in ("req-first", "req-same"):
        for proposal in by_request[request_id]:
            assert proposal["disposition"] == "REVIEW_REQUIRED"
            assert "CONFLICTING_IDENTITIES" in proposal["review_reasons"]
            assert proposal["crm_handoff"] is None

    # Other profiles are not affected by this job's conflicts.
    isolated = create_contact_proposals(
        store, "fixture-other", _body("Riley Example", "req-iso", "fixture-other"))
    assert all("CONFLICTING_IDENTITIES" not in p["review_reasons"] for p in isolated["proposals"])
    assert all(p["disposition"] == "AWAITING_USER_REVIEW" for p in isolated["proposals"])
    still = list_contact_proposals(store, "fixture")["proposals"]
    assert all(p["disposition"] == "REVIEW_REQUIRED" for p in still if p["request_id"] == "req-first")
