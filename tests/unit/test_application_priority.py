"""Application priority is an explainable advisory separate from match fit."""

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from services.discovery.application_priority import explain_application_priority


NOW = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)


def _known_signals():
    return {
        "match_score": 80,
        "posted_at": "2026-10-08T12:00:00Z",
        "salary_status": "ALIGNS",
        "company_preference": "NEUTRAL",
        "direct_employer_availability": "STAFFING_AGENCY",
        "application_complexity": "MEDIUM",
        "source_freshness_at": "2026-10-07T12:00:00Z",
        "expires_at": "2026-10-11T12:00:00Z",
    }


def test_known_signals_show_unprovided_factor_weights_in_coverage():
    signals = _known_signals()

    result = explain_application_priority(signals, now=NOW)

    assert result["priority_score"] == 81.5
    assert result["priority_band"] == "HIGH"
    assert result["coverage_percent"] == 90.91
    assert {"update_age", "application_route_state"}.issubset(result["unknowns"])
    contributions = {row["key"]: row["contribution"] for row in result["factors"]}
    assert contributions == {
        "match": 20,
        "posting_age": 15,
        "salary": 15,
        "company_preference": 6,
        "direct_employer_availability": 7.5,
        "application_complexity": 6,
        "source_freshness": 8,
        "expiration_risk": 4,
        "update_age": None,
        "application_route_state": None,
    }
    assert all(row["explanation"] and row["source"] for row in result["factors"])
    assert explain_application_priority(signals, now=NOW) == result


@pytest.mark.parametrize(("optional_signals", "expected_score"), [
    ({"work_arrangement_status": "ALIGNS"}, 83.18),
    ({"work_arrangement_status": "ALIGNS", "seniority_status": "TOO_SENIOR",
      "seniority_level": "SENIOR"}, 77.92),
])
def test_optional_factor_coverage_includes_all_enabled_weights(
        optional_signals, expected_score):
    signals = {**_known_signals(), **optional_signals}
    before = deepcopy(signals)

    result = explain_application_priority(signals, now=NOW)

    expected_coverage = 91.67 if "seniority_status" not in optional_signals else 92.31
    assert result["coverage_percent"] == expected_coverage
    assert {"update_age", "application_route_state"}.issubset(result["unknowns"])
    assert result["priority_score"] == expected_score
    assert result["unknowns"] == ["update_age", "application_route_state"]
    assert signals == before
    known_factors = [row for row in result["factors"] if row["status"] == "KNOWN"]
    unknown_factors = [row for row in result["factors"] if row["status"] == "UNKNOWN"]
    assert all("relative weight" in row["explanation"] for row in known_factors)
    assert all("is unknown" in row["explanation"] for row in unknown_factors)
    assert all("% weight" not in row["explanation"] for row in result["factors"])


@pytest.mark.parametrize(("direction", "expected_score"), [
    ("INCREASE", 82.38), ("DECREASE", 80.53),
])
def test_reviewed_weights_recompute_coverage_for_unprovided_factors(direction, expected_score):
    preferences = [{
        "id": "salary-review", "dimension": "salary", "direction": direction,
        "created_at": "2026-10-09T11:00:00Z",
    }]
    before = deepcopy(preferences)

    result = explain_application_priority(
        _known_signals(), now=NOW, applied_preferences=preferences,
    )

    assert result["coverage_percent"] == (91.3 if direction == "INCREASE" else 90.48)
    assert {"update_age", "application_route_state"}.issubset(result["unknowns"])
    assert result["priority_score"] == expected_score
    assert result["unknowns"] == ["update_age", "application_route_state"]
    assert preferences == before
    assert result["advisory"] is True
    assert result["affects_match_score"] is False


