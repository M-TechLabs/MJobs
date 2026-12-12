"""Saved explanation readback at the boundaries of active scoring evidence."""

from copy import deepcopy

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from apps.api.matching_explanations import create_matching_explanations_router
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import build_explanation
from services.matching.selected_search_scoring import compose_selected_search_match
from tests.integration.test_spine import PROFILE


URL = "/profiles/fixture/search-profiles/search/jobs/job/match-explanation"


@pytest.fixture
def workspace(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'match.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        app = FastAPI()
        app.include_router(create_matching_explanations_router(store))
        with TestClient(app) as client:
            yield store, client
    finally:
        store.engine.dispose()


def _persist_match(store, weights):
    profile = store.profile("fixture")
    criteria = {}
    if weights is not None:
        criteria["role_scoring_profile"] = {
            "id": "systems", "version": "v1", "schema_version": 1,
            "role_family": "Systems", "weights": weights, "thresholds": {},
        }
    job = {
        "id": "job", "company_id": "company", "requisition": "req",
        "title": "Engineer", "description": "Synthetic role", "skills": ["Python"],
        "location": "Remote", "remote_type": "REMOTE",
        "attributes": {"specialized_signals": {
            name: {"score": score, "provenance": {"source": "posting", "evidence_ref": name}}
            for name, score in (("ai_intensity", 100), ("cloud", 100), ("unsupported", 101))
        }},
    }
    base = build_explanation(job, profile)
    result = compose_selected_search_match(job, base, criteria, candidate_profile=profile)
    with store.engine.begin() as db:
        db.execute(m.search_profiles.insert().values(
            id="search", profile_id="fixture", name="Systems", enabled=False, source_ids=[],
            criteria=criteria, created_at="2026-01-01", updated_at="2026-01-01",
        ))
        db.execute(m.companies.insert().values(id="company", name="Fixture", domain="example.test"))
        db.execute(m.jobs.insert().values(**job))
        db.execute(m.matches.insert().values(
            id="match", job_id="job", profile_id="fixture", profile_version=profile["version"],
            score=result["score"], missing=base["missing"], components={
                **base["components"], "scoring_profile": result["scoring_profile"],
                "scoring_contributions": result["scoring_contributions"],
            },
        ))


def _assert_stale(client):
    response = client.get(URL)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "MATCH_EXPLANATION_STALE_CONTEXT"


def test_independent_rounding_at_score_ceiling_excludes_invalid_signal(workspace):
    store, client = workspace
    _persist_match(store, {"skills": 1, "ai_intensity": 1, "cloud": 1, "unsupported": 90})
    response = client.get(URL)
    assert response.status_code == 200, response.text
    body = response.json()
    rows = {row["dimension"]: row for row in body["scoring_contributions"]}
    assert body["score"] == 100
    for name in ("skills", "ai_intensity", "cloud"):
        assert rows[name]["raw_score"] == 100
        assert rows[name]["weighted_contribution"] == 33.33
    assert rows["skills"]["provenance"] == {"source": "LEGACY_MATCH_BASELINE"}
    for name in ("ai_intensity", "cloud"):
        assert rows[name]["provenance"] == {"source": "posting", "evidence_ref": name}
    assert rows["unsupported"]["raw_score"] is None
    assert rows["unsupported"]["weighted_contribution"] is None
    assert rows["unsupported"]["provenance"] == {"source": "UNKNOWN"}


def test_all_unknown_requires_saved_score_to_match_skill_fallback(workspace):
    store, client = workspace
    _persist_match(store, {"skills": 0, "unsupported": 100})
    response = client.get(URL)
    assert response.status_code == 200, response.text
    assert response.json()["score"] == 100
    (row,) = response.json()["scoring_contributions"]
    assert row["dimension"] == "unsupported"
    assert row["raw_score"] is row["weighted_contribution"] is None
    with store.engine.begin() as db:
        db.execute(m.matches.update().values(score=0))
    _assert_stale(client)


@pytest.mark.parametrize(
    "weights", [None, {"skills": 100, "unsupported": 0}], ids=["legacy", "disabled"],
)
def test_unsupported_reason_cannot_hide_behind_unchanged_score(workspace, weights):
    store, client = workspace
    _persist_match(store, weights)
    assert client.get(URL).status_code == 200
    with store.engine.begin() as db:
        components = db.execute(select(m.matches.c.components)).scalar_one()
        components["scoring_contributions"].append({
            "dimension": "unsupported", "weight": 0, "raw_score": 0,
            "weighted_contribution": 0, "explanation": "Certification missing.",
            "provenance": {"source": "UNKNOWN"},
        })
        db.execute(m.matches.update().values(components=components))
    _assert_stale(client)


@pytest.mark.parametrize(("source", "unknown"), [
    ("LEGACY_MATCH_BASELINE", "UNKNOWN"),
    ("saved_skill_coverage", "  Unknown  "),
])
def test_legacy_baseline_cannot_attribute_points_to_unknown_evidence(workspace, source, unknown):
    store, client = workspace
    _persist_match(store, None)
    with store.engine.begin() as db:
        components = db.execute(select(m.matches.c.components)).scalar_one()
        provenance = components["scoring_contributions"][0]["provenance"]
        provenance["source"] = source
        provenance["evidence_ref"] = "fixture:skills"
        db.execute(m.matches.update().values(components=components))
    response = client.get(URL)
    assert response.status_code == 200, response.text
    assert response.json()["scoring_contributions"][0]["provenance"] == provenance
    with store.engine.begin() as db:
        provenance["source"] = unknown
        db.execute(m.matches.update().values(components=components))
    _assert_stale(client)
