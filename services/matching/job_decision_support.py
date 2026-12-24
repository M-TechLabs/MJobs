"""Fit, gaps, risks and next actions for one decision brief (MJ-REF-053).

The assessment compares only the posting's explicit structured skill lists with
approved, current-version career facts. Each result is an inference that cites
the job field and, when evidenced, the profile facts. A skill without evidence
is reported as not evidenced, never as a skill the candidate lacks. Free-text
requirements are listed for the user to read and are not judged. There is no
score or overall pursue/skip verdict, and next actions are advisory text.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from services.discovery.skill_taxonomy import canonical_skill_id
from services.matching.skill_evidence import EXPERIENCE_KINDS, collect_positive_skill_evidence


STRUCTURED_SKILL_EVIDENCE = frozenset({
    "structured_requirements", "structured_required_skills",
})
STRUCTURED_REQUIREMENT_FIELDS = (
    ("required_skills", "REQUIRED"),
    ("preferred_skills", "PREFERRED"),
    ("nice_to_have_skills", "NICE_TO_HAVE"),
)
_EVIDENCE_KINDS = {"skill", *EXPERIENCE_KINDS}
_MAX_SKILLS = 200
_ACTIONS = {
    "CHECK_UNEVIDENCED_SKILLS":
        "Check these skills against your records; add a profile fact only if it is true.",
    "RESOLVE_CONFLICTING_PROFILE_FACTS":
        "Review the approved profile facts that disagree about these skills.",
    "CONFIRM_COMPENSATION": "Confirm pay with the employer; the captured posting does not state it.",
    "RESOLVE_COMPENSATION_CONFLICT":
        "Confirm which pay figure is current; the captured sources disagree.",
    "CHECK_STATED_CONDITIONS": "Confirm you can meet the conditions quoted from the posting.",
    "READ_FULL_DESCRIPTION":
        "Read the full posting; parts of it were not assessed automatically.",
}


def _structured_skills(job: Mapping[str, Any]) -> tuple[list[tuple[str, str, str]], list[str]]:
    attributes = job.get("attributes")
    if (not isinstance(attributes, Mapping)
            or attributes.get("skill_evidence") not in STRUCTURED_SKILL_EVIDENCE):
        return [], []
    rows: list[tuple[str, str, str]] = []
    problems: set[str] = set()
    seen: set[str] = set()
    for field, strength in STRUCTURED_REQUIREMENT_FIELDS:
        values = attributes.get(field)
        if values is None:
            continue
        if not isinstance(values, list):
            problems.add("STRUCTURED_REQUIREMENT_INVALID")
            continue
        for index, value in enumerate(values):
            if not isinstance(value, str) or not value.strip():
                problems.add("STRUCTURED_REQUIREMENT_INVALID")
                continue
            key = canonical_skill_id(value) or value.strip().casefold()
            # Strongest list wins when a posting repeats a skill.
            if key in seen:
                continue
            if len(rows) >= _MAX_SKILLS:
                problems.add("STRUCTURED_REQUIREMENTS_TRUNCATED")
                return rows, sorted(problems)
            seen.add(key)
            rows.append((value.strip(), strength,
                         f"/canonical_job/attributes/{field}/{index}"))
    return rows, sorted(problems)


def _skill_ids(evidence: Mapping[str, Any]) -> set[str]:
    return {identifier for identifier in map(canonical_skill_id, evidence["labels"]) if identifier}


def _assess(rows, approved_facts: Mapping[str, Mapping[str, Any]]):
    facts = [approved_facts[key] for key in sorted(approved_facts)]
    combined = collect_positive_skill_evidence(facts, _EVIDENCE_KINDS)
    per_fact = [(fact["fact_id"], collect_positive_skill_evidence([fact], _EVIDENCE_KINDS))
                for fact in facts]
    supported = _skill_ids(combined)
    fit: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for skill, strength, job_ref in rows:
        identifier = canonical_skill_id(skill)
        folded = skill.casefold()
        conflicting = identifier is not None and identifier in combined["conflicting_ids"]
        evidenced = not conflicting and (
            identifier in supported if identifier else folded in combined["exact"])
        refs = [
            f"career_facts:{fact_id}" for fact_id, evidence in per_fact
            if (identifier is not None and identifier in
                _skill_ids(evidence) | set(evidence["conflicting_ids"])
                | set(evidence["explicit_denial_ids"]))
            or folded in evidence["exact"]
        ]
        row = {"skill": skill, "strength": strength, "job_evidence_ref": job_ref,
               "attribution": "INFERENCE"}
        if evidenced:
            fit.append({**row, "status": "EVIDENCED_IN_APPROVED_PROFILE",
                        "profile_evidence_refs": refs, "decision_effect": "SUPPORTS_PURSUE"})
        elif conflicting:
            gaps.append({**row, "status": "CONFLICTING_PROFILE_EVIDENCE",
                         "profile_evidence_refs": refs, "decision_effect": "NEEDS_REVIEW"})
        else:
            gaps.append({**row, "status": "NOT_EVIDENCED_IN_APPROVED_PROFILE",
                         "profile_evidence_refs": [],
                         "decision_effect": "SUPPORTS_SKIP" if strength == "REQUIRED" else "NEUTRAL"})
    return fit, gaps


def build_decision_support(*, job: Mapping[str, Any],
                           approved_facts: Mapping[str, Mapping[str, Any]],
                           requirements: list[dict[str, Any]],
                           risks: list[dict[str, Any]],
                           compensation: Mapping[str, Any],
                           incomplete_source: bool) -> dict[str, Any]:
    """Assess an already validated snapshot; fail closed without both sides."""
    rows, problems = _structured_skills(job)
    blockers = []
    if not rows:
        blockers.append("STRUCTURED_REQUIREMENTS_MISSING")
    if not approved_facts:
        blockers.append("APPROVED_PROFILE_FACTS_MISSING")
    fit, gaps = ([], []) if blockers else _assess(rows, approved_facts)
    unassessed = [
        {"text": row["text"], "evidence_ref": row["evidence_ref"],
         "reason": "FREE_TEXT_NOT_AUTOMATICALLY_ASSESSED"}
        for row in requirements if row.get("strength_attribution") != "STRUCTURED_FIELD"
    ]

    flagged = [{"code": "STATED_CONDITION", "evidence_refs": [row["evidence_ref"]],
                "text": row["text"], "attribution": "SOURCE_FACT"} for row in risks]
    pay_state = compensation["state"]
    pay_refs = [source[field]["ref"] for source in compensation["sources"]
                for field in ("minimum", "maximum", "currency", "period")]
    if pay_state != "KNOWN":
        flagged.append({"code": f"COMPENSATION_{pay_state}", "evidence_refs": pay_refs,
                        "attribution": "INFERENCE"})

    actions: list[dict[str, Any]] = []

    def act(code: str, refs: list[str]) -> None:
        actions.append({"code": code, "action": _ACTIONS[code],
                        "evidence_refs": list(dict.fromkeys(refs))})

    unevidenced = [row["job_evidence_ref"] for row in gaps
                   if row["status"] == "NOT_EVIDENCED_IN_APPROVED_PROFILE"]
    conflicted = [row["job_evidence_ref"] for row in gaps
                  if row["status"] == "CONFLICTING_PROFILE_EVIDENCE"]
    if unevidenced:
        act("CHECK_UNEVIDENCED_SKILLS", unevidenced)
    if conflicted:
        act("RESOLVE_CONFLICTING_PROFILE_FACTS", conflicted)
    if pay_state == "UNKNOWN":
        act("CONFIRM_COMPENSATION", [])
    elif pay_state == "CONFLICT":
        act("RESOLVE_COMPENSATION_CONFLICT", pay_refs)
    if risks:
        act("CHECK_STATED_CONDITIONS", [row["evidence_ref"] for row in risks])
    if blockers or unassessed or problems or incomplete_source:
        act("READ_FULL_DESCRIPTION", [row["evidence_ref"] for row in unassessed])

    return {
        "state": "INSUFFICIENT_EVIDENCE" if blockers else "ASSESSED",
        "limitations": sorted(set(blockers + problems)),
        "fit": fit,
        "gaps": gaps,
        "unassessed_requirements": unassessed,
        "risks": flagged,
        "next_actions": actions,
    }
