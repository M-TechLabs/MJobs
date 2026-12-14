"""Read-only projection of the saved match score and profile attribution."""

from collections.abc import Mapping
from math import isfinite
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.discovery.matching import build_explanation
from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.selected_search_scoring import compose_selected_search_match
from services.matching.scoring_profiles import resolve_role_scoring_profile


_PROFILE_KEY = "role_scoring_profile"
_PROFILE_FIELDS = {"id", "version", "schema_version", "role_family", "weights", "thresholds"}


def _error(status_code: int, code: str):
    raise HTTPException(status_code=status_code, detail={"code": code})


def _detected_skill_set(values: Any) -> set[str] | None:
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        return None
    detected = set(values)
    return detected if len(detected) == len(values) else None


def _requirements_by_skill(rows: Any) -> dict[str, dict] | None:
    if not isinstance(rows, list):
        return None
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        label = row.get("skill")
        if not isinstance(label, str) or not label.strip():
            return None
        key = canonical_skill_id(label) or label.strip().casefold()
        if key in result:
            return None
        # Keep the complete row as the value so any changed evidence still fails closed.
        result[key] = row
    return result


def _number(value: Any, *, nullable=False) -> bool:
    if nullable and value is None:
        return True
    return type(value) in (int, float) and isfinite(value) and 0 <= value <= 100


def _current_resolution(criteria: Any):
    if not isinstance(criteria, dict):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    if _PROFILE_KEY not in criteria or criteria[_PROFILE_KEY] is None:
        return resolve_role_scoring_profile(None, {})

    profile = criteria[_PROFILE_KEY]
    if not isinstance(profile, dict) or set(profile) != _PROFILE_FIELDS:
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    try:
        return resolve_role_scoring_profile(
            profile.get("role_family"), {profile.get("role_family"): profile},
        )
    except (TypeError, ValueError):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")


def _stored_contributions(components: Any, resolution) -> list[dict]:
    if not isinstance(components, dict):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    contributions = components.get("scoring_contributions", [])
    if not isinstance(contributions, list):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

    result = []
    seen = set()
    for contribution in contributions:
        if not isinstance(contribution, dict):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        dimension = contribution.get("dimension")
        weight = contribution.get("weight")
        raw_score = contribution.get("raw_score")
        weighted = contribution.get("weighted_contribution")
        explanation = contribution.get("explanation")
        provenance = contribution.get("provenance")
        if (not isinstance(dimension, str) or not dimension.strip() or len(dimension) > 100
                or dimension in seen or not _number(weight)
                or not _number(raw_score, nullable=True) or not _number(weighted, nullable=True)
                or (raw_score is None) != (weighted is None)
                or not isinstance(explanation, str) or not explanation.strip()
                or not isinstance(provenance, dict)
                or set(provenance) - {"source", "evidence_ref"}):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        source = provenance.get("source")
        evidence_ref = provenance.get("evidence_ref")
        if (not isinstance(source, str) or not source.strip() or len(source) > 128
                or (evidence_ref is not None and
                    (not isinstance(evidence_ref, str) or not evidence_ref.strip()
                     or len(evidence_ref) > 2000))):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        row = {
            "dimension": dimension,
            "weight": weight,
            "raw_score": raw_score,
            "weighted_contribution": weighted,
            "explanation": explanation,
            "provenance": {"source": source.strip()},
        }
        if evidence_ref is not None:
            row["provenance"]["evidence_ref"] = evidence_ref.strip()
        result.append(row)
        seen.add(dimension)

    profile = resolution.profile
    if profile is None:
        # Legacy writers may name their own source for the skills baseline.
        # UNKNOWN cannot substantiate a scored contribution.
        if result and (
            len(result) != 1
            or result[0]["dimension"] != "skills"
            or result[0]["weight"] != 100
            or result[0]["raw_score"] is None
            or result[0]["provenance"]["source"].casefold() == "unknown"
        ):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        return result

    expected_weights = dict(profile["weights"])
    expected_weights.setdefault("skills", 100.0)
    for dimension, weight in sorted(expected_weights.items()):
        if weight == 0 or dimension in seen:
            continue
        result.append({
            "dimension": dimension,
            "weight": weight,
            "raw_score": None,
            "weighted_contribution": None,
            "explanation": (
                f"{dimension} is UNKNOWN because the stored match has no contribution for this dimension."
            ),
            "provenance": {"source": "UNKNOWN"},
        })
    result.sort(key=lambda row: row["dimension"])
    return result


