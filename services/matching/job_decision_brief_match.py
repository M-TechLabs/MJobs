"""Complete persisted decision briefs with source-bound match rationale (MJ-REF-053).

The original brief projection accepts a match snapshot only when it carries the
exact source lineage. Persisted ordinary match rows instead store deterministic
coverage components. This read-only completion verifies that those components
still describe the current canonical job and profile snapshot, then states each
factor as an inference cited to the job field and approved profile facts. A
stale, partial, or legacy row stays UNKNOWN; no stored prose is copied and no
qualification is invented.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from sqlalchemy import select

from packages.persistence import models as m
from services.discovery.matching import (
    LEGACY_SCORING_METHOD_VERSION,
    SCORING_METHOD_VERSION,
    build_explanation,
)
from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.job_decision_brief import (
    _digest,
    _match_rationale,
    _profile_facts,
    _resolve_pointer,
    _validate_source_snapshot,
)
from services.matching.job_decision_brief_projection import (
    _current_match,
    _latest_description_revision,
    _posting_lineage,
    _profile_snapshot,
    build_persisted_job_decision_brief,
)
from services.matching.skill_evidence import (
    EXPERIENCE_KINDS,
    collect_positive_skill_evidence,
)


_MAX_ROWS = 200
_RATIONALE_UNKNOWN_PREFIXES = ("MATCH_RATIONALE_", "MATCH_FACTOR_")
_STRUCTURED_FIELDS = (
    ("required_skills", "REQUIRED"),
    ("preferred_skills", "PREFERRED"),
    ("nice_to_have_skills", "NICE_TO_HAVE"),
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


def _binding_error(
    match: Mapping[str, Any], components: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile_snapshot: Mapping[str, Any],
) -> str | None:
    method_version = components.get("scoring_method_version")
    if method_version is None:
        method_version = LEGACY_SCORING_METHOD_VERSION
    if method_version not in {LEGACY_SCORING_METHOD_VERSION, SCORING_METHOD_VERSION}:
        return "MATCH_RATIONALE_STALE_OR_UNBOUND"
    expected = build_explanation(
        snapshot["canonical_job"], profile_snapshot,
        scoring_method_version=method_version,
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
        if conflicting or row.get("evidence_reason") == "CONFLICTING_APPROVED_EVIDENCE":
            unknowns.add("MATCH_FACTOR_PROFILE_EVIDENCE_CONFLICT")
            refs = conflicting or supporting
            factors.append({
                "dimension": "skills",
                "skill": display_skill,
                "state": "UNKNOWN",
                "reason": "CONFLICTING_APPROVED_PROFILE_EVIDENCE",
                "inference": (
                    f"Approved profile facts conflict about {display_skill}; review them "
                    f"(job source {job_ref}"
                    + (f", profile facts {', '.join(refs)}" if refs else "")
                    + ")."
                ),
                "job_evidence_ref": job_ref,
                "profile_fact_ref": refs[0] if refs else None,
                "profile_fact_refs": refs,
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


def _persisted_rationale(
    match: Mapping[str, Any], brief: Mapping[str, Any],
    snapshot: Mapping[str, Any], profile_snapshot: Mapping[str, Any],
    *, source_version: str, source_sha256: str,
) -> tuple[dict[str, Any], list[str]]:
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
    binding = _binding_error(match, components, snapshot, profile_snapshot)
    if binding is not None:
        return {"state": "UNKNOWN", "factors": []}, [binding]
    approved_facts, _, _ = _profile_facts(
        profile_snapshot, scope["profile_id"], scope["profile_version"],
    )
    contributions = components.get("scoring_contributions")
    if isinstance(contributions, list) and contributions:
        bound_match = {
            **match,
            "source_version": source_version,
            "source_sha256": source_sha256,
        }
        return _match_rationale(
            bound_match,
            profile_id=scope["profile_id"],
            profile_version=scope["profile_version"],
            job_id=scope["job_id"],
            source_snapshot=snapshot,
            source_version=source_version,
            source_sha256=source_sha256,
            approved_facts=approved_facts,
        )
    return _ordinary_rationale(components, snapshot, approved_facts)


def build_persisted_job_decision_brief_complete(
    connection, profile: Mapping[str, Any], job_id: str,
) -> dict[str, Any]:
    """Build the current persisted brief with a source-bound match rationale."""
    brief = build_persisted_job_decision_brief(connection, profile, job_id)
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
    profile_snapshot = _profile_snapshot(profile)
    match = _current_match(
        connection, brief["scope"]["profile_id"], brief["scope"]["profile_version"], job_id,
    )
    rationale, rationale_unknowns = _persisted_rationale(
        match, brief, snapshot, profile_snapshot,
        source_version=source_version, source_sha256=source_sha256,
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
