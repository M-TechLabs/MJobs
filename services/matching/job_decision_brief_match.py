"""Complete persisted decision briefs with source-bound match rationale (MJ-REF-053).

The original brief projection accepts a match snapshot only when it carries the
exact source lineage. Persisted ordinary and selected-search match rows instead
store deterministic components. This read-only completion verifies that those
components still describe the current canonical job and profile snapshot and
that any persisted scoring contributions deterministically reproduce from that
snapshot. Each factor is an inference cited to the exact job field and approved
profile evidence. Stale, fabricated, partial or legacy rows stay UNKNOWN; no
stored prose is copied and no qualification is invented.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from math import isfinite
import re
from typing import Any

from sqlalchemy import select

from packages.persistence import models as m
from services.ai.tasks import AITaskRouter
from services.discovery.matching import (
    LEGACY_SCORING_METHOD_VERSION,
    SCORING_METHOD_VERSION,
    apply_preferred_denial_penalty,
    build_explanation,
)
from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.feedback_scoring import (
    FEEDBACK_SCORING_ROW_DIMENSIONS,
    feedback_contribution_rows,
    is_feedback_scoring_dimension,
)
from services.matching.job_decision_brief import (
    _digest,
    _profile_facts,
    _resolve_pointer,
    _validate_source_snapshot,
)
from services.matching.job_decision_brief_projection import (
    _current_match,
    _latest_description_revision,
    _posting_lineage,
    build_persisted_job_decision_brief,
)
from services.matching.preference_scoring import (
    PREFERENCE_DIMENSIONS,
    preference_contributions,
)
from services.matching.selected_search_scoring import compose_selected_search_match
from services.matching.skill_evidence import (
    EXPERIENCE_KINDS,
    collect_positive_skill_evidence,
)
from services.matching.user_match_feedback import list_feedback_preferences_on


_MAX_ROWS = 200
_RATIONALE_UNKNOWN_PREFIXES = ("MATCH_RATIONALE_", "MATCH_FACTOR_")
_STRUCTURED_FIELDS = (
    ("required_skills", "REQUIRED"),
    ("preferred_skills", "PREFERRED"),
    ("nice_to_have_skills", "NICE_TO_HAVE"),
)
_SPECIALIZED_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONTRIBUTION_KEYS = frozenset({
    "dimension", "weight", "raw_score", "weighted_contribution",
    "explanation", "provenance",
})
_SALARY_REFS = (
    "/description_revision/salary/min",
    "/description_revision/salary/max",
    "/canonical_job/attributes/salary_min",
    "/canonical_job/attributes/salary_max",
)


def _number(value: Any, *, minimum: float = 0.0, maximum: float = 100.0) -> bool:
    return (
        type(value) in (int, float)
        and isfinite(value)
        and minimum <= value <= maximum
    )


def _profile_skill_refs(fact_evidence, skill: str) -> tuple[list[str], list[str], list[str]]:
    identifier = canonical_skill_id(skill)
    folded = skill.strip().casefold()
    supporting: list[str] = []
    conflicting: list[str] = []
    withheld: list[str] = []
    for fact_id, evidence in fact_evidence:
        positive_ids = {
            canonical_skill_id(label) for label in evidence["labels"]
            if canonical_skill_id(label) is not None
        }
        positive = bool(
            (identifier is not None and identifier in positive_ids)
            or folded in evidence["exact"]
        )
        conflict = bool(identifier is not None and identifier in evidence["conflicting_ids"])
        denied = bool(
            identifier is not None and identifier in (
                set(evidence["withheld_ids"])
                | set(evidence["explicit_denial_ids"])
                | set(evidence.get("uncertain_ids", ()))
            )
        )
        reference = f"career_facts:{fact_id}"
        if conflict:
            conflicting.append(reference)
        elif positive:
            supporting.append(reference)
        elif denied:
            withheld.append(reference)
    return supporting, conflicting, withheld


def _job_skill_reference(
    snapshot: Mapping[str, Any], skill: str, strength: Any,
) -> tuple[str | None, str]:
    job = snapshot["canonical_job"]
    identifier = canonical_skill_id(skill)
    folded = skill.strip().casefold()
    attribute_fields = [
        field for field, label in _STRUCTURED_FIELDS if label == strength
    ] + [field for field, _ in _STRUCTURED_FIELDS]
    ordered_fields = list(dict.fromkeys(attribute_fields))
    candidates: list[tuple[str, str]] = []
    attributes = job.get("attributes")
    if isinstance(attributes, Mapping):
        for field in ordered_fields:
            values = attributes.get(field)
            if not isinstance(values, list):
                continue
            for index, value in enumerate(values):
                if isinstance(value, str):
                    candidates.append((f"/canonical_job/attributes/{field}/{index}", value))
    skills = job.get("skills")
    if isinstance(skills, list):
        for index, value in enumerate(skills):
            if isinstance(value, str):
                candidates.append((f"/canonical_job/skills/{index}", value))
    for reference, value in candidates:
        value_identifier = canonical_skill_id(value)
        if ((identifier is not None and value_identifier == identifier)
                or value.strip().casefold() == folded):
            resolved = _resolve_pointer(snapshot, reference)
            if resolved is not None and resolved[0] == value:
                return reference, value
    return None, skill


def _method_version(components: Mapping[str, Any]) -> str | None:
    method_version = components.get("scoring_method_version")
    if method_version is None:
        return LEGACY_SCORING_METHOD_VERSION
    if method_version in {LEGACY_SCORING_METHOD_VERSION, SCORING_METHOD_VERSION}:
        return method_version
    return None


def _binding_error(
    match: Mapping[str, Any], components: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile: Mapping[str, Any],
) -> str | None:
    method_version = _method_version(components)
    if method_version is None:
        return "MATCH_RATIONALE_STALE_OR_UNBOUND"
    selected_search = (
        "scoring_contributions" in components or "scoring_profile" in components
    )
    expected = build_explanation(
        snapshot["canonical_job"], profile,
        # Selected-search recalculate starts from the legacy skill baseline and
        # applies the preferred-denial penalty once after composition.
        scoring_method_version=(
            LEGACY_SCORING_METHOD_VERSION if selected_search else method_version
        ),
    )
    expected_components = expected.get("components")
    if not isinstance(expected_components, Mapping):
        return "MATCH_RATIONALE_STALE_OR_UNBOUND"
    for field in ("method", "skill_evidence_coverage", "matched", "detected", "requirements"):
        if components.get(field) != expected_components.get(field):
            return "MATCH_RATIONALE_STALE_OR_UNBOUND"
    if match.get("missing") != expected.get("missing"):
        return "MATCH_RATIONALE_STALE_OR_UNBOUND"
    return None


def _ordinary_rationale(
    components: Mapping[str, Any], snapshot: Mapping[str, Any],
    approved_facts: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    rows = components.get("requirements")
    if not isinstance(rows, list) or not rows or len(rows) > _MAX_ROWS:
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_INVALID"]
    fact_evidence = [
        (fact_id, collect_positive_skill_evidence([fact], {"skill", *EXPERIENCE_KINDS}))
        for fact_id, fact in sorted(approved_facts.items())
    ]
    factors: list[dict[str, Any]] = []
    unknowns: set[str] = set()
    valid_rows = 0
    for row in rows:
        if (not isinstance(row, Mapping) or not isinstance(row.get("skill"), str)
                or not row["skill"].strip() or not isinstance(row.get("profile_evidence"), str)):
            unknowns.add("MATCH_FACTOR_INVALID")
            continue
        valid_rows += 1
        raw_skill = row["skill"].strip()
        job_ref, display_skill = _job_skill_reference(snapshot, raw_skill, row.get("strength"))
        supporting, conflicting, withheld = _profile_skill_refs(fact_evidence, raw_skill)
        if job_ref is None:
            unknowns.add("MATCH_FACTOR_EVIDENCE_UNRESOLVED")
            factors.append({
                "dimension": "skills",
                "skill": display_skill,
                "state": "UNKNOWN",
                "reason": "JOB_SKILL_SOURCE_UNRESOLVED",
                "attribution": "UNKNOWN",
            })
            continue
        all_refs = list(dict.fromkeys([*supporting, *conflicting, *withheld]))
        cross_fact_conflict = bool(supporting) and bool(conflicting or withheld)
        if conflicting or cross_fact_conflict or row.get("evidence_reason") == "CONFLICTING_APPROVED_EVIDENCE":
            unknowns.add("MATCH_FACTOR_PROFILE_EVIDENCE_CONFLICT")
            factors.append({
                "dimension": "skills",
                "skill": display_skill,
                "state": "UNKNOWN",
                "reason": "CONFLICTING_APPROVED_PROFILE_EVIDENCE",
                "inference": (
                    f"Approved profile facts conflict about {display_skill}; review them "
                    f"(job source {job_ref}"
                    + (f", profile facts {', '.join(all_refs)}" if all_refs else "")
                    + ")."
                ),
                "job_evidence_ref": job_ref,
                "profile_fact_ref": all_refs[0] if all_refs else None,
                "profile_fact_refs": all_refs,
                "attribution": "UNKNOWN",
            })
            continue
        if withheld or row.get("evidence_reason") == "EXPLICIT_NEGATIVE_OR_UNCERTAIN_EVIDENCE":
            unknowns.add("MATCH_FACTOR_PROFILE_EVIDENCE_DENIED_OR_UNCERTAIN")
            factors.append({
                "dimension": "skills",
                "skill": display_skill,
                "state": "UNKNOWN",
                "reason": "EXPLICIT_NEGATIVE_OR_UNCERTAIN_PROFILE_EVIDENCE",
                "inference": (
                    f"Approved profile facts are negative or uncertain about {display_skill}; "
                    f"no positive evidence is counted (job source {job_ref}"
                    + (f", profile facts {', '.join(withheld)}" if withheld else "")
                    + ")."
                ),
                "job_evidence_ref": job_ref,
                "profile_fact_ref": withheld[0] if withheld else None,
                "profile_fact_refs": withheld,
                "attribution": "UNKNOWN",
            })
            continue
        if row.get("profile_evidence") != "APPROVED" or not supporting:
            unknowns.add("MATCH_FACTOR_PROFILE_EVIDENCE_MISSING")
            factors.append({
                "dimension": "skills",
                "skill": display_skill,
                "state": "UNKNOWN",
                "reason": (
                    "NO_APPROVED_PROFILE_EVIDENCE"
                    if not supporting else "APPROVED_PROFILE_FACT_DOES_NOT_SUPPORT_JOB_SKILL"
                ),
                "inference": (
                    f"No approved profile fact supports {display_skill}; this is not a "
                    f"qualification judgement (job source {job_ref})."
                ),
                "job_evidence_ref": job_ref,
                "attribution": "UNKNOWN",
            })
            continue
        weight = row.get("weight")
        covered = row.get("covered_weight")
        if (type(weight) not in (int, float) or type(covered) not in (int, float)
                or weight <= 0 or covered <= 0):
            if weight == 0 or covered == 0:
                unknowns.add("MATCH_FACTOR_ZERO_NEUTRAL")
                factors.append({
                    "dimension": "skills",
                    "skill": display_skill,
                    "state": "UNKNOWN",
                    "reason": "ZERO_WEIGHTED_CONTRIBUTION_IS_NEUTRAL",
                    "inference": (
                        f"The saved match gives {display_skill} zero positive weight "
                        f"(job source {job_ref}, profile fact {supporting[0]})."
                    ),
                    "job_evidence_ref": job_ref,
                    "profile_fact_ref": supporting[0],
                    "profile_fact_refs": supporting,
                    "attribution": "UNKNOWN",
                })
            else:
                unknowns.add("MATCH_FACTOR_INVALID")
            continue
        factors.append({
            "dimension": "skills",
            "skill": display_skill,
            "state": "POSITIVE_MATCH_INFERENCE",
            "inference": (
                f"The saved match counts {display_skill} as positive skill evidence: "
                f"job source {job_ref} lists the skill and approved profile fact "
                f"{supporting[0]} supports it."
            ),
            "job_evidence_ref": job_ref,
            "profile_fact_ref": supporting[0],
            "profile_fact_refs": supporting,
            "attribution": "INFERENCE_FROM_APPROVED_PROFILE_FACT",
        })
    if not valid_rows or not factors:
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_INVALID"]
    return {
        "state": "PARTIAL" if unknowns else "READY",
        "factors": factors,
    }, sorted(unknowns)


def _normalize_contribution(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, Mapping) or set(row) - _CONTRIBUTION_KEYS:
        return None
    dimension = row.get("dimension")
    if (not isinstance(dimension, str) or not dimension.strip()
            or len(dimension) > 100):
        return None
    weight = row.get("weight")
    if not _number(weight):
        return None
    raw_score = row.get("raw_score")
    weighted = row.get("weighted_contribution")
    if raw_score is None:
        if weighted is not None:
            return None
    else:
        if not _number(raw_score) or not _number(weighted, minimum=-100.0):
            return None
    provenance = row.get("provenance")
    if not isinstance(provenance, Mapping) or set(provenance) - {"source", "evidence_ref"}:
        return None
    source = provenance.get("source")
    if not isinstance(source, str) or not source.strip() or len(source) > 128:
        return None
    evidence_ref = provenance.get("evidence_ref")
    if evidence_ref is not None and (
        not isinstance(evidence_ref, str) or not evidence_ref.strip()
        or len(evidence_ref) > 2000
    ):
        return None
    explanation = row.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > 2000:
        return None
    normalized_provenance = {"source": source.strip()}
    if evidence_ref is not None:
        normalized_provenance["evidence_ref"] = evidence_ref.strip()
    return {
        "dimension": dimension.strip(),
        "weight": float(weight),
        "raw_score": None if raw_score is None else float(raw_score),
        "weighted_contribution": None if weighted is None else float(weighted),
        "provenance": normalized_provenance,
    }


def _expected_contribution(
    dimension: str, weight: float, *, job: Mapping[str, Any],
    profile: Mapping[str, Any], base: Mapping[str, Any],
    feedback_preferences: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if dimension == "skills":
        score = base.get("score")
        if not _number(score):
            return None
        return {"raw_score": float(score), "weight": 100.0,
                "provenance": {"source": "LEGACY_MATCH_BASELINE"}}
    if dimension in PREFERENCE_DIMENSIONS:
        rows = preference_contributions(job, profile, {dimension: weight})
        if len(rows) != 1:
            return None
        row = rows[0]
        return {"raw_score": row["raw_score"], "weight": float(row["weight"]),
                "provenance": dict(row["provenance"])}
    if dimension == "experience":
        attributes = job.get("attributes") if isinstance(job, Mapping) else {}
        target_ids = {}
        for value in job.get("skills") if isinstance(job.get("skills"), (list, tuple, set)) else []:
            identifier = canonical_skill_id(value)
            if identifier:
                target_ids[identifier] = True
        facts = profile.get("facts") if isinstance(profile, Mapping) else []
        evidence = collect_positive_skill_evidence(facts, EXPERIENCE_KINDS)
        experience_ids = {
            canonical_skill_id(label) for label in evidence["labels"]
            if canonical_skill_id(label) is not None
        }
        matched = sorted(set(target_ids) & experience_ids)
        if target_ids and matched:
            raw_score = round(100 * len(matched) / len(target_ids), 2)
            provenance = {"source": "USER_APPROVED_EXPERIENCE_FACTS"}
        else:
            raw_score = None
            provenance = {"source": "UNKNOWN"}
        return {"raw_score": raw_score, "weight": weight, "provenance": provenance}
    if is_feedback_scoring_dimension(dimension):
        rows = feedback_contribution_rows(job, profile, feedback_preferences)
        row = next((item for item in rows if item.get("dimension") == dimension), None)
        if row is None:
            return None
        return {"raw_score": row["raw_score"], "weight": float(row["weight"]),
                "provenance": dict(row["provenance"])}
    attributes = job.get("attributes") if isinstance(job, Mapping) else None
    specialized = (
        attributes.get("specialized_signals")
        if isinstance(attributes, Mapping) else None
    )
    signal = specialized.get(dimension) if isinstance(specialized, Mapping) else None
    if (isinstance(signal, Mapping) and set(signal) == {"score", "provenance"}
            and _number(signal.get("score"))):
        provenance = signal.get("provenance")
        if (isinstance(provenance, Mapping)
                and set(provenance) <= {"source", "evidence_ref"}
                and isinstance(provenance.get("source"), str)
                and provenance["source"].strip()
                and len(provenance["source"]) <= 128):
            evidence_ref = provenance.get("evidence_ref")
            if evidence_ref is None or (
                isinstance(evidence_ref, str) and evidence_ref.strip()
                and len(evidence_ref) <= 2000
            ):
                normalized = {"source": provenance["source"].strip()}
                if evidence_ref is not None:
                    normalized["evidence_ref"] = evidence_ref.strip()
                return {"raw_score": float(signal["score"]), "weight": weight,
                        "provenance": normalized}
    if not _SPECIALIZED_NAME.fullmatch(dimension):
        return None
    return {"raw_score": None, "weight": weight, "provenance": {"source": "UNKNOWN"}}


def _rows_match(
    stored: list[dict[str, Any]], expected: list[Mapping[str, Any]],
) -> bool:
    if len(stored) != len(expected):
        return False
    fields = ("dimension", "weight", "raw_score", "weighted_contribution", "provenance")
    for saved_row, expected_row in zip(stored, expected):
        if not isinstance(expected_row, Mapping):
            return False
        for field in fields:
            value = expected_row.get(field)
            if field == "weight":
                value = float(value)
            elif field == "provenance":
                value = dict(value) if isinstance(value, Mapping) else value
            saved_value = saved_row.get(field)
            if field == "provenance":
                saved_value = dict(saved_value)
            if saved_value != value:
                return False
    return True


def _validate_contributions(
    connection, components: Mapping[str, Any], match: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile: Mapping[str, Any],
    feedback_preferences: list[dict[str, Any]], method_version: str,
) -> tuple[list[dict[str, Any]] | None, str | None, bool]:
    stored_raw = components.get("scoring_contributions")
    if not isinstance(stored_raw, list) or not stored_raw or len(stored_raw) > _MAX_ROWS:
        return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
    if (components.get("scoring_method_scope") not in (None, "selected_search")):
        return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
    stored: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in stored_raw:
        row = _normalize_contribution(item)
        if row is None or row["dimension"] in seen:
            return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
        seen.add(row["dimension"])
        stored.append(row)
    job = snapshot["canonical_job"]
    try:
        base = build_explanation(
            job, profile, scoring_method_version=LEGACY_SCORING_METHOD_VERSION,
        )
    except (AttributeError, TypeError, ValueError):
        return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False

    # Prefer exact recomposition from the stored search criteria. A match that
    # names a saved scoring profile but is not reproduced fails closed. Without
    # any saved criteria the fallback checks deterministic evidence and score
    # arithmetic and explicitly marks profile weights as unverified.
    saved_profile = components.get("scoring_profile")
    criteria_matched = False
    profile_candidate_mismatch = False
    if connection is not None and isinstance(saved_profile, Mapping):
        try:
            candidates = connection.execute(
                select(m.search_profiles.c.criteria)
                .where(m.search_profiles.c.profile_id == profile.get("id", profile.get("profile_id")))
                .limit(100)
            ).scalars().all()
        except (AttributeError, TypeError, ValueError):
            candidates = []
        for criteria in candidates:
            if not isinstance(criteria, Mapping):
                continue
            try:
                composed = compose_selected_search_match(
                    job, {"score": base.get("score")}, dict(criteria),
                    candidate_profile=profile,
                    feedback_preferences=feedback_preferences or None,
                )
            except (AttributeError, TypeError, ValueError):
                continue
            if not isinstance(composed, Mapping):
                continue
            if (not isinstance(composed.get("scoring_profile"), Mapping)
                    or dict(composed["scoring_profile"]) != dict(saved_profile)):
                continue
            expected_rows = composed.get("scoring_contributions")
            if isinstance(expected_rows, list) and _rows_match(stored, expected_rows):
                expected_rows_list = expected_rows
                criteria_matched = True
                break
            profile_candidate_mismatch = True
        else:
            expected_rows_list = None
    else:
        expected_rows_list = None
    if expected_rows_list is None and profile_candidate_mismatch:
        return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False

    if expected_rows_list is None:
        for row in stored:
            expected = _expected_contribution(
                row["dimension"], row["weight"], job=job, profile=profile,
                base=base, feedback_preferences=feedback_preferences,
            )
            if expected is None:
                return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
            if row["weight"] != float(expected["weight"]):
                if row["dimension"] not in {"skills", "experience"}:
                    return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
            if row["raw_score"] != expected["raw_score"]:
                return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
            if row["provenance"] != dict(expected["provenance"]):
                return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False

    active_weight = sum(
        row["weight"] for row in stored if row["raw_score"] is not None
    )
    if active_weight:
        effective_points = 0.0
        for row in stored:
            if row["raw_score"] is None:
                continue
            expected_weighted = round(
                row["weight"] * row["raw_score"] / active_weight, 2,
            )
            if row["weighted_contribution"] == expected_weighted:
                effective_points += row["weight"] * row["raw_score"]
            elif row["weighted_contribution"] == 0 and row["raw_score"] > 0:
                # A configured threshold can zero a known positive raw score.
                pass
            else:
                return None, "MATCH_RATIONALE_CONTRIBUTIONS_INVALID", False
        expected_score = round(effective_points / active_weight, 2)
    else:
        if not _number(base.get("score")):
            return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
        expected_score = round(float(base["score"]), 2)

    if method_version == SCORING_METHOD_VERSION:
        try:
            expected_final, expected_components = apply_preferred_denial_penalty(
                job, profile, expected_score, dict(base["components"]),
                scope="selected_search",
            )
        except (AttributeError, TypeError, ValueError):
            return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
        for field in (
            "scoring_method_version", "scoring_method_scope",
            "score_before_preferred_denial", "preferred_skill_deductions",
            "preferred_skill_deduction_points",
        ):
            if components.get(field) != expected_components.get(field):
                return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
        if match.get("score") != expected_final:
            return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
    elif match.get("score") != expected_score:
        return None, "MATCH_RATIONALE_STALE_OR_UNBOUND", False
    return stored, None, criteria_matched


def _supported_skill_evidence(
    snapshot: Mapping[str, Any], components: Mapping[str, Any], fact_evidence,
) -> tuple[list[str], list[str]]:
    rows = components.get("requirements")
    job_refs: list[str] = []
    profile_refs: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or not isinstance(row.get("skill"), str):
            continue
        supporting, _, _ = _profile_skill_refs(fact_evidence, row["skill"])
        if not supporting:
            continue
        job_ref, _ = _job_skill_reference(snapshot, row["skill"], row.get("strength"))
        if job_ref is not None:
            job_refs.append(job_ref)
        profile_refs.extend(supporting)
    return job_refs, list(dict.fromkeys(profile_refs))


def _salary_job_ref(snapshot: Mapping[str, Any]) -> str | None:
    for reference in _SALARY_REFS:
        resolved = _resolve_pointer(snapshot, reference)
        if resolved is not None and resolved[0] is not None:
            return reference
    return None


def _feedback_job_ref(
    dimension: str, snapshot: Mapping[str, Any], components: Mapping[str, Any],
    fact_evidence,
) -> tuple[str | None, list[str]]:
    subdimension = FEEDBACK_SCORING_ROW_DIMENSIONS.get(dimension)
    if subdimension == "salary":
        return _salary_job_ref(snapshot), []
    if subdimension == "location":
        for reference in (
            "/canonical_job/attributes/remote_regions", "/canonical_job/remote_type",
        ):
            if _resolve_pointer(snapshot, reference) is not None:
                return reference, []
        return None, []
    if subdimension == "technology":
        job_refs, profile_refs = _supported_skill_evidence(
            snapshot, components, fact_evidence,
        )
        return (job_refs[0] if job_refs else None), profile_refs
    if subdimension == "seniority":
        reference = "/canonical_job/attributes/experience_level"
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), []
    if subdimension == "company":
        reference = "/canonical_job/company_id"
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), []
    if subdimension == "overall":
        reference = "/canonical_job/id"
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), []
    return None, []


def _contribution_evidence(
    dimension: str, snapshot: Mapping[str, Any], profile: Mapping[str, Any],
    components: Mapping[str, Any], fact_evidence,
) -> tuple[str | None, list[str], list[str]]:
    if dimension == "title":
        reference = "/canonical_job/title"
        fields = (["preferences.desired_roles"]
                  if isinstance(profile.get("preferences"), Mapping)
                  and profile["preferences"].get("desired_roles") else [])
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), [], fields
    if dimension == "salary":
        fields = (["preferences.salary_expectations"]
                  if isinstance(profile.get("preferences"), Mapping)
                  and profile["preferences"].get("salary_expectations") else [])
        return _salary_job_ref(snapshot), [], fields
    if dimension == "work_arrangement":
        reference = "/canonical_job/remote_type"
        fields = (["preferences.work_arrangements"]
                  if isinstance(profile.get("preferences"), Mapping)
                  and profile["preferences"].get("work_arrangements") else [])
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), [], fields
    if dimension == "employment_type":
        reference = "/canonical_job/attributes/employment_type"
        fields = (["preferences.employment_types"]
                  if isinstance(profile.get("preferences"), Mapping)
                  and profile["preferences"].get("employment_types") else [])
        return (reference if _resolve_pointer(snapshot, reference) is not None else None), [], fields
    if dimension == "remote_location":
        reference = next((ref for ref in (
            "/canonical_job/attributes/remote_regions", "/canonical_job/remote_type",
        ) if _resolve_pointer(snapshot, ref) is not None), None)
        fields = ["profile.contact"] if isinstance(profile.get("contact"), Mapping) else []
        return reference, [], fields
    if dimension == "experience":
        job_refs, profile_refs = _supported_skill_evidence(
            snapshot, components, fact_evidence,
        )
        return (job_refs[0] if job_refs else None), profile_refs, []
    if is_feedback_scoring_dimension(dimension):
        job_ref, profile_refs = _feedback_job_ref(
            dimension, snapshot, components, fact_evidence,
        )
        subdimension = FEEDBACK_SCORING_ROW_DIMENSIONS.get(dimension)
        fields = [f"reviewed_match_feedback.{subdimension}"] if subdimension else []
        return job_ref, profile_refs, fields
    reference = f"/canonical_job/attributes/specialized_signals/{dimension}/score"
    if _resolve_pointer(snapshot, reference) is not None:
        return reference, [], []
    parent = f"/canonical_job/attributes/specialized_signals/{dimension}"
    if _resolve_pointer(snapshot, parent) is not None:
        return parent, [], []
    return None, [], []


def _contribution_factor(
    row: Mapping[str, Any], snapshot: Mapping[str, Any], profile: Mapping[str, Any],
    components: Mapping[str, Any], fact_evidence,
) -> tuple[dict[str, Any], list[str]]:
    dimension = row["dimension"]
    label = dimension.replace("_", " ")
    raw_score = row["raw_score"]
    weighted = row["weighted_contribution"]
    if raw_score is None or row["provenance"].get("source") == "UNKNOWN":
        return {
            "dimension": dimension,
            "state": "UNKNOWN",
            "reason": "UNKNOWN_SCORING_FACTOR",
            "inference": (
                f"The selected scoring profile reports {label} as UNKNOWN; no supported "
                "evidence is available for this factor."
            ),
            "attribution": "UNKNOWN",
        }, ["MATCH_FACTOR_UNKNOWN"]
    job_ref, profile_refs, profile_fields = _contribution_evidence(
        dimension, snapshot, profile, components, fact_evidence,
    )
    if job_ref is None or _resolve_pointer(snapshot, job_ref) is None:
        return {
            "dimension": dimension,
            "state": "UNKNOWN",
            "reason": "JOB_SOURCE_EVIDENCE_UNRESOLVED",
            "inference": (
                f"The saved match lists {label}, but no matching job snapshot field "
                "could be cited."
            ),
            "attribution": "UNKNOWN",
        }, ["MATCH_FACTOR_EVIDENCE_UNRESOLVED"]
    if weighted > 0:
        state = "POSITIVE_MATCH_INFERENCE"
        effect = "a positive contribution"
    elif weighted < 0:
        state = "NEGATIVE_MATCH_INFERENCE"
        effect = "a negative contribution"
    elif raw_score == 0:
        state = "NEGATIVE_MATCH_INFERENCE"
        effect = "a zero-point mismatch"
    else:
        state = "NEUTRAL_MATCH_INFERENCE"
        effect = "no weighted contribution after the selected profile threshold"
    profile_text = ""
    if profile_refs:
        profile_text = f", profile facts {', '.join(profile_refs)}"
    elif profile_fields:
        profile_text = f", profile fields {', '.join(profile_fields)}"
    factor = {
        "dimension": dimension,
        "state": state,
        "inference": (
            f"The saved selected-search scoring records {label} with {effect} "
            f"(job source {job_ref}{profile_text}). This is an inference from the "
            "persisted scoring contribution, not a qualification judgement."
        ),
        "attribution": "INFERENCE_FROM_MATCH_CONTRIBUTION",
        "job_evidence_ref": job_ref,
    }
    if profile_refs:
        factor["profile_fact_ref"] = profile_refs[0]
        factor["profile_fact_refs"] = profile_refs
    if profile_fields:
        factor["profile_preference_fields"] = profile_fields
    return factor, []


def _selected_search_rationale(
    connection, match: Mapping[str, Any], components: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile: Mapping[str, Any],
    approved_facts: Mapping[str, Mapping[str, Any]],
    feedback_preferences: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    method_version = _method_version(components)
    if method_version is None:
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_STALE_OR_UNBOUND"]
    stored, error, criteria_matched = _validate_contributions(
        connection, components, match, snapshot, profile,
        feedback_preferences, method_version,
    )
    if error is not None or stored is None:
        return {"state": "UNKNOWN", "factors": []}, [error or "MATCH_RATIONALE_CONTRIBUTIONS_INVALID"]
    fact_evidence = [
        (fact_id, collect_positive_skill_evidence([fact], {"skill", *EXPERIENCE_KINDS}))
        for fact_id, fact in sorted(approved_facts.items())
    ]
    factors: list[dict[str, Any]] = []
    unknowns: set[str] = set()
    if not criteria_matched:
        unknowns.add("MATCH_RATIONALE_SCORING_PROFILE_UNVERIFIED")
    requirements = components.get("requirements")
    if isinstance(requirements, list) and requirements:
        ordinary, ordinary_unknowns = _ordinary_rationale(
            components, snapshot, approved_facts,
        )
        factors.extend(ordinary.get("factors", []))
        unknowns.update(ordinary_unknowns)
    for row in stored:
        if row["dimension"] == "skills":
            continue
        factor, factor_unknowns = _contribution_factor(
            row, snapshot, profile, components, fact_evidence,
        )
        factors.append(factor)
        unknowns.update(factor_unknowns)
    if not factors:
        return {"state": "UNKNOWN", "factors": []}, sorted(unknowns or {"MATCH_RATIONALE_INVALID"})
    return {
        "state": "PARTIAL" if unknowns else "READY",
        "factors": factors,
    }, sorted(unknowns)


def _persisted_rationale(
    connection, match: Mapping[str, Any], brief: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile: Mapping[str, Any],
    *, source_version: str, source_sha256: str,
    feedback_preferences: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    del source_version, source_sha256  # binding is verified from current snapshots
    scope = brief["scope"]
    if not isinstance(match, Mapping):
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_MISSING"]
    if (match.get("profile_id") != scope["profile_id"]
            or match.get("profile_version") != scope["profile_version"]
            or match.get("job_id") != scope["job_id"]):
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_STALE_OR_UNBOUND"]
    components = match.get("components")
    if not isinstance(components, Mapping):
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_INVALID"]
    binding = _binding_error(match, components, snapshot, profile)
    if binding is not None:
        return {"state": "UNKNOWN", "factors": []}, [binding]
    approved_facts, _, _ = _profile_facts(
        profile, scope["profile_id"], scope["profile_version"],
    )
    if "scoring_contributions" in components or "scoring_profile" in components:
        return _selected_search_rationale(
            connection, match, components, snapshot, profile,
            approved_facts, feedback_preferences,
        )
    return _ordinary_rationale(components, snapshot, approved_facts)


def build_persisted_job_decision_brief_complete(
    connection, profile: Mapping[str, Any], job_id: str,
    *, router: AITaskRouter | None = None,
) -> dict[str, Any]:
    """Build the current persisted brief with a source-bound match rationale."""
    brief = build_persisted_job_decision_brief(
        connection, profile, job_id, router=router,
    )
    job_row = connection.execute(
        select(m.jobs).where(m.jobs.c.id == job_id)
    ).mappings().one()
    revision = _latest_description_revision(connection, job_id)
    posting, posting_snapshot, candidate = _posting_lineage(connection, job_id, revision)
    source_snapshot = {
        "canonical_job": dict(job_row),
        "description_revision": revision,
        "posting": posting,
        "posting_snapshot": posting_snapshot,
        "posting_candidate": candidate,
    }
    snapshot, source_version, _ = _validate_source_snapshot(source_snapshot)
    source_sha256 = _digest(snapshot)
    if (brief["scope"]["source_version"] != source_version
            or brief["scope"]["source_sha256"] != source_sha256):
        return brief
    profile_snapshot = deepcopy(dict(profile))
    match = _current_match(
        connection, brief["scope"]["profile_id"], brief["scope"]["profile_version"], job_id,
    )
    feedback_preferences = list_feedback_preferences_on(
        connection, brief["scope"]["profile_id"],
    )["items"]
    rationale, rationale_unknowns = _persisted_rationale(
        connection, match, brief, snapshot, profile_snapshot,
        source_version=source_version, source_sha256=source_sha256,
        feedback_preferences=feedback_preferences,
    )
    result = deepcopy(brief)
    result["match_rationale"] = rationale
    retained_unknowns = [
        code for code in result.get("unknowns", [])
        if not (isinstance(code, str) and code.startswith(_RATIONALE_UNKNOWN_PREFIXES))
    ]
    result["unknowns"] = sorted(set(retained_unknowns + list(rationale_unknowns)))
    result["content_sha256"] = _digest({
        key: value for key, value in result.items() if key != "content_sha256"
    })
    return result