def _validate_contribution_score(score: float, contributions: list[dict], resolution) -> None:
    """Fail closed when persisted explanations cannot reproduce the saved score."""
    profile = resolution.profile
    expected_weights = None
    thresholds = {}
    if profile is not None:
        expected_weights = dict(profile["weights"])
        expected_weights.setdefault("skills", 100.0)
        thresholds = dict(profile["thresholds"])

    weighted_points = 0.0
    active_weight = 0.0
    for row in contributions:
        dimension = row["dimension"]
        weight = row["weight"]
        raw_score = row["raw_score"]
        if expected_weights is not None and (
            dimension not in expected_weights or weight != expected_weights[dimension]
        ):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if raw_score is None:
            continue
        active_weight += weight
        effective_score = 0.0 if raw_score < thresholds.get(dimension, 0.0) else raw_score
        # Contributions are normalized against the final active-weight denominator;
        # calculate those values after the total is known below.
        weighted_points += weight * effective_score

    if not active_weight:
        # An all-UNKNOWN configured profile intentionally preserves the legacy score.
        return

    for row in contributions:
        raw_score = row["raw_score"]
        if raw_score is None:
            continue
        effective_score = (
            0.0 if raw_score < thresholds.get(row["dimension"], 0.0) else raw_score
        )
        expected_contribution = round(row["weight"] * effective_score / active_weight, 2)
        if row["weighted_contribution"] != expected_contribution:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

    recomposed_score = round(weighted_points / active_weight, 2)
    if score != recomposed_score:
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")


def _has_confirmed_zero_denominator_coverage(
    match: Mapping[str, Any], job: Mapping[str, Any], profile: Mapping[str, Any],
) -> bool:
    """Require both persisted zero coverage and a current evidence recomputation."""
    if (not isinstance(match, Mapping) or not isinstance(job, Mapping)
            or not isinstance(profile, Mapping) or match.get("score", object()) is not None):
        return False
    components = match.get("components")
    coverage = (
        components.get("skill_evidence_coverage")
        if isinstance(components, Mapping) else None
    )
    possible_weight = coverage.get("possible_weight") if isinstance(coverage, Mapping) else None
    covered_weight = coverage.get("covered_weight") if isinstance(coverage, Mapping) else None
    if not (
        isinstance(components, Mapping)
        and components.get("detected") == []
        and components.get("requirements") == []
        and isinstance(coverage, Mapping)
        and type(possible_weight) in (int, float) and possible_weight == 0
        and type(covered_weight) in (int, float) and covered_weight == 0
        and coverage.get("percentage", object()) is None
    ):
        return False
    try:
        from services.discovery.matching import build_explanation

        current = build_explanation(job, profile)
    except (AttributeError, TypeError, ValueError):
        return False
    current_components = current.get("components") if isinstance(current, Mapping) else None
    current_coverage = (
        current_components.get("skill_evidence_coverage")
        if isinstance(current_components, Mapping) else None
    )
    stored_matched = components.get("matched")
    stored_missing = match.get("missing")
    current_matched = current_components.get("matched") if isinstance(current_components, Mapping) else None
    current_missing = current.get("missing") if isinstance(current, Mapping) else None
    return bool(
        isinstance(current_coverage, Mapping)
        and current.get("score") is None
        and isinstance(stored_matched, list)
        and isinstance(stored_missing, list)
        and isinstance(current_matched, list)
        and isinstance(current_missing, list)
        and stored_matched == current_matched == []
        and stored_missing == current_missing == []
        and current_components.get("detected") == []
        and current_components.get("requirements") == []
        and type(current_coverage.get("possible_weight")) in (int, float)
        and current_coverage.get("possible_weight") == 0
        and type(current_coverage.get("covered_weight")) in (int, float)
        and current_coverage.get("covered_weight") == 0
        and current_coverage.get("percentage", object()) is None
    )


def _validate_current_evidence(job: Any, profile: dict, criteria: Any, match: Any) -> None:
    """Reject saved component reasons that no longer describe current source evidence."""
    stored = match["components"].get("scoring_contributions", [])
    stored_by_dimension = {row["dimension"]: row for row in stored}
    try:
        skill_evidence = build_explanation(job, profile)
        current_components = skill_evidence["components"]
        if match["missing"] != skill_evidence["missing"]:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        saved_detected = match["components"].get("detected")
        if saved_detected is not None:
            saved_set = _detected_skill_set(saved_detected)
            current_set = _detected_skill_set(current_components["detected"])
            if saved_set is None or saved_set != current_set:
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        saved_requirements = match["components"].get("requirements")
        if saved_requirements is not None:
            saved_by_skill = _requirements_by_skill(saved_requirements)
            current_by_skill = _requirements_by_skill(current_components["requirements"])
            if saved_by_skill is None or saved_by_skill != current_by_skill:
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        current = compose_selected_search_match(
            job,
            {"score": skill_evidence["score"]},
            criteria,
            candidate_profile=profile,
        )
    except (AttributeError, TypeError, ValueError):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

    current_by_dimension = {
        row["dimension"]: row for row in current["scoring_contributions"]
    }
    # The scorer includes the skills fallback when every signal is unknown.
    # Disabled dimensions never produce reasons, even when they add zero points.
    if (match["score"] != current["score"]
            or stored_by_dimension.keys() - current_by_dimension.keys()):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    fields = ("weight", "raw_score", "weighted_contribution", "explanation", "provenance")
    for dimension, expected in current_by_dimension.items():
        saved = stored_by_dimension.get(dimension)
        if saved is None:
            if expected["raw_score"] is not None:
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            continue
        if any(saved.get(field) != expected.get(field) for field in fields):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")


