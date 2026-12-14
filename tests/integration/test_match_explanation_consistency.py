"""Saved explanation readback at the boundaries of active scoring evidence."""

from copy import deepcopy

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from apps.api.main import create_app
from apps.api.matching_explanations import create_matching_explanations_router
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import build_explanation, recalculate
from services.matching.explainable_breakdown import build_saved_match_breakdown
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


def _seed_saved_snapshot(store, *, score, components):
    profile = store.profile("fixture")
    with store.engine.begin() as db:
        db.execute(m.companies.insert().values(
            id="company", name="Fixture", domain="example.test",
        ))
        db.execute(m.jobs.insert().values(
            id="job", company_id="company", requisition="req", title="Engineer",
            description="Synthetic role", skills=["Python"], location="Remote",
            remote_type="REMOTE", attributes={},
        ))
        db.execute(m.routes.insert().values(
            id="route", job_id="job", company_id="company", provider="GREENHOUSE",
            tenant="synthetic", requisition="req",
            url="https://synthetic.example.test/apply/job",
        ))
        db.execute(m.matches.insert().values(
            id="match", job_id="job", profile_id="fixture",
            profile_version=profile["version"], score=score, missing=[],
            components=components,
        ))


def _saved_contribution(dimension, *, weight, raw_score, weighted, source,
                        evidence_ref=None):
    provenance = {"source": source}
    if evidence_ref is not None:
        provenance["evidence_ref"] = evidence_ref
    return {
        "dimension": dimension,
        "weight": weight,
        "raw_score": raw_score,
        "weighted_contribution": weighted,
        "explanation": "Synthetic persisted contribution.",
        "provenance": provenance,
    }


def _snapshot(store):
    with store.engine.connect() as connection:
        return {
            table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
            for table in m.metadata.sorted_tables
        }


def _reload_job(tmp_path, store, job_id="job", profile_id="fixture"):
    app = create_app(store, "http://127.0.0.1:1", str(tmp_path),
                     operation_mode="FIXTURE")
    with TestClient(app) as client:
        response = client.get(f"/jobs/{job_id}", params={"profile_id": profile_id})
    assert response.status_code == 200, response.text
    return response.json()


def test_saved_snapshot_signed_breakdown_reloads_through_jobs_entry(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'reload.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        store.save_profile({
            **deepcopy(PROFILE), "id": "other", "email": "other@example.test",
        })
        _seed_saved_snapshot(store, score=91.0, components={"scoring_contributions": [
            _saved_contribution("skills", weight=100, raw_score=96, weighted=96.0,
                                source="LEGACY_MATCH_BASELINE"),
            _saved_contribution("education", weight=10, raw_score=0, weighted=-5.0,
                                source="EDUCATION_RULES", evidence_ref="job:education"),
            _saved_contribution("ai_intensity", weight=20, raw_score=None, weighted=None,
                                source="UNKNOWN"),
        ]})

        before_reads = _snapshot(store)
        reloaded = _reload_job(tmp_path, store)
        assert reloaded["match"]["score"] == 91.0
        breakdown = build_saved_match_breakdown(
            reloaded["match"]["score"], reloaded["match"]["components"],
        )
        assert breakdown["total_score"] == 91.0
        assert breakdown["signed_subtotal"] == 91.0
        assert breakdown["state"] == "READY"
        assert breakdown["positive_factors"][0]["points"] == 96.0
        assert breakdown["negative_factors"][0]["points"] == -5.0
        assert breakdown["negative_factors"][0]["evidence"] == "EDUCATION_RULES · job:education"
        (unknown,) = breakdown["unknown_factors"]
        assert unknown["dimension"] == "ai_intensity"
        assert unknown["points"] == 0
        assert "UNKNOWN Ai Intensity" in breakdown["formatted_text"]
        assert "Score: 91" in breakdown["formatted_text"]
        assert reloaded["match_explanation"] == breakdown

        # Profile scoping is enforced by the existing jobs entrypoint: another
        # profile sees no saved match, and the read performs no writes.
        other = _reload_job(tmp_path, store, profile_id="other")
        assert other["match"] is None
        assert "match_explanation" not in other
        assert _snapshot(store) == before_reads

        # A fresh Store proves the snapshot and the projection both persist.
        store.engine.dispose()
        reopened = Store(store.url)
        try:
            persisted = reopened.job("job", profile_id="fixture")
        finally:
            reopened.engine.dispose()
        again = build_saved_match_breakdown(
            persisted["match"]["score"], persisted["match"]["components"],
        )
        assert again == breakdown
    finally:
        store.engine.dispose()


