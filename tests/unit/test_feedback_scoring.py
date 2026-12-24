"""Deterministic reviewed feedback preferences in match and saved-search scoring."""
from copy import deepcopy

import pytest

from services.matching.engine import batch_score_job_matches, score_job_match
from services.matching.feedback_scoring import (
    FEEDBACK_PREFERENCE_INCREASE_WEIGHT,
    FEEDBACK_PREFERENCE_DECREASE_WEIGHT,
    apply_feedback_preferences_to_ordinary_score,
    feedback_contribution_rows,
    normalize_feedback_preferences,
    validate_feedback_receipt,
)
from services.matching.selected_search_scoring import compose_selected_search_match


PROFILE = {
    "id": "profile",
    "preferences": {
        "desired_roles": ["Systems Administrator"],
        "work_arrangements": ["REMOTE"],
        "employment_types": ["FULL_TIME"],
        "salary_expectations": "$90000-$110000 per year",
    },
    "contact": {"country": "US", "state": "OK"},
    "facts": [
        {"kind": "skill", "text": "Python", "source": "approved", "verified": True,
         "user_approved": True, "confidence": 100},
        {"kind": "skill", "text": "Linux", "source": "approved", "verified": True,
         "user_approved": True, "confidence": 100},
    ],
}

ALIGNED_JOB = {
    "id": "job-aligned",
    "company_id": "company-a",
    "title": "Systems Administrator",
    "remote_type": "REMOTE_US",
    "skills": ["Python", "Linux"],
    "attributes": {
        "required_skills": ["Python", "Linux"],
        "employment_type": "FULL_TIME",
        "remote_regions": ["US"],
        "salary_min": 95000,
        "salary_max": 115000,
        "salary_currency": "USD",
        "salary_period": "YEAR",
        "salary_source": "EMPLOYER_PROVIDED",
        "experience_level": "SENIOR",
    },
}

MISMATCH_JOB = {
    "id": "job-mismatch",
    "company_id": "company-b",
    "title": "Dental Assistant",
    "remote_type": "REMOTE_COUNTRY",
    "skills": ["Welding"],
    "attributes": {
        "required_skills": ["Welding"],
        "employment_type": "PART_TIME",
        "remote_regions": ["Canada"],
        "salary_min": 50000,
        "salary_max": 60000,
        "salary_currency": "USD",
        "salary_period": "YEAR",
        "salary_source": "EMPLOYER_PROVIDED",
        "experience_level": "MID",
    },
}

UNKNOWN_JOB = {
    "id": "job-unknown",
    "company_id": "company-c",
    "title": "",
    "remote_type": "UNKNOWN",
    "skills": [],
    "attributes": {},
}


def preference(dimension, direction="INCREASE", *, category=None, job_id="job-aligned",
               company_id=None, seniority_level=None, created_at="2026-12-01T00:00:00Z",
               preference_id=None):
    return {
        "id": preference_id or f"pref-{dimension}",
        "job_id": job_id,
        "company_id": company_id,
        "category": category,
        "seniority_level": seniority_level,
        "dimension": dimension,
        "direction": direction,
        "created_at": created_at,
    }


def _row(rows, dimension):
    return next(row for row in rows if row["dimension"] == f"feedback_preference_{dimension}")


def test_latest_reviewed_preference_per_dimension_is_order_independent():
    older = preference("salary", "INCREASE", created_at="2026-12-01T00:00:00Z",
                       preference_id="salary-a")
    newer = preference("salary", "DECREASE", created_at="2026-12-02T00:00:00Z",
                       preference_id="salary-z")
    tie_lower = preference("company", "INCREASE", created_at="2026-12-03T00:00:00Z",
                           preference_id="company-a", company_id="company-a",
                           category="BAD_COMPANY")
    tie_higher = preference("company", "DECREASE", created_at="2026-12-03T00:00:00Z",
                            preference_id="company-z", company_id="company-a",
                            category="GOOD_MATCH")

    first = normalize_feedback_preferences([newer, older, tie_lower, tie_higher])
    second = normalize_feedback_preferences([tie_higher, older, tie_lower, newer])

    assert first == second
    assert list(first) == ["company", "salary"]
    assert first["salary"]["id"] == "salary-z"
    assert first["company"]["id"] == "company-z"
    assert preference("salary") == preference("salary")
    assert "created_at" in older
    assert normalize_feedback_preferences(None) == {}
    assert normalize_feedback_preferences([]) == {}


