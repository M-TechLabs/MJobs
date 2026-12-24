"""Read-only projection of the saved match score and profile attribution."""

from collections.abc import Mapping
from math import isfinite
import re
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.discovery.matching import (
    LEGACY_SCORING_METHOD_VERSION,
    PREFERRED_DENIAL_POINTS,
    PREFERRED_DENIAL_TOTAL_CAP,
    SCORING_METHOD_VERSION,
    apply_preferred_denial_penalty,
    build_explanation,
)
from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.feedback_scoring import (
    apply_feedback_preferences_to_ordinary_score,
    is_feedback_scoring_dimension,
    valid_feedback_scoring_weight,
    validate_feedback_receipt,
)
from services.matching.selected_search_scoring import compose_selected_search_match
from services.matching.scoring_profiles import resolve_role_scoring_profile
from services.matching.user_match_feedback import list_feedback_preferences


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
    if type(value) not in (int, float) or not 0 <= value <= 100:
        return False
    try:
        return isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _scoring_method_receipt(components: Any) -> tuple[str, str, float]:
    if not isinstance(components, dict):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    version = components.get("scoring_method_version")
    if version is None:
        if any(key in components for key in (
            "scoring_method_scope", "score_before_preferred_denial",
            "preferred_skill_deductions", "preferred_skill_deduction_points",
        )):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        scope = "selected_search" if "scoring_contributions" in components else "ordinary"
        return LEGACY_SCORING_METHOD_VERSION, scope, 0.0
    if version != SCORING_METHOD_VERSION:
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    scope = components.get("scoring_method_scope")
    before = components.get("score_before_preferred_denial")
    deductions = components.get("preferred_skill_deductions")
    total = components.get("preferred_skill_deduction_points")
    method = components.get("method")
    if (not isinstance(scope, str) or scope not in {"ordinary", "selected_search"}
            or not _number(before, nullable=True)
            or not isinstance(deductions, list)
            or not isinstance(components.get("requirements"), list)
            or not isinstance(method, str) or method not in {
                "structured_required_skills", "weighted_skill_evidence_coverage",
                "description_skill_mentions",
            }
            or type(total) not in (int, float)
            or not 0 <= total <= PREFERRED_DENIAL_TOTAL_CAP
            or not isfinite(total)
            or (scope == "selected_search" and "scoring_contributions" not in components)
            or (scope == "ordinary" and (
                "scoring_contributions" in components or "scoring_profile" in components
            ))):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    seen = set()
    canonical_ids = []
    preferred_ids = {
        canonical_skill_id(row.get("skill"))
        for row in components["requirements"]
        if isinstance(row, dict) and row.get("strength") == "PREFERRED"
        and isinstance(row.get("skill"), str)
    }
    actual_total = 0.0
    applied_rows = []
    for row in deductions:
        if (not isinstance(row, dict)
                or not isinstance(row.get("canonical_id"), str)
                or not row["canonical_id"]
                or row["canonical_id"] not in preferred_ids
                or row["canonical_id"] in seen
                or not isinstance(row.get("skill"), str) or not row["skill"].strip()
                or row.get("evidence_reason") != "EXPLICIT_APPROVED_DENIAL"
                or row.get("requested_points") != PREFERRED_DENIAL_POINTS
                or type(row.get("applied_points")) not in (int, float)
                or not 0 <= row["applied_points"] <= PREFERRED_DENIAL_POINTS
                or not isfinite(row["applied_points"])):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        seen.add(row["canonical_id"])
        canonical_ids.append(row["canonical_id"])
        actual_total += row["applied_points"]
        applied_rows.append(row)
    if canonical_ids != sorted(canonical_ids) or round(actual_total, 2) != round(total, 2):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    if before is None:
        if total != 0 or deductions:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    else:
        remaining_cap = PREFERRED_DENIAL_TOTAL_CAP
        remaining_score = float(before)
        for row in applied_rows:
            expected = round(min(PREFERRED_DENIAL_POINTS, remaining_cap, remaining_score), 2)
            if row["applied_points"] != expected:
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            remaining_cap = round(remaining_cap - expected, 2)
            remaining_score = round(remaining_score - expected, 2)
    return version, scope, round(float(total), 2)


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