@pytest.mark.parametrize(("signals", "expected_coverage", "expected_score", "unknowns"), [
    ({"work_arrangement_status": None}, 83.33, 81.5,
     ["update_age", "application_route_state", "work_arrangement"]),
    ({"work_arrangement_status": "ALIGNS", "seniority_status": "TOO_SENIOR",
      "seniority_level": "SENIOR", "expires_at": None},
     88.46, 77.83,
     ["update_age", "application_route_state", "expiration_risk"]),
])
def test_optional_factor_coverage_keeps_missing_evidence_visible(
        signals, expected_coverage, expected_score, unknowns):
    result = explain_application_priority({**_known_signals(), **signals}, now=NOW)

    assert result["coverage_percent"] == expected_coverage
    assert result["priority_score"] == expected_score
    assert result["unknowns"] == unknowns


@pytest.mark.parametrize(("direction", "expected_coverage"), [
    ("INCREASE", 73.91), ("DECREASE", 80.95),
])
def test_unknown_reviewed_factor_weight_is_included_in_possible_coverage(
        direction, expected_coverage):
    result = explain_application_priority(
        {**_known_signals(), "salary_status": None}, now=NOW,
        applied_preferences=[{
            "id": "salary-review", "dimension": "salary", "direction": direction,
            "created_at": "2026-10-09T11:00:00Z",
        }],
    )

    assert result["coverage_percent"] == expected_coverage
    assert result["priority_score"] == 78.24
    assert result["unknowns"] == ["update_age", "application_route_state", "salary"]


def test_explicit_feedback_preferences_adjust_only_advisory_priority_weights():
    signals = {"match_score": 20, "salary_status": "ALIGNS"}
    before = explain_application_priority(signals, now=NOW)
    after = explain_application_priority(signals, now=NOW, applied_preferences=[{
        "id": "review-1", "dimension": "salary", "direction": "INCREASE",
        "created_at": "2026-10-09T11:00:00Z",
    }])

    before_salary = next(row for row in before["factors"] if row["key"] == "salary")
    after_salary = next(row for row in after["factors"] if row["key"] == "salary")
    assert before["priority_score"] == 50.0
    assert after["priority_score"] == pytest.approx(55.56)
    assert after_salary["contribution"] == 20.0
    assert "user-reviewed" in after_salary["explanation"].lower()
    assert after["advisory"] is True
    assert after["affects_match_score"] is False


def test_feedback_location_preference_uses_explicit_work_arrangement_evidence_only():
    result = explain_application_priority(
        {"match_score": 80, "work_arrangement_status": "NO_DIRECT_MATCH"},
        now=NOW,
        applied_preferences=[{
            "id": "location-1", "dimension": "location", "direction": "DECREASE",
            "created_at": "2026-10-09T11:00:00Z",
        }],
    )
    factor = next(row for row in result["factors"] if row["key"] == "work_arrangement")
    assert factor["status"] == "KNOWN"
    assert factor["contribution"] == 1.0
    assert "user-reviewed" in factor["explanation"].lower()


def test_seniority_preference_uses_only_an_exact_explicit_level_marked_too_senior():
    unreviewed = explain_application_priority({"match_score": 80}, now=NOW)
    assert "seniority" not in {row["key"] for row in unreviewed["factors"]}

    result = explain_application_priority(
        {"match_score": 80, "seniority_status": "TOO_SENIOR", "seniority_level": "SENIOR"},
        now=NOW,
        applied_preferences=[{
            "id": "seniority-1", "dimension": "seniority", "direction": "INCREASE",
            "created_at": "2026-10-09T11:00:00Z",
        }],
    )

    factor = next(row for row in result["factors"] if row["key"] == "seniority")
    assert factor["status"] == "KNOWN"
    assert factor["score"] == 20
    assert factor["contribution"] == 3
    assert "user-reviewed" in factor["explanation"].lower()
    assert "too senior" in factor["explanation"].lower()
    assert "SENIOR" in factor["explanation"]
    assert result["priority_score"] == pytest.approx(57.5)
    assert result["affects_match_score"] is False