@pytest.mark.parametrize("preferences", [
    "not-a-list",
    [None],
    [{"id": "", "dimension": "salary", "direction": "INCREASE",
      "created_at": "2026-12-01T00:00:00Z"}],
    [{"id": "x", "dimension": "compensation", "direction": "INCREASE",
      "created_at": "2026-12-01T00:00:00Z"}],
    [{"id": "x", "dimension": "salary", "direction": "INCREASE",
      "created_at": "not-a-time"}],
    [{"id": "x", "dimension": "salary", "direction": "REVIEW",
      "created_at": "2026-12-01T00:00:00Z"}],
    [{"id": "x", "dimension": "seniority", "direction": "INCREASE",
      "created_at": "2026-12-01T00:00:00Z", "seniority_level": "UNVERIFIED"}],
    [{"id": "x", "dimension": "salary", "direction": "INCREASE",
      "created_at": "2026-12-01T00:00:00Z", "category": "AUTO_APPLY"}],
])
def test_malformed_reviewed_preferences_fail_closed(preferences):
    with pytest.raises(ValueError):
        normalize_feedback_preferences(preferences)


def test_all_six_dimensions_use_explicit_evidence_and_unknown_stays_unknown():
    cases = [
        ("salary", preference("salary", category="BAD_SALARY")),
        ("location", preference("location", category="WRONG_LOCATION")),
        ("technology", preference("technology", category="WRONG_TECHNOLOGY")),
        ("seniority", preference("seniority", category="TOO_SENIOR",
                                 seniority_level="SENIOR")),
        ("company", preference("company", category="BAD_COMPANY",
                               company_id="company-a")),
        ("overall", preference("overall", category="GOOD_MATCH",
                               job_id="job-aligned")),
    ]
    for dimension, item in cases:
        aligned = feedback_contribution_rows(ALIGNED_JOB, PROFILE, [item])
        mismatch = feedback_contribution_rows(MISMATCH_JOB, PROFILE, [item])
        unknown = feedback_contribution_rows(UNKNOWN_JOB, PROFILE, [item])
        row = _row(aligned, dimension)
        assert row["weight"] == FEEDBACK_PREFERENCE_INCREASE_WEIGHT
        assert row["raw_score"] is not None, dimension
        assert row["provenance"]["source"] != "UNKNOWN"
        assert "hard filters or eligibility" in row["explanation"]
        mismatch_row = _row(mismatch, dimension)
        # Company and overall feedback bind to exact identities; another
        # employer/job remains explicitly UNKNOWN instead of a negative claim.
        if dimension in {"company", "overall", "seniority"}:
            assert mismatch_row["raw_score"] is None
            assert mismatch_row["provenance"] == {"source": "UNKNOWN"}
        else:
            assert mismatch_row["raw_score"] == 0.0
        unknown_row = _row(unknown, dimension)
        assert unknown_row["raw_score"] is None
        assert unknown_row["weighted_contribution"] is None
        assert unknown_row["provenance"] == {"source": "UNKNOWN"}

    salary_row = _row(feedback_contribution_rows(ALIGNED_JOB, PROFILE, [cases[0][1]]), "salary")
    assert salary_row["raw_score"] == 100.0
    assert "90000" not in str(salary_row) and "110000" not in str(salary_row)
    seniority_row = _row(feedback_contribution_rows(ALIGNED_JOB, PROFILE, [cases[3][1]]), "seniority")
    assert seniority_row["raw_score"] == 20.0
    assert "SENIOR" in seniority_row["explanation"]
    company_row = _row(feedback_contribution_rows(ALIGNED_JOB, PROFILE, [cases[4][1]]), "company")
    assert company_row["raw_score"] == 20.0
    overall_row = _row(feedback_contribution_rows(ALIGNED_JOB, PROFILE, [cases[5][1]]), "overall")
    assert overall_row["raw_score"] == 100.0


def test_direction_changes_weight_only_and_inputs_are_not_mutated():
    job = deepcopy(ALIGNED_JOB)
    profile = deepcopy(PROFILE)
    before = deepcopy((job, profile))
    increased = feedback_contribution_rows(
        job, profile, [preference("salary", "INCREASE", category="BAD_SALARY")],
    )[0]
    decreased = feedback_contribution_rows(
        job, profile, [preference("salary", "DECREASE", category="BAD_SALARY")],
    )[0]

    assert increased["weight"] == FEEDBACK_PREFERENCE_INCREASE_WEIGHT == 15.0
    assert decreased["weight"] == FEEDBACK_PREFERENCE_DECREASE_WEIGHT == 5.0
    assert increased["raw_score"] == decreased["raw_score"] == 100.0
    assert increased["provenance"] == decreased["provenance"]
    assert (job, profile) == before
    assert profile == PROFILE
    assert job == ALIGNED_JOB