def _stored_contributions(components: Any, resolution, *, allow_feedback=False) -> list[dict]:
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
        skills_rows = []
        for row in result:
            if is_feedback_scoring_dimension(row["dimension"]):
                if not allow_feedback or not valid_feedback_scoring_weight(row["weight"]):
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
                continue
            skills_rows.append(row)
        if result and (
            len(skills_rows) != 1
            or skills_rows[0]["dimension"] != "skills"
            or skills_rows[0]["weight"] != 100
            or skills_rows[0]["raw_score"] is None
            or skills_rows[0]["provenance"]["source"].casefold() == "unknown"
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


def _validate_contribution_score(
    score: float, contributions: list[dict], resolution, *, deduction_points=0.0,
    allow_feedback=False, feedback_receipt=None, feedback_scope="ordinary",
) -> None:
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
        feedback_dimension = is_feedback_scoring_dimension(dimension)
        if expected_weights is not None and dimension not in expected_weights:
            if not (
                allow_feedback and feedback_dimension
                and valid_feedback_scoring_weight(weight)
            ):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        elif expected_weights is not None and weight != expected_weights[dimension]:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if feedback_dimension:
            if (not allow_feedback or not valid_feedback_scoring_weight(weight)
                    or (raw_score is not None
                        and float(raw_score) not in {0.0, 20.0, 100.0})):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        if raw_score is None:
            continue
        active_weight += weight
        threshold = 0.0 if feedback_dimension else thresholds.get(dimension, 0.0)
        effective_score = 0.0 if raw_score < threshold else raw_score
        # Contributions are normalized against the final active-weight denominator;
        # calculate those values after the total is known below.
        weighted_points += weight * effective_score

    if not active_weight:
        # An all-UNKNOWN configured profile intentionally preserves the legacy score.
        if deduction_points:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        return

    for row in contributions:
        raw_score = row["raw_score"]
        if raw_score is None:
            continue
        threshold = (
            0.0 if is_feedback_scoring_dimension(row["dimension"])
            else thresholds.get(row["dimension"], 0.0)
        )
        effective_score = 0.0 if raw_score < threshold else raw_score
        expected_contribution = round(row["weight"] * effective_score / active_weight, 2)
        if row["weighted_contribution"] != expected_contribution:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

    recomposed_score = round(weighted_points / active_weight, 2)
    if deduction_points:
        recomposed_score = round(max(0.0, recomposed_score - deduction_points), 2)
    if feedback_receipt is not None:
        try:
            recomposed_score = validate_feedback_receipt(
                recomposed_score, feedback_receipt, expected_scope=feedback_scope,
            )
        except (TypeError, ValueError):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    if score != recomposed_score:
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")


def _breakdown_contributions(components: Mapping[str, Any], contributions: list[dict],
                             *, method_version: str, method_scope: str) -> list[dict]:
    """Add signed feedback and preferred-denial adjustment rows to the breakdown.

    The returned rows reconcile to the final saved score: composition or
    baseline rows plus signed feedback adjustments and explicit preferred-skill
    denial rows instead of silently omitting deductions.
    """
    rows = [dict(row) for row in contributions]
    seen = {row["dimension"] for row in rows}
    if method_version == SCORING_METHOD_VERSION and method_scope == "ordinary":
        receipt = components.get("feedback_preference_score")
        if isinstance(receipt, Mapping):
            receipt_rows = receipt.get("contributions")
            if not isinstance(receipt_rows, list):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            for item in receipt_rows:
                if not isinstance(item, Mapping):
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
                dimension = item.get("dimension")
                if not is_feedback_scoring_dimension(dimension) or dimension in seen:
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
                raw_score = item.get("raw_score")
                adjustment = item.get("delta_points")
                rows.append({
                    "dimension": dimension,
                    "weight": float(item["weight"]),
                    "raw_score": None if raw_score is None else float(raw_score),
                    "weighted_contribution": (
                        None if adjustment is None else float(adjustment)
                    ),
                    "explanation": item["explanation"],
                    "provenance": dict(item["provenance"]),
                })
                seen.add(dimension)
    if method_version == SCORING_METHOD_VERSION:
        deductions = components.get("preferred_skill_deductions")
        if not isinstance(deductions, list):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        for item in deductions:
            if not isinstance(item, Mapping):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            applied = item.get("applied_points")
            if (type(applied) not in (int, float) or not isfinite(applied)
                    or not 0 <= applied <= PREFERRED_DENIAL_POINTS):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            canonical = item.get("canonical_id")
            skill = item.get("skill")
            if (not isinstance(canonical, str) or not canonical
                    or not isinstance(skill, str) or not skill):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            if applied == 0:
                continue
            slug = re.sub(r"[^a-z0-9]+", "_", canonical.casefold()).strip("_")[:64]
            base_dimension = f"preferred_skill_deduction_{slug or 'preferred'}"
            dimension = base_dimension
            suffix = 1
            while dimension in seen:
                suffix += 1
                dimension = f"{base_dimension}_{suffix}"[:100]
            rows.append({
                "dimension": dimension,
                "weight": float(applied),
                "raw_score": 0.0,
                "weighted_contribution": -float(applied),
                "explanation": (
                    f"Preferred skill explicitly denied in approved profile evidence: "
                    f"{skill} (-{applied} points)."
                ),
                "provenance": {
                    "source": "EXPLICIT_APPROVED_DENIAL",
                    "evidence_ref": f"preferred_skill_denial:{canonical}",
                },
            })
            seen.add(dimension)
    return rows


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


def _validate_current_evidence(
    job: Any, profile: dict, criteria: Any, match: Any, *, method_version: str, scope: str,
    feedback_preferences=None,
) -> None:
    """Reject saved component reasons that no longer describe current source evidence."""
    stored = match["components"].get("scoring_contributions", [])
    stored_by_dimension = {row["dimension"]: row for row in stored}
    try:
        skill_evidence = build_explanation(
            job, profile,
            scoring_method_version=(
                method_version if scope == "ordinary" else LEGACY_SCORING_METHOD_VERSION
            ),
        )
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
        if scope == "selected_search":
            composed = compose_selected_search_match(
                job,
                {"score": skill_evidence["score"]},
                criteria,
                candidate_profile=profile,
                feedback_preferences=feedback_preferences,
            )
            current_score = composed["score"]
            if method_version == SCORING_METHOD_VERSION:
                current_score, current_components = apply_preferred_denial_penalty(
                    job, profile, current_score, current_components,
                    scope="selected_search",
                )
            current_components = {
                **current_components,
                "scoring_profile": composed["scoring_profile"],
                "scoring_contributions": composed["scoring_contributions"],
            }
            current_by_dimension = {
                row["dimension"]: row for row in composed["scoring_contributions"]
            }
        else:
            current_score = skill_evidence["score"]
            if feedback_preferences:
                try:
                    current_score, current_components = (
                        apply_feedback_preferences_to_ordinary_score(
                            job, profile, current_score, current_components,
                            feedback_preferences,
                            scope=(
                                "ordinary"
                                if method_version == SCORING_METHOD_VERSION
                                else "legacy"
                            ),
                        )
                    )
                except (TypeError, ValueError):
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
            current_by_dimension = {}
    except (AttributeError, TypeError, ValueError):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")

    if (match["score"] != current_score
            or stored_by_dimension.keys() - current_by_dimension.keys()):
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    if method_version == SCORING_METHOD_VERSION:
        if (match["components"].get("method") != current_components.get("method")
                or match["components"].get("skill_evidence_coverage")
                != current_components.get("skill_evidence_coverage")):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        for field in (
            "scoring_method_version", "scoring_method_scope",
            "score_before_preferred_denial", "preferred_skill_deductions",
            "preferred_skill_deduction_points",
        ):
            if match["components"].get(field) != current_components.get(field):
                _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    if scope == "ordinary":
        if (match["components"].get("feedback_preference_score")
                != current_components.get("feedback_preference_score")):
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    elif "feedback_preference_score" in match["components"]:
        _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
    fields = ("weight", "raw_score", "weighted_contribution", "explanation", "provenance")
    for dimension, expected in current_by_dimension.items():
        saved = stored_by_dimension.get(dimension)
        if saved is None:
            if expected["raw_score"] is not None or is_feedback_scoring_dimension(dimension):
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
            feedback_preferences = list_feedback_preferences(
                store, profile_id, connection=connection,
            )["items"]

        if match["profile_version"] != profile["version"]:
            _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
        components = match["components"]
        method_version, method_scope, deduction_points = _scoring_method_receipt(components)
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

        allow_feedback = method_version == SCORING_METHOD_VERSION
        contributions = _stored_contributions(
            components, resolution, allow_feedback=allow_feedback,
        )
        if resolution.profile is None:
            if not contributions:
                baseline = (
                    components.get("score_before_preferred_denial")
                    if method_version == SCORING_METHOD_VERSION else match["score"]
                )
                if not _number(baseline):
                    _error(409, "MATCH_EXPLANATION_STALE_CONTEXT")
                contributions = [{
                    "dimension": "skills",
                    "weight": 100.0,
                    "raw_score": baseline,
                    "weighted_contribution": baseline,
                    "explanation": (
                        "Deterministic skill coverage baseline before recorded "
                        "preferred-skill deductions and reviewed feedback adjustments."
                        if method_version == SCORING_METHOD_VERSION else
                        "The saved deterministic match score is preserved because no scoring profile was selected."
                    ),
                    "provenance": {"source": "LEGACY_MATCH_BASELINE"},
                }]
        if (resolution.profile is not None
                or method_version == SCORING_METHOD_VERSION
                or bool(feedback_preferences)
                or (method_scope == "ordinary"
                    and "feedback_preference_score" in components)):
            _validate_current_evidence(
                job, profile, search["criteria"], match,
                method_version=method_version, scope=method_scope,
                feedback_preferences=feedback_preferences,
            )
        stored_feedback_receipt = (
            components.get("feedback_preference_score")
            if method_scope == "ordinary" and method_version == SCORING_METHOD_VERSION
            else None
        )
        _validate_contribution_score(
            match["score"], contributions, resolution,
            deduction_points=deduction_points,
            allow_feedback=allow_feedback,
            feedback_receipt=stored_feedback_receipt,
            feedback_scope=(
                "ordinary" if method_version == SCORING_METHOD_VERSION else "legacy"
            ),
        )
        breakdown_contributions = _breakdown_contributions(
            components, contributions, method_version=method_version,
            method_scope=method_scope,
        )
        response = {
            "profile_id": profile_id,
            "search_profile_id": search_profile_id,
            "job_id": job_id,
            "score": match["score"],
            "resolution": resolution_label,
            "profile_resolution": resolution.explanation,
            "scoring_profile": scoring_profile,
            "scoring_contributions": breakdown_contributions,
        }
        if method_version == SCORING_METHOD_VERSION:
            response.update({
                "scoring_method_version": method_version,
                "scoring_method_scope": method_scope,
                "preferred_skill_deductions": components["preferred_skill_deductions"],
                "preferred_skill_deduction_points": deduction_points,
            })
            if stored_feedback_receipt is not None:
                response["feedback_preference_score"] = stored_feedback_receipt
        return response

    return router