def test_saved_snapshot_breakdown_discloses_mismatch_and_unavailable_after_reload(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'mismatch.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        _seed_saved_snapshot(store, score=91.0, components={"scoring_contributions": [
            _saved_contribution("skills", weight=100, raw_score=96, weighted=96.0,
                                source="LEGACY_MATCH_BASELINE"),
        ]})

        reloaded = _reload_job(tmp_path, store)
        breakdown = build_saved_match_breakdown(
            reloaded["match"]["score"], reloaded["match"]["components"],
        )
        assert breakdown["total_score"] == 91.0
        assert breakdown["signed_subtotal"] == 96.0
        assert breakdown["state"] == "MISMATCH"
        assert breakdown["reconciliation"]["difference"] == -5.0
        assert len(breakdown["positive_factors"]) == 1
        assert breakdown["negative_factors"] == []
        assert "difference -5" in breakdown["formatted_text"]
        assert reloaded["match_explanation"]["state"] == "MISMATCH"

        with store.engine.begin() as db:
            db.execute(m.matches.update().values(components={}))
        reloaded = _reload_job(tmp_path, store)
        unavailable = build_saved_match_breakdown(
            reloaded["match"]["score"], reloaded["match"]["components"],
        )
        assert unavailable["total_score"] == 91.0
        assert unavailable["state"] == "UNAVAILABLE"
        assert unavailable["positive_factors"] == []
        assert unavailable["negative_factors"] == []
        assert "Score: 91" in unavailable["formatted_text"]
        assert reloaded["match_explanation"]["state"] == "UNAVAILABLE"
    finally:
        store.engine.dispose()


def test_out_of_contract_contributions_return_unavailable_through_jobs_entry(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'numeric-bounds.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        store.save_profile({
            **deepcopy(PROFILE), "id": "other", "email": "other@example.test",
        })
        _seed_saved_snapshot(store, score=91.0, components={"scoring_contributions": [
            _saved_contribution("skills", weight=100, raw_score=96, weighted=10 ** 400,
                                source="LEGACY_MATCH_BASELINE"),
        ]})

        # Huge integers, huge finite values and malformed/mismatched values are
        # all outside the supported producer contract and must not overflow the
        # read. Literal JSON inf/NaN are rejected earlier by the endpoint
        # serializer and are covered directly by the unit-level arithmetic test.
        for name, weighted in (
            ("huge_integer", 10 ** 400),
            ("huge_finite", 1e308),
            ("huge_negative", -1e308),
            ("out_of_contract_high", 101),
            ("out_of_contract_low", -101),
            ("malformed_string", "96"),
            ("malformed_null", None),
        ):
            with store.engine.begin() as db:
                db.execute(m.matches.update().values(components={
                    "scoring_contributions": [_saved_contribution(
                        "skills", weight=100, raw_score=96, weighted=weighted,
                        source="LEGACY_MATCH_BASELINE",
                    )],
                }))
            before_read = _snapshot(store)
            reloaded = _reload_job(tmp_path, store)
            assert reloaded["match"]["score"] == 91.0, name
            projection = reloaded["match_explanation"]
            assert projection["state"] == "UNAVAILABLE", name
            assert projection["total_score"] == 91.0, name
            assert projection["positive_factors"] == [], name
            assert _snapshot(store) == before_read, name

        other = _reload_job(tmp_path, store, profile_id="other")
        assert other["match"] is None
        assert "match_explanation" not in other
    finally:
        store.engine.dispose()