def test_engine_scoring_is_deterministic_explainable_and_keeps_hard_gate():
    preferences = [
        preference("salary", category="BAD_SALARY"),
        preference("location", category="WRONG_LOCATION"),
        preference("technology", category="WRONG_TECHNOLOGY"),
        preference("seniority", category="TOO_SENIOR", seniority_level="SENIOR"),
        preference("company", category="BAD_COMPANY", company_id="company-a"),
        preference("overall", category="GOOD_MATCH", job_id="job-aligned"),
    ]
    baseline = score_job_match(ALIGNED_JOB, PROFILE)
    first = score_job_match(ALIGNED_JOB, PROFILE, feedback_preferences=preferences)
    second = score_job_match(ALIGNED_JOB, PROFILE, feedback_preferences=list(reversed(preferences)))

    assert first == second
    assert first["score"] != baseline["score"]
    dimensions = {row["dimension"]: row for row in first["breakdown"]["dimensions"]}
    for dimension in ("company", "location", "overall", "salary", "seniority", "technology"):
        name = f"feedback_preference_{dimension}"
        assert name in dimensions
        assert dimensions[name]["status"] == "KNOWN"
        assert name in first["known_dimensions"]
    assert baseline["breakdown"]["dimensions"] == score_job_match(
        ALIGNED_JOB, PROFILE, feedback_preferences=[],
    )["breakdown"]["dimensions"]

    unknown = score_job_match(UNKNOWN_JOB, PROFILE, feedback_preferences=preferences)
    unknown_dims = {row["dimension"]: row for row in unknown["breakdown"]["dimensions"]}
    for dimension in ("company", "location", "overall", "salary", "seniority", "technology"):
        assert unknown_dims[f"feedback_preference_{dimension}"]["status"] == "UNKNOWN"
        assert unknown_dims[f"feedback_preference_{dimension}"]["raw_score"] is None
    assert unknown["score"] == score_job_match(UNKNOWN_JOB, PROFILE)["score"]

    hard_gate_job = deepcopy(ALIGNED_JOB)
    hard_gate_job["description"] = "Legacy cobol on-call 24/7."
    hard_gate_profile = {**deepcopy(PROFILE), "preferences": {
        **PROFILE["preferences"], "negative_keywords": ["legacy cobol"],
    }}
    gated = score_job_match(
        hard_gate_job, hard_gate_profile, feedback_preferences=preferences,
    )
    assert gated["score"] == 0.0
    assert gated["negative_signals_triggered"]

    batch = batch_score_job_matches(
        [MISMATCH_JOB, ALIGNED_JOB, UNKNOWN_JOB], PROFILE,
        feedback_preferences=preferences,
    )
    assert batch == sorted(
        batch,
        key=lambda row: (
            row["score"] is None,
            -(row["score"] if row["score"] is not None else 0.0),
            row["job_id"],
        ),
    )
    assert {row["job_id"]: row["score"] for row in batch} == {
        job["id"]: score_job_match(
            job, PROFILE, feedback_preferences=preferences,
        )["score"]
        for job in (ALIGNED_JOB, MISMATCH_JOB, UNKNOWN_JOB)
    }
    assert {row["job_id"] for row in batch} == {
        "job-aligned", "job-mismatch", "job-unknown",
    }