def test_missing_or_unusable_signals_stay_unknown_and_reduce_coverage():
    result = explain_application_priority({
        "match_score": 80,
        "posted_at": "not-a-date",
        "salary_status": "UNKNOWN",
        "company_preference": None,
        "direct_employer_availability": "UNVERIFIED",
        "application_complexity": "EXTREME",
        "source_freshness_at": None,
        "expires_at": None,
    }, now=NOW)

    dimensions = {row["key"]: row for row in result["factors"]}
    assert dimensions["match"]["status"] == "KNOWN"
    assert dimensions["match"]["contribution"] == 20
    for name in (
        "posting_age", "salary", "company_preference",
        "direct_employer_availability", "application_complexity",
        "source_freshness", "expiration_risk",
    ):
        assert dimensions[name]["status"] == "UNKNOWN"
        assert dimensions[name]["contribution"] is None
    assert result["coverage_percent"] == 22.73
    assert result["priority_score"] == 80
    assert set(result["unknowns"]) == set(dimensions) - {"match"}


def test_old_posting_and_expiration_signals_lower_priority_without_excluding_job():
    result = explain_application_priority({
        "posted_at": "2026-08-25T12:00:00Z",
        "source_freshness_at": "2026-08-25T12:00:00Z",
        "expires_at": "2026-10-08T12:00:00Z",
    }, now=NOW)

    dimensions = {row["key"]: row for row in result["factors"]}
    assert dimensions["posting_age"]["status"] == "KNOWN"
    assert dimensions["posting_age"]["contribution"] == 3
    assert dimensions["source_freshness"]["contribution"] == 2
    assert dimensions["expiration_risk"]["contribution"] == 0
    assert result["priority_band"] == "LOW"
    assert result["priority_score"] == pytest.approx(16.67)
    assert result["advisory"] is True
    assert result["affects_match_score"] is False
    assert not any(key in result for key in (
        "eligible", "eligibility", "reject", "rejected", "submit", "submission",
    ))


def test_agency_and_nonmatching_salary_remain_advisory_priority_factors():
    result = explain_application_priority({
        "salary_status": "NO_DIRECT_MATCH",
        "direct_employer_availability": "STAFFING_AGENCY",
    }, now=NOW)

    dimensions = {row["key"]: row for row in result["factors"]}
    assert dimensions["salary"]["status"] == "KNOWN"
    assert dimensions["salary"]["contribution"] == 3
    assert dimensions["direct_employer_availability"]["contribution"] == 7.5
    assert result["advisory"] is True
    assert "eligible" not in result
    assert "reject" not in result


@pytest.mark.parametrize("signals", [
    {},
    {"match_score": True},
    {"match_score": 101},
    {"match_score": float("nan")},
])
def test_no_valid_signals_yields_unknown_priority_not_a_default_score(signals):
    result = explain_application_priority(signals, now=NOW)

    assert result["priority_score"] is None
    assert result["priority_band"] == "UNKNOWN"
    assert result["coverage_percent"] == 0
    assert all(row["status"] == "UNKNOWN" for row in result["factors"])


def test_future_or_timezone_ambiguous_dates_do_not_create_recency_or_expiry_scores():
    result = explain_application_priority({
        "posted_at": "2026-10-10T12:00:00Z",
        "source_freshness_at": "2026-10-09T13:00:00+01:00",
        "expires_at": "2026-10-10T12:00:00",
    }, now=NOW)

    factors = {row["key"]: row for row in result["factors"]}
    assert factors["posting_age"]["status"] == "UNKNOWN"
    assert factors["source_freshness"]["status"] == "KNOWN"
    assert factors["expiration_risk"]["status"] == "UNKNOWN"
    assert set(result["unknowns"]) == {"match", "salary", "company_preference",
                                       "direct_employer_availability", "application_complexity",
                                       "posting_age", "expiration_risk", "update_age",
                                       "application_route_state"}
