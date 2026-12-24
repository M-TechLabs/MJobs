"""Deterministic, reviewed feedback preferences for match scoring.

Feedback capture and reviewed preference application live in
``services.matching.user_match_feedback``. This module turns the latest
explicitly reviewed preference for each dimension into explainable scoring
factors. It never edits profile hard filters, saved-search criteria, eligibility
or application state.

Direction is emphasis, matching advisory application priority: ``INCREASE``
weights the factor at 15 and ``DECREASE`` weights it at 5 (a 5 point step from
the shared base emphasis of 10). Unknown evidence produces an explicit UNKNOWN
row with no score contribution and never becomes a negative qualification claim.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from math import isfinite

from services.discovery.skill_taxonomy import canonical_skill_id, skill_label
from services.matching.preference_scoring import preference_contributions
from services.matching.skill_evidence import collect_positive_skill_evidence


FEEDBACK_SCORING_DIMENSIONS = (
    "company", "location", "overall", "salary", "seniority", "technology",
)
FEEDBACK_SCORING_PREFIX = "feedback_preference_"
FEEDBACK_SCORING_ROW_DIMENSIONS = {
    FEEDBACK_SCORING_PREFIX + dimension: dimension
    for dimension in FEEDBACK_SCORING_DIMENSIONS
}
FEEDBACK_PREFERENCE_BASE_WEIGHT = 10.0
FEEDBACK_PREFERENCE_WEIGHT_STEP = 5.0
FEEDBACK_PREFERENCE_INCREASE_WEIGHT = (
    FEEDBACK_PREFERENCE_BASE_WEIGHT + FEEDBACK_PREFERENCE_WEIGHT_STEP
)
FEEDBACK_PREFERENCE_DECREASE_WEIGHT = (
    FEEDBACK_PREFERENCE_BASE_WEIGHT - FEEDBACK_PREFERENCE_WEIGHT_STEP
)
_ALLOWED_RAW_SCORES = frozenset({0.0, 20.0, 100.0})
_RECEIPT_FIELDS = frozenset({
    "scope", "score_before_feedback_preferences", "score", "base_weight",
    "feedback_weight", "delta", "contributions",
})
_RECEIPT_ROW_FIELDS = frozenset({
    "dimension", "direction", "weight", "raw_score", "delta_points",
    "explanation", "provenance",
})
_PROVENANCE_FIELDS = frozenset({"source", "evidence_ref"})


def is_feedback_scoring_dimension(dimension) -> bool:
    return isinstance(dimension, str) and dimension in FEEDBACK_SCORING_ROW_DIMENSIONS


def valid_feedback_scoring_weight(weight) -> bool:
    return (
        type(weight) in (int, float)
        and isfinite(weight)
        and float(weight) in {
            FEEDBACK_PREFERENCE_INCREASE_WEIGHT,
            FEEDBACK_PREFERENCE_DECREASE_WEIGHT,
        }
    )


def _timestamp(value):
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Applied feedback preference timestamp is invalid")
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError("Applied feedback preference timestamp is invalid") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Applied feedback preference timestamp is invalid")
        return parsed.astimezone(timezone.utc)
    raise ValueError("Applied feedback preference timestamp is invalid")


def _optional_text(item, key):
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("Applied feedback preference is invalid")
    return value


def normalize_feedback_preferences(feedback_preferences):
    """Validate applied preferences and keep the latest event per dimension.

    The tie-break is the same as advisory application priority: parsed UTC
    timestamp first, then the stable event identifier. Input order never decides
    which decision wins.
    """
    if feedback_preferences is None:
        return {}
    if not isinstance(feedback_preferences, (list, tuple)):
        raise ValueError("Applied feedback preferences must be a list")
    if not feedback_preferences:
        return {}
    from services.matching.user_match_feedback import (
        EXPLICIT_EXPERIENCE_LEVELS, FEEDBACK_CATEGORIES,
    )

    latest = {}
    for item in feedback_preferences:
        if not isinstance(item, Mapping):
            raise ValueError("Applied feedback preference is invalid")
        preference_id = item.get("id")
        dimension = item.get("dimension")
        direction = item.get("direction")
        if (not isinstance(preference_id, str) or not preference_id.strip()
                or len(preference_id) > 256):
            raise ValueError("Applied feedback preference is invalid")
        if dimension not in FEEDBACK_SCORING_DIMENSIONS:
            raise ValueError("Applied feedback preference is invalid")
        if direction not in {"INCREASE", "DECREASE"}:
            raise ValueError("Applied feedback preference is invalid")
        created_at = _timestamp(item.get("created_at"))
        category = item.get("category")
        if category is not None and category not in FEEDBACK_CATEGORIES:
            raise ValueError("Applied feedback preference is invalid")
        job_id = _optional_text(item, "job_id")
        company_id = _optional_text(item, "company_id")
        seniority_level = item.get("seniority_level")
        if seniority_level is not None and (
                not isinstance(seniority_level, str)
                or seniority_level not in EXPLICIT_EXPERIENCE_LEVELS):
            raise ValueError("Applied feedback preference is invalid")
        normalized = {
            "id": preference_id,
            "dimension": dimension,
            "direction": direction,
            "created_at": created_at,
            "category": category,
            "job_id": job_id,
            "company_id": company_id,
            "seniority_level": seniority_level,
        }
        candidate_key = (created_at, preference_id)
        current = latest.get(dimension)
        if current is None or candidate_key > current[0]:
            latest[dimension] = (candidate_key, normalized)
    return {
        dimension: value[1]
        for dimension, value in sorted(latest.items())
    }


def _salary_evidence(job, profile):
    rows = preference_contributions(job, profile, {"salary": 1.0})
    raw = rows[0]["raw_score"] if rows else None
    if raw == 100.0:
        return (
            100.0,
            "The explicit annual USD salary preference and posting range overlap.",
            "FEEDBACK_PREFERENCE_SALARY_FIT",
            "match:fit_factors/salary",
        )
    if raw == 0.0:
        return (
            0.0,
            "The explicit annual USD salary preference and posting range do not overlap.",
            "FEEDBACK_PREFERENCE_SALARY_FIT",
            "match:fit_factors/salary",
        )
    return (
        None,
        "A directly stated annual USD salary preference and a complete annual USD "
        "posting range are both required to compare salary fit.",
        None,
        None,
    )


def _location_evidence(job, profile):
    rows = preference_contributions(
        job, profile, {"work_arrangement": 1.0, "remote_location": 1.0},
    )
    values = [row["raw_score"] for row in rows if row["raw_score"] is not None]
    if not values:
        return (
            None,
            "A supported job work arrangement or remote scope and an explicit "
            "profile location preference are both required to compare location fit.",
            None,
            None,
        )
    if any(value == 0.0 for value in values):
        return (
            0.0,
            "Known job work-arrangement or remote-region evidence does not match "
            "the explicit profile location preference.",
            "FEEDBACK_PREFERENCE_LOCATION_FIT",
            "match:fit_factors/work_arrangement+remote_location",
        )
    return (
        100.0,
        "Known job work-arrangement or remote-region evidence matches the explicit "
        "profile location preference.",
        "FEEDBACK_PREFERENCE_LOCATION_FIT",
        "match:fit_factors/work_arrangement+remote_location",
    )


def _technology_evidence(job, profile):
    candidates = []
    skills = job.get("skills") if isinstance(job, Mapping) else None
    if isinstance(skills, (list, tuple, set)):
        candidates.extend(skills)
    attributes = job.get("attributes") if isinstance(job, Mapping) else None
    if isinstance(attributes, Mapping):
        for key in ("required_skills", "preferred_skills", "nice_to_have_skills"):
            values = attributes.get(key)
            if isinstance(values, (list, tuple, set)):
                candidates.extend(values)
    observed = set()
    for value in candidates:
        if not isinstance(value, str) or not value.strip():
            continue
        identifier = canonical_skill_id(value)
        label = skill_label(identifier) if identifier else value.strip()
        if isinstance(label, str) and label.strip():
            observed.add(label.strip().casefold())
    if not observed:
        return (
            None,
            "The posting has no supported technology or skill evidence to compare.",
            None,
            None,
        )
    facts = profile.get("facts") if isinstance(profile, Mapping) else []
    evidence = collect_positive_skill_evidence(facts, {"skill"})
    approved = set(evidence["exact"])
    approved.update(label.casefold() for label in evidence["labels"])
    if not approved:
        return (
            None,
            "No approved, sufficiently confident positive skill evidence is "
            "available; missing profile evidence is not a technology mismatch.",
            None,
            None,
        )
    matched = observed & approved
    if matched:
        return (
            100.0,
            f"Approved positive skill evidence overlaps {len(matched)} observed "
            "job technology term(s).",
            "FEEDBACK_PREFERENCE_TECHNOLOGY_EVIDENCE",
            "match:skill_evidence/approved_overlap",
        )
    return (
        0.0,
        "Observed job technology terms have no overlap with approved positive skill "
        "evidence; this is a preference signal, not a qualification finding.",
        "FEEDBACK_PREFERENCE_TECHNOLOGY_EVIDENCE",
        "match:skill_evidence/approved_overlap",
    )


def _seniority_evidence(job, profile, preference):
    from services.matching.user_match_feedback import EXPLICIT_EXPERIENCE_LEVELS

    stored_level = preference.get("seniority_level")
    if (preference.get("category") != "TOO_SENIOR"
            or not isinstance(stored_level, str)
            or stored_level not in EXPLICIT_EXPERIENCE_LEVELS):
        return (
            None,
            "The reviewed feedback does not contain an explicit normalized "
            "too-senior level snapshot.",
            None,
            None,
        )
    attributes = job.get("attributes") if isinstance(job, Mapping) else None
    level = attributes.get("experience_level") if isinstance(attributes, Mapping) else None
    if not isinstance(level, str) or level not in EXPLICIT_EXPERIENCE_LEVELS:
        return (
            None,
            "The posting has no explicit normalized experience level to compare.",
            None,
            None,
        )
    if level == stored_level:
        return (
            20.0,
            f"The job's explicit normalized experience level ({level}) exactly "
            "matches the level the user explicitly marked too senior.",
            "FEEDBACK_PREFERENCE_SENIORITY_LEVEL",
            f"match:job_level/{level}",
        )
    return (
        None,
        f"The job's explicit normalized experience level ({level}) does not match "
        "the reviewed too-senior level; no seniority preference is inferred.",
        None,
        None,
    )


def _company_evidence(job, profile, preference):
    stored_company = preference.get("company_id")
    if not isinstance(stored_company, str) or not stored_company:
        return (
            None,
            "The reviewed feedback does not contain a stored company identity.",
            None,
            None,
        )
    job_company = job.get("company_id") if isinstance(job, Mapping) else None
    if not isinstance(job_company, str) or not job_company:
        return (
            None,
            "The posting has no stored company identity to compare.",
            None,
            None,
        )
    if job_company != stored_company:
        return (
            None,
            "This posting belongs to a different employer than the reviewed "
            "feedback company; company feedback is never inferred across employers.",
            None,
            None,
        )
    if preference.get("category") == "GOOD_MATCH":
        return (
            100.0,
            "The posting belongs to the exact employer the user reviewed with "
            "GOOD_MATCH feedback.",
            "FEEDBACK_PREFERENCE_COMPANY_BINDING",
            "match:company_binding",
        )
    if preference.get("category") == "BAD_COMPANY":
        return (
            20.0,
            "The posting belongs to the exact employer the user reviewed with "
            "BAD_COMPANY feedback.",
            "FEEDBACK_PREFERENCE_COMPANY_BINDING",
            "match:company_binding",
        )
    return (
        None,
        "The reviewed feedback category does not establish a company preference.",
        None,
        None,
    )


def _overall_evidence(job, profile, preference):
    stored_job = preference.get("job_id")
    job_id = job.get("id") if isinstance(job, Mapping) else None
    if (not isinstance(stored_job, str) or not stored_job
            or not isinstance(job_id, str) or not job_id):
        return (
            None,
            "The reviewed feedback and posting need their exact stored job "
            "identities to compare overall feedback.",
            None,
            None,
        )
    if job_id != stored_job:
        return (
            None,
            "This is a different job than the reviewed feedback job; overall "
            "feedback is not generalized to unrelated postings.",
            None,
            None,
        )
    if preference.get("category") == "GOOD_MATCH":
        return (
            100.0,
            "This is the exact job the user reviewed with GOOD_MATCH feedback.",
            "FEEDBACK_PREFERENCE_JOB_BINDING",
            "match:reviewed_job",
        )
    if preference.get("category") == "BAD_MATCH":
        return (
            20.0,
            "This is the exact job the user reviewed with BAD_MATCH feedback.",
            "FEEDBACK_PREFERENCE_JOB_BINDING",
            "match:reviewed_job",
        )
    return (
        None,
        "The reviewed feedback category does not establish an overall match preference.",
        None,
        None,
    )


def _evidence(dimension, job, profile, preference):
    if dimension == "salary":
        return _salary_evidence(job, profile)
    if dimension == "location":
        return _location_evidence(job, profile)
    if dimension == "technology":
        return _technology_evidence(job, profile)
    if dimension == "seniority":
        return _seniority_evidence(job, profile, preference)
    if dimension == "company":
        return _company_evidence(job, profile, preference)
    if dimension == "overall":
        return _overall_evidence(job, profile, preference)
    raise ValueError("Unsupported feedback preference dimension")


def feedback_contribution_rows(job, candidate_profile, feedback_preferences, *,
                               include_engine_fields=False):
    """Return deterministic explainable rows for reviewed feedback preferences.

    The returned rows use the same field names as saved-search profile
    contributions. ``include_engine_fields`` adds ``label`` and ``status`` for
    the MJ-REQ-112 component engine. Unknown rows have a null raw score and are
    excluded from the weighted denominator by every composer.
    """
    latest = normalize_feedback_preferences(feedback_preferences)
    if not latest:
        return []
    job_value = dict(job) if isinstance(job, Mapping) else job
    profile = dict(candidate_profile) if isinstance(candidate_profile, Mapping) else {}
    rows = []
    for dimension in sorted(latest):
        preference = latest[dimension]
        raw_score, evidence, source, evidence_ref = _evidence(
            dimension, job_value, profile, preference,
        )
        direction = preference["direction"]
        weight = (
            FEEDBACK_PREFERENCE_INCREASE_WEIGHT
            if direction == "INCREASE"
            else FEEDBACK_PREFERENCE_DECREASE_WEIGHT
        )
        if raw_score is None:
            explanation = (
                f"A user-reviewed {dimension} feedback preference is UNKNOWN for this "
                f"job: {evidence} It contributes no score points and is excluded from "
                "the active weighted denominator; no mismatch is inferred. This "
                "scoring factor never changes hard filters or eligibility."
            )
            provenance = {"source": "UNKNOWN"}
        else:
            explanation = (
                f"A user-reviewed {dimension} feedback preference adds an explicit "
                f"scored factor (direction {direction.lower()}, weight {weight:.0f}). "
                f"{evidence} This affects deterministic match scoring only; it never "
                "changes hard filters or eligibility."
            )
            provenance = {"source": source, "evidence_ref": evidence_ref}
        row = {
            "dimension": FEEDBACK_SCORING_PREFIX + dimension,
            "weight": weight,
            "raw_score": raw_score,
            "weighted_contribution": None,
            "explanation": explanation,
            "provenance": provenance,
        }
        if include_engine_fields:
            row["label"] = f"Feedback preference: {dimension.replace('_', ' ').title()}"
            row["status"] = "KNOWN" if raw_score is not None else "UNKNOWN"
            row["direction"] = direction
        rows.append(row)
    return rows


def _merge_feedback_rows(base_score, rows):
    """Merge explicit feedback rows with a 100-weight base and exact residual."""
    known = [row for row in rows if row["raw_score"] is not None]
    total_weight = 100.0 + sum(float(row["weight"]) for row in known)
    if known:
        weighted = 100.0 * float(base_score) + sum(
            float(row["weight"]) * float(row["raw_score"]) for row in known
        )
        merged = round(weighted / total_weight, 2)
    else:
        merged = round(float(base_score), 2)
    delta = round(merged - float(base_score), 2)
    remaining = delta
    known_left = len(known)
    allocated = []
    for row in rows:
        if row["raw_score"] is None:
            points = None
        else:
            known_left -= 1
            if known_left == 0:
                points = round(remaining, 2)
            else:
                points = round(
                    float(row["weight"])
                    * (float(row["raw_score"]) - float(base_score))
                    / total_weight,
                    2,
                )
                remaining = round(remaining - points, 2)
        allocated.append({
            "dimension": row["dimension"],
            "direction": row.get("direction") or (
                "INCREASE"
                if float(row["weight"]) == FEEDBACK_PREFERENCE_INCREASE_WEIGHT
                else "DECREASE"
            ),
            "weight": float(row["weight"]),
            "raw_score": None if row["raw_score"] is None else float(row["raw_score"]),
            "delta_points": points,
            "explanation": row["explanation"],
            "provenance": dict(row["provenance"]),
        })
    return merged, total_weight, delta, allocated


def apply_feedback_preferences_to_ordinary_score(
    job, profile, score, components, feedback_preferences, *, scope="ordinary",
):
    """Apply reviewed feedback preferences to an ordinary stored match score.

    The base score is treated as a 100-weight factor and merged with the
    deterministic feedback rows. A receipt is stored under
    ``feedback_preference_score`` so saved breakdowns and explanation reads can
    reproduce the exact score. Passing an empty preference list preserves the
    existing components byte-for-byte.
    """
    if feedback_preferences is None:
        return score, components
    if not isinstance(feedback_preferences, (list, tuple)):
        raise ValueError("Applied feedback preferences must be a list")
    if not feedback_preferences:
        return score, components
    if score is None:
        return score, components
    if (type(score) not in (int, float) or not isfinite(score)
            or not 0 <= score <= 100):
        raise ValueError("Feedback preference baseline score must be between 0 and 100")
    if not isinstance(components, Mapping):
        raise ValueError("Feedback preference components must be an object")
    if scope not in {"ordinary", "legacy"}:
        raise ValueError("Unsupported feedback preference scoring scope")
    rows = feedback_contribution_rows(job, profile, feedback_preferences)
    if not rows:
        return score, components
    base_score = round(float(score), 2)
    merged, total_weight, delta, allocated = _merge_feedback_rows(base_score, rows)
    receipt = {
        "scope": scope,
        "score_before_feedback_preferences": base_score,
        "score": merged,
        "base_weight": 100.0,
        "feedback_weight": round(total_weight - 100.0, 2),
        "delta": delta,
        "contributions": allocated,
    }
    return merged, {**components, "feedback_preference_score": receipt}


def validate_feedback_receipt(
    score_before_feedback_preferences, receipt, *, expected_scope="ordinary",
):
    """Validate and recompute one stored ordinary feedback-scoring receipt.

    Returns the exact expected final score or raises ``ValueError`` when the
    receipt is malformed, inconsistent or cannot be reproduced deterministically.
    """
    if (type(score_before_feedback_preferences) not in (int, float)
            or not isfinite(score_before_feedback_preferences)
            or not 0 <= score_before_feedback_preferences <= 100):
        raise ValueError("Feedback preference baseline score is invalid")
    if not isinstance(receipt, Mapping) or set(receipt) != _RECEIPT_FIELDS:
        raise ValueError("Feedback preference receipt is invalid")
    if receipt["scope"] != expected_scope:
        raise ValueError("Feedback preference receipt scope is invalid")
    before = receipt["score_before_feedback_preferences"]
    expected = receipt["score"]
    for value in (before, expected, receipt["base_weight"],
                  receipt["feedback_weight"], receipt["delta"]):
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError("Feedback preference receipt is invalid")
    if round(float(before), 2) != round(float(score_before_feedback_preferences), 2):
        raise ValueError("Feedback preference receipt baseline disagrees")
    if round(float(receipt["base_weight"]), 2) != 100.0:
        raise ValueError("Feedback preference receipt base weight is invalid")
    rows = receipt["contributions"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(FEEDBACK_SCORING_DIMENSIONS):
        raise ValueError("Feedback preference receipt contributions are invalid")
    parsed = []
    seen = set()
    previous_dimension = None
    for row in rows:
        if not isinstance(row, Mapping) or set(row) != _RECEIPT_ROW_FIELDS:
            raise ValueError("Feedback preference receipt contribution is invalid")
        dimension = row["dimension"]
        if (not is_feedback_scoring_dimension(dimension)
                or dimension in seen
                or (previous_dimension is not None and dimension <= previous_dimension)):
            raise ValueError("Feedback preference receipt contribution order or dimension is invalid")
        seen.add(dimension)
        previous_dimension = dimension
        direction = row["direction"]
        weight = row["weight"]
        raw_score = row["raw_score"]
        delta_points = row["delta_points"]
        if direction not in {"INCREASE", "DECREASE"}:
            raise ValueError("Feedback preference receipt direction is invalid")
        expected_weight = (
            FEEDBACK_PREFERENCE_INCREASE_WEIGHT
            if direction == "INCREASE"
            else FEEDBACK_PREFERENCE_DECREASE_WEIGHT
        )
        if (type(weight) not in (int, float) or not isfinite(weight)
                or float(weight) != expected_weight):
            raise ValueError("Feedback preference receipt weight is invalid")
        if raw_score is None:
            if delta_points is not None:
                raise ValueError("UNKNOWN feedback preference cannot carry points")
            if (not isinstance(row["provenance"], Mapping)
                    or set(row["provenance"]) != {"source"}
                    or row["provenance"].get("source") != "UNKNOWN"):
                raise ValueError("UNKNOWN feedback preference provenance is invalid")
        else:
            if (type(raw_score) not in (int, float) or not isfinite(raw_score)
                    or float(raw_score) not in _ALLOWED_RAW_SCORES
                    or type(delta_points) not in (int, float)
                    or not isfinite(delta_points)
                    or not -100 <= delta_points <= 100):
                raise ValueError("Known feedback preference scores are invalid")
            provenance = row["provenance"]
            if (not isinstance(provenance, Mapping)
                    or set(provenance) - _PROVENANCE_FIELDS
                    or not isinstance(provenance.get("source"), str)
                    or not provenance["source"].strip()
                    or provenance["source"] == "UNKNOWN"
                    or (provenance.get("evidence_ref") is not None
                        and (not isinstance(provenance["evidence_ref"], str)
                             or not provenance["evidence_ref"].strip()))):
                raise ValueError("Known feedback preference provenance is invalid")
        explanation = row["explanation"]
        if (not isinstance(explanation, str) or not explanation.strip()
                or len(explanation) > 2000):
            raise ValueError("Feedback preference receipt explanation is invalid")
        parsed.append({
            "dimension": dimension,
            "direction": direction,
            "weight": float(weight),
            "raw_score": None if raw_score is None else float(raw_score),
            "explanation": explanation,
            "provenance": dict(row["provenance"]),
        })
    recomputed, total_weight, delta, allocated = _merge_feedback_rows(
        float(before), parsed,
    )
    if (round(float(receipt["feedback_weight"]), 2)
            != round(total_weight - 100.0, 2)
            or round(float(receipt["delta"]), 2) != delta
            or round(float(expected), 2) != recomputed):
        raise ValueError("Feedback preference receipt cannot be reproduced")
    for stored, expected_row in zip(rows, allocated):
        if (stored["delta_points"] is None) != (expected_row["delta_points"] is None):
            raise ValueError("Feedback preference receipt delta points are invalid")
        if (stored["delta_points"] is not None
                and round(float(stored["delta_points"]), 2)
                != round(float(expected_row["delta_points"]), 2)):
            raise ValueError("Feedback preference receipt delta points cannot be reproduced")
    return recomputed