def test_saved_search_scoring_adds_feedback_contributions_and_preserves_legacy():
    criteria = {
        "role_scoring_profile": {
            "id": "systems-profile", "version": "v1", "schema_version": 1,
            "role_family": "Systems",
            "weights": {"skills": 40, "salary": 20, "work_arrangement": 20,
                        "remote_location": 20},
            "thresholds": {},
        },
    }
    criteria_before = deepcopy(criteria)
    profile_before = deepcopy(PROFILE)
    legacy = {"score": 100.0}

    baseline = compose_selected_search_match(
        ALIGNED_JOB, legacy, criteria, candidate_profile=PROFILE,
    )
    salary = preference("salary", category="BAD_SALARY")
    aligned = compose_selected_search_match(
        ALIGNED_JOB, legacy, criteria, candidate_profile=PROFILE,
        feedback_preferences=[salary],
    )
    mismatch = compose_selected_search_match(
        MISMATCH_JOB, legacy, criteria, candidate_profile=PROFILE,
        feedback_preferences=[salary],
    )
    unknown = compose_selected_search_match(
        UNKNOWN_JOB, legacy, criteria, candidate_profile=PROFILE,
        feedback_preferences=[salary],
    )

    assert compose_selected_search_match(
        ALIGNED_JOB, legacy, criteria, candidate_profile=PROFILE,
        feedback_preferences=[],
    ) == baseline
    assert aligned["score"] == 100.0
    baseline_mismatch = compose_selected_search_match(
        MISMATCH_JOB, legacy, criteria, candidate_profile=PROFILE,
    )
    assert baseline_mismatch["score"] > 0
    assert mismatch["score"] < baseline_mismatch["score"]
    mismatch_rows = {row["dimension"]: row for row in mismatch["scoring_contributions"]}
    assert mismatch_rows["feedback_preference_salary"]["raw_score"] == 0.0
    assert mismatch_rows["feedback_preference_salary"]["weighted_contribution"] == 0.0
    assert round(sum(row["weighted_contribution"] for row in mismatch["scoring_contributions"]
                     if row["raw_score"] is not None), 2) == mismatch["score"]

    unknown_rows = {row["dimension"]: row for row in unknown["scoring_contributions"]}
    assert unknown_rows["feedback_preference_salary"]["raw_score"] is None
    assert unknown_rows["feedback_preference_salary"]["weighted_contribution"] is None
    baseline_unknown = compose_selected_search_match(
        UNKNOWN_JOB, legacy, criteria, candidate_profile=PROFILE,
    )
    assert unknown["score"] == baseline_unknown["score"]
    assert criteria == criteria_before
    assert PROFILE == profile_before

    legacy_default = compose_selected_search_match(
        ALIGNED_JOB, {"score": 80.0}, {"job_filters": {"remote_type": "REMOTE"}},
        candidate_profile=PROFILE, feedback_preferences=[salary],
    )
    assert {row["dimension"] for row in legacy_default["scoring_contributions"]} == {
        "skills", "feedback_preference_salary",
    }
    assert legacy_default["score"] == 82.61
    no_profile_mismatch = compose_selected_search_match(
        MISMATCH_JOB, {"score": 80.0}, {"job_filters": {"remote_type": "REMOTE"}},
        candidate_profile=PROFILE, feedback_preferences=[salary],
    )
    assert no_profile_mismatch["score"] < 80.0


def test_ordinary_receipt_round_trips_unknowns_and_rejects_tampering():
    salary = preference("salary", "INCREASE", category="BAD_SALARY")
    score, components = apply_feedback_preferences_to_ordinary_score(
        ALIGNED_JOB, PROFILE, 80.0, {"method": "weighted-skill-evidence-coverage"},
        [salary],
    )
    assert score == 82.61
    receipt = components["feedback_preference_score"]
    assert receipt["scope"] == "ordinary"
    assert validate_feedback_receipt(80.0, receipt) == score
    assert receipt["contributions"][0]["direction"] == "INCREASE"
    assert receipt["contributions"][0]["weight"] == 15.0

    mismatch_score, mismatch_components = apply_feedback_preferences_to_ordinary_score(
        MISMATCH_JOB, PROFILE, 80.0, {}, [salary],
    )
    assert mismatch_score < 80.0
    mismatch_receipt = mismatch_components["feedback_preference_score"]
    assert validate_feedback_receipt(80.0, mismatch_receipt) == mismatch_score

    unknown_score, unknown_components = apply_feedback_preferences_to_ordinary_score(
        UNKNOWN_JOB, PROFILE, 80.0, {}, [salary],
    )
    assert unknown_score == 80.0
    unknown_receipt = unknown_components["feedback_preference_score"]
    assert unknown_receipt["contributions"][0]["raw_score"] is None
    assert validate_feedback_receipt(80.0, unknown_receipt) == 80.0

    untouched_score, untouched_components = apply_feedback_preferences_to_ordinary_score(
        UNKNOWN_JOB, PROFILE, 80.0, {"keep": True}, [],
    )
    assert untouched_score == 80.0
    assert untouched_components == {"keep": True}
    assert "feedback_preference_score" not in untouched_components

    tampered = deepcopy(mismatch_receipt)
    tampered["contributions"][0]["delta_points"] += 1
    with pytest.raises(ValueError):
        validate_feedback_receipt(80.0, tampered)
    with pytest.raises(ValueError):
        validate_feedback_receipt(80.0, {**mismatch_receipt, "scope": "selected_search"})

    with pytest.raises(ValueError):
        feedback_contribution_rows(ALIGNED_JOB, PROFILE, "invalid")
    with pytest.raises(ValueError):
        apply_feedback_preferences_to_ordinary_score(
            ALIGNED_JOB, PROFILE, 101.0, {}, [salary],
        )