def create_matching_explanations_router(store) -> APIRouter:
    """Build a read-only API for inspecting persisted match explanations."""
    router = APIRouter()

    @router.get(
        "/profiles/{profile_id}/search-profiles/{search_profile_id}/jobs/{job_id}/match-explanation"
    )
    def read_match_explanation(profile_id: str, search_profile_id: str, job_id: str):
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            _error(404, "MATCH_EXPLANATION_PROFILE_NOT_FOUND")

        with store.engine.connect() as connection:
            search = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == search_profile_id,
                m.search_profiles.c.profile_id == profile_id,
            )).mappings().one_or_none()
            if search is None:
                _error(404, "MATCH_EXPLANATION_SEARCH_NOT_FOUND")

            job = connection.execute(select(m.jobs).where(
                m.jobs.c.id == job_id,
            )).mappings().one_or_none()
            if job is None:
                _error(404, "MATCH_EXPLANATION_JOB_NOT_FOUND")

            match = connection.execute(select(m.matches).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == profile_id,
                m.matches.c.profile_version == profile["version"],
            )).mappings().one_or_none()
            if match is None:
                older_match = connection.execute(select(m.matches.c.id).where(
                    m.matches.c.job_id == job_id,
                    m.matches.c.profile_id == profile_id,
                ).limit(1)).first()
                if older_match is not None:
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
                _error(404, "MATCH_EXPLANATION_MATCH_NOT_FOUND")

        if match["profile_version"] != profile["version"]:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if match["score"] is None:
            if _has_confirmed_zero_denominator_coverage(match, job, profile):
                return {
                    "profile_id": profile_id,
                    "search_profile_id": search_profile_id,
                    "job_id": job_id,
                    "state": "UNAVAILABLE",
                    "reason": "SKILL_COVERAGE_UNAVAILABLE",
                }
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if not _number(match["score"]):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

        resolution = _current_resolution(search["criteria"])
        components = match["components"]
        if not isinstance(components, dict):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        saved_profile = components.get("scoring_profile")
        if saved_profile is not None and not isinstance(saved_profile, dict):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if resolution.profile is None:
            if saved_profile is not None and saved_profile.get("selection") != "LEGACY_DEFAULT":
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            scoring_profile = None
            resolution_label = "LEGACY_DEFAULT"
        else:
            selected = resolution.explanation
            if (not isinstance(saved_profile, dict)
                    or saved_profile.get("profile_id") != selected["profile_id"]
                    or saved_profile.get("profile_version") != selected["profile_version"]
                    or saved_profile.get("selected_role_family") != selected["selected_role_family"]
                    or saved_profile.get("selection") != selected["selection"]):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            scoring_profile = {
                "id": resolution.profile["id"],
                "version": resolution.profile["version"],
                "role_family": resolution.profile["role_family"],
            }
            resolution_label = "CURRENT"

        contributions = _stored_contributions(components, resolution)
        if resolution.profile is None:
            if not contributions:
                contributions = [{
                    "dimension": "skills",
                    "weight": 100.0,
                    "raw_score": match["score"],
                    "weighted_contribution": match["score"],
                    "explanation": (
                        "The saved deterministic match score is preserved because no scoring profile was selected."
                    ),
                    "provenance": {"source": "LEGACY_MATCH_BASELINE"},
                }]
        else:
            _validate_current_evidence(job, profile, search["criteria"], match)
        _validate_contribution_score(match["score"], contributions, resolution)
        return {
            "profile_id": profile_id,
            "search_profile_id": search_profile_id,
            "job_id": job_id,
            "score": match["score"],
            "resolution": resolution_label,
            "profile_resolution": resolution.explanation,
            "scoring_profile": scoring_profile,
            "scoring_contributions": contributions,
        }

    return router