def test_supported_boundary_contributions_project_ready_through_jobs_entry(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'numeric-boundary.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        _seed_saved_snapshot(store, score=0.0, components={"scoring_contributions": [
            _saved_contribution("positive", weight=100, raw_score=100, weighted=100.0,
                                source="LEGACY_MATCH_BASELINE"),
            _saved_contribution("negative", weight=100, raw_score=0, weighted=-100.0,
                                source="EDUCATION_RULES", evidence_ref="job:education"),
        ]})

        before_read = _snapshot(store)
        reloaded = _reload_job(tmp_path, store)
        assert reloaded["match"]["score"] == 0.0
        projection = reloaded["match_explanation"]
        assert projection["state"] == "READY"
        assert projection["total_score"] == 0.0
        assert projection["signed_subtotal"] == 0.0
        assert [row["points"] for row in projection["positive_factors"]] == [100.0]
        assert [row["points"] for row in projection["negative_factors"]] == [-100.0]
        assert _snapshot(store) == before_read
    finally:
        store.engine.dispose()


def test_normal_producer_signed_breakdown_reloads_with_exact_score(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'producer.db').as_posix()}")
    try:
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        with store.engine.begin() as db:
            db.execute(m.companies.insert().values(
                id="producer-company", name="Producer Fixture",
                domain="producer.example.test",
            ))
            db.execute(m.jobs.insert().values(
                id="producer-job", company_id="producer-company",
                requisition="producer-req", title="Signed Producer Engineer",
                description="Synthetic producer evidence role", skills=["Python"],
                location="Remote", remote_type="REMOTE",
                attributes={"specialized_signals": {
                    "ai_intensity": {
                        "score": 80,
                        "provenance": {
                            "source": "EMPLOYER_POSTING_METADATA",
                            "evidence_ref": "posting:producer-ai-intensity",
                        },
                    },
                }},
            ))
            db.execute(m.routes.insert().values(
                id="producer-route", job_id="producer-job",
                company_id="producer-company", provider="GREENHOUSE",
                tenant="synthetic-producer", requisition="producer-req",
                url="https://producer.example.test/apply/producer-job",
            ))

        criteria = {"role_scoring_profile": {
            "id": "producer-profile", "version": "producer-v1",
            "schema_version": 1, "role_family": "Producer",
            "weights": {"skills": 50, "ai_intensity": 50}, "thresholds": {},
        }}
        recalculate(store, "fixture", candidate_job_ids=["producer-job"],
                    scoring_criteria=criteria)
        with store.engine.connect() as db:
            saved = dict(db.execute(select(m.matches).where(
                m.matches.c.job_id == "producer-job",
                m.matches.c.profile_id == "fixture",
            )).mappings().one())

        # Real producer contributions: 50% skills baseline (100) + 50% AI (80).
        saved_score = saved["score"]
        assert saved_score == 90.0
        contributions = {
            row["dimension"]: row["weighted_contribution"]
            for row in saved["components"]["scoring_contributions"]
        }
        assert contributions == {"ai_intensity": 40.0, "skills": 50.0}

        before_read = _snapshot(store)
        reloaded = _reload_job(tmp_path, store, job_id="producer-job")
        assert reloaded["match"]["score"] == 90.0
        projection = reloaded["match_explanation"]
        assert projection["total_score"] == 90.0
        assert projection["signed_subtotal"] == 90.0
        assert projection["state"] == "READY"
        assert projection["reconciliation"] is None
        # Deterministic user-visible order: larger contribution first.
        assert [row["dimension"] for row in projection["positive_factors"]] == [
            "skills", "ai_intensity",
        ]
        assert [row["points"] for row in projection["positive_factors"]] == [50.0, 40.0]
        assert projection["negative_factors"] == []
        assert projection["unknown_factors"] == []
        assert projection["formatted_text"] == (
            "+50 Skills\n+40 Ai Intensity\n\nScore: 90"
        )
        assert _snapshot(store) == before_read

        # The same persisted producer snapshot and ordering survive a fresh Store.
        store.engine.dispose()
        reopened = Store(store.url)
        try:
            persisted = reopened.job("producer-job", profile_id="fixture")
        finally:
            reopened.engine.dispose()
        again = build_saved_match_breakdown(
            persisted["match"]["score"], persisted["match"]["components"],
        )
        assert again == projection
    finally:
        store.engine.dispose()
