"""Deterministic, version-bound per-job decision briefs (MJ-REF-053).

The read-only route in ``apps/api/job_decision_brief.py`` (mounted in
``apps/api/main.py``) supplies, in one read snapshot, the persisted canonical
job, description
revision, posting, posting snapshot, current profile, and persisted match row.
The source contract mirrors ``packages.persistence.models`` and
``services.discovery.lifecycle.capture_revision``. ``source_version`` is
derived here from the job/revision/posting/snapshot identities and hashes, not
accepted from the caller. Evidence references are JSON Pointers into those
exact persisted objects (or exact ``career_facts.fact_id`` values). A citation
must resolve and its displayed text/value must equal the resolved source field.
Persist ``scope`` and ``content_sha256`` immutably; any source/profile change
changes the identity. This service treats external text as data; the default
summary is deterministic and extractive, and an explicitly injected
job-parsing router may request quote-only selection with deterministic fallback.

Match explanations are inferences from persisted scoring contributions. A
positive candidate-fit inference is shown only when its reference resolves to
a verified, user-approved fact from the same profile version. Missing or
unresolvable proof becomes UNKNOWN; it is never promoted to a qualification.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import math
from typing import Any

from services.ai.tasks import AITaskRouter
from services.matching.job_decision_support import build_decision_support
from services.matching.job_description_summary import summarize_job_description


_MAX_ID = 200
_MAX_ROWS = 200
_MAX_TEXT = 4000
_SOURCE_ROOTS = ("/canonical_job/", "/description_revision/", "/posting_snapshot/raw/")


class JobDecisionBriefInputError(ValueError):
    """An input is outside the exact-snapshot brief contract."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise JobDecisionBriefInputError("SNAPSHOT_NOT_CANONICAL_JSON") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _identifier(value: Any) -> str:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > _MAX_ID):
        raise JobDecisionBriefInputError("SCOPE_INVALID")
    return value


def _resolve_pointer(root: Mapping[str, Any], reference: Any) -> tuple[Any, str] | None:
    if not isinstance(reference, str) or not reference.startswith(_SOURCE_ROOTS):
        return None
    current: Any = root
    try:
        for token in reference[1:].split("/"):
            cursor = 0
            while cursor < len(token):
                if token[cursor] == "~":
                    if cursor + 1 >= len(token) or token[cursor + 1] not in "01":
                        return None
                    cursor += 2
                else:
                    cursor += 1
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(current, Mapping) and token in current:
                current = current[token]
            elif isinstance(current, list):
                if (token == "0"):
                    index = 0
                elif (token and "1" <= token[0] <= "9"
                      and all("0" <= character <= "9" for character in token)):
                    if not current:
                        return None
                    maximum = str(len(current) - 1)
                    if len(token) > len(maximum) or (len(token) == len(maximum) and token > maximum):
                        return None
                    index = int(token)
                else:
                    return None
                if index >= len(current):
                    return None
                current = current[index]
            else:
                return None
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return current, reference


def _validate_source_snapshot(snapshot: Any) -> tuple[Mapping[str, Any], str, list[str]]:
    if not isinstance(snapshot, Mapping):
        raise JobDecisionBriefInputError("SNAPSHOT_INVALID")
    job = snapshot.get("canonical_job")
    revision = snapshot.get("description_revision")
    posting = snapshot.get("posting")
    posting_snapshot = snapshot.get("posting_snapshot")
    if not all(isinstance(row, Mapping) for row in (job, revision, posting, posting_snapshot)):
        raise JobDecisionBriefInputError("SOURCE_LINEAGE_INCOMPLETE")
    job_id = _identifier(job.get("id"))
    if (revision.get("job_id") != job_id or posting.get("job_id") != job_id
            or posting_snapshot.get("posting_id") != posting.get("id")):
        raise JobDecisionBriefInputError("SOURCE_LINEAGE_MISMATCH")
    description = revision.get("description")
    description_hash = revision.get("description_hash")
    snapshot_hash = posting_snapshot.get("sha256")
    if (not isinstance(description, str) or not isinstance(description_hash, str)
            or hashlib.sha256(description.encode("utf-8")).hexdigest() != description_hash
            or job.get("description") != description
            or not isinstance(snapshot_hash, str)
            or _digest(posting_snapshot.get("raw")) != snapshot_hash):
        raise JobDecisionBriefInputError("SOURCE_SNAPSHOT_HASH_MISMATCH")
    candidate = snapshot.get("posting_candidate")
    if revision.get("candidate_id") is not None and candidate is None:
        raise JobDecisionBriefInputError("SOURCE_CANDIDATE_LINEAGE_INCOMPLETE")
    if candidate is not None and (
            not isinstance(candidate, Mapping) or candidate.get("id") != revision.get("candidate_id")
            or candidate.get("posting_id") != posting.get("id")
            or candidate.get("posting_snapshot_id") != posting_snapshot.get("id")):
        raise JobDecisionBriefInputError("SOURCE_CANDIDATE_LINEAGE_MISMATCH")
    salary = revision.get("salary")
    remote = revision.get("remote_policy")
    if not isinstance(salary, Mapping) or not isinstance(remote, Mapping):
        raise JobDecisionBriefInputError("SOURCE_REVISION_INVALID")
    location = revision.get("location")
    expected_material_hash = _digest({
        "description": " ".join(description.split()),
        "salary": dict(salary),
        "location": " ".join(location.split()) if isinstance(location, str) else None,
        "remote_policy": dict(remote),
    })
    if revision.get("material_hash") != expected_material_hash:
        raise JobDecisionBriefInputError("SOURCE_MATERIAL_HASH_MISMATCH")
    lineage = {
        "job_id": job_id,
        "description_revision_id": revision.get("id"),
        "description_sequence": revision.get("sequence"),
        "description_hash": description_hash,
        "material_hash": revision.get("material_hash"),
        "posting_id": posting.get("id"),
        "posting_snapshot_id": posting_snapshot.get("id"),
        "posting_snapshot_sha256": snapshot_hash,
        "posting_candidate_id": candidate.get("id") if isinstance(candidate, Mapping) else None,
    }
    if (not isinstance(lineage["description_revision_id"], str)
            or type(lineage["description_sequence"]) is not int
            or not isinstance(lineage["material_hash"], str)
            or not isinstance(lineage["posting_id"], str)
            or not isinstance(lineage["posting_snapshot_id"], str)):
        raise JobDecisionBriefInputError("SOURCE_LINEAGE_INCOMPLETE")
    return snapshot, _digest(lineage), [job_id]


def _resolve_quote(snapshot: Mapping[str, Any], row: Any, *, field: str) -> tuple[dict[str, Any] | None, str | None]:
    if (not isinstance(row, Mapping) or not isinstance(row.get("text"), str)
            or not row["text"].strip() or len(row["text"]) > _MAX_TEXT):
        return None, f"{field.upper()}_ROW_INVALID"
    resolved = _resolve_pointer(snapshot, row.get("evidence_ref"))
    if resolved is None:
        return None, f"{field.upper()}_EVIDENCE_UNRESOLVED"
    source_value, reference = resolved
    quote = row["text"].strip()
    if not isinstance(source_value, str) or quote not in source_value:
        return None, f"{field.upper()}_QUOTE_MISMATCH"
    result = {"text": quote, "source": reference, "evidence_ref": reference,
              "attribution": "SOURCE_FACT"}
    if field == "requirements":
        # Do not accept a caller's required/preferred label as evidence. The
        # structured skills lists are the existing explicit contract; description
        # prose strength remains an explicitly labelled inference.
        tokens = reference.split("/")
        attributes = snapshot["canonical_job"].get("attributes", {})
        structured_fields = {
            "required_skills": "REQUIRED",
            "preferred_skills": "PREFERRED",
            "nice_to_have_skills": "NICE_TO_HAVE",
        }
        structured_strength = (
            structured_fields.get(tokens[-2]) if len(tokens) >= 5 else None
        )
        is_structured = (
            structured_strength is not None
            and isinstance(attributes, Mapping)
            and attributes.get("skill_evidence") in {
                "structured_requirements", "structured_required_skills",
            }
        )
        if is_structured:
            if "strength" in row and row["strength"] != structured_strength:
                return None, "REQUIREMENT_STRENGTH_MISMATCH"
            result.update(strength=structured_strength,
                          strength_attribution="STRUCTURED_FIELD")
        else:
            from services.matching.requirement_strength import classify_strength_from_clause
            strength = classify_strength_from_clause(quote)
            result.update(strength=strength,
                          strength_attribution="INFERENCE" if strength != "UNKNOWN" else "UNKNOWN")
            if "strength" in row and row["strength"] != strength:
                return None, "REQUIREMENT_STRENGTH_MISMATCH"
    return result, None


def _source_rows(snapshot: Mapping[str, Any], value: Any, *, field: str) -> tuple[list[dict[str, Any]], list[str]]:
    if value is None:
        return [], [f"{field.upper()}_MISSING"]
    if not isinstance(value, list) or len(value) > _MAX_ROWS:
        return [], [f"{field.upper()}_INVALID"]
    rows: list[dict[str, Any]] = []
    unknowns: list[str] = []
    for item in value:
        row, reason = _resolve_quote(snapshot, item, field=field)
        if row is None:
            unknowns.append(reason or f"{field.upper()}_UNKNOWN")
        else:
            rows.append(row)
    return rows, sorted(set(unknowns))


def _salary_values(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    candidates = []
    revision = snapshot["description_revision"].get("salary")
    if isinstance(revision, Mapping):
        candidates.append((revision, "/description_revision/salary", "DESCRIPTION_REVISION"))
    job = snapshot["canonical_job"]
    attributes = job.get("attributes")
    if isinstance(attributes, Mapping) and any(
            key in attributes for key in ("salary_min", "salary_max", "salary_currency", "salary_period")):
        candidates.append((attributes, "/canonical_job/attributes", "CANONICAL_JOB"))
    for data, pointer, source in candidates:
        minimum = data.get("min", data.get("salary_min"))
        maximum = data.get("max", data.get("salary_max"))
        currency = data.get("currency", data.get("salary_currency"))
        period = data.get("period", data.get("salary_period"))
        if (minimum is not None and not _valid_money(minimum)
                or maximum is not None and not _valid_money(maximum)
                or minimum is not None and maximum is not None and minimum > maximum
                or not isinstance(currency, str) or not currency.strip()
                or not isinstance(period, str) or not period.strip() or period.upper() == "UNKNOWN"
                or (minimum is None and maximum is None)):
            continue
        fields = {
            "minimum": {"value": minimum, "ref": f"{pointer}/{ 'min' if 'min' in data else 'salary_min'}"},
            "maximum": {"value": maximum, "ref": f"{pointer}/{ 'max' if 'max' in data else 'salary_max'}"},
            "currency": {"value": currency, "ref": f"{pointer}/{ 'currency' if 'currency' in data else 'salary_currency'}"},
            "period": {"value": period, "ref": f"{pointer}/{ 'period' if 'period' in data else 'salary_period'}"},
        }
        # Every displayed value must resolve to the identical leaf in the
        # persisted snapshot; no tuple-supplied citation is trusted.
        if any(_resolve_pointer(snapshot, field["ref"]) is None
               or _resolve_pointer(snapshot, field["ref"])[0] != field["value"]
               for field in fields.values()):
            continue
        sources.append({"source": source, **fields})
    return sources


def _valid_money(value: Any) -> bool:
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _compensation(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    values = _salary_values(snapshot)
    if not values:
        return {"state": "UNKNOWN", "sources": []}
    signatures = {(row["minimum"]["value"], row["maximum"]["value"],
                   row["currency"]["value"].upper(), row["period"]["value"].upper()) for row in values}
    if len(signatures) != 1:
        return {"state": "CONFLICT", "sources": values}
    first = values[0]
    return {"state": "KNOWN", "minimum": first["minimum"]["value"],
            "maximum": first["maximum"]["value"], "currency": first["currency"]["value"],
            "period": first["period"]["value"], "sources": values}


def _profile_facts(profile: Mapping[str, Any], profile_id: str,
                   profile_version: str) -> tuple[dict[str, Mapping[str, Any]], list[dict[str, Any]], list[str]]:
    if (profile.get("id", profile.get("profile_id")) != profile_id
            or profile.get("version") != profile_version):
        raise JobDecisionBriefInputError("PROFILE_VERSION_MISMATCH")
    facts = profile.get("facts")
    if not isinstance(facts, list):
        return {}, [], ["APPROVED_PROFILE_FACTS_MISSING"]
    by_id: dict[str, Mapping[str, Any]] = {}
    projected = []
    for fact in facts:
        if not isinstance(fact, Mapping):
            continue
        if (fact.get("profile_id") != profile_id or fact.get("version") != profile_version
                or fact.get("verified") is not True or fact.get("user_approved") is not True):
            continue
        fact_id, text, source = fact.get("fact_id"), fact.get("text"), fact.get("source")
        if (not isinstance(fact_id, str) or not fact_id.strip() or not isinstance(text, str)
                or not text.strip() or not isinstance(source, str) or not source.strip()):
            continue
        if fact_id in by_id:
            return {}, [], ["APPROVED_PROFILE_FACT_ID_CONFLICT"]
        by_id[fact_id] = fact
        projected.append({"fact_id": fact_id, "text": text.strip(), "source": source.strip(),
                          "evidence_ref": f"career_facts:{fact_id}", "attribution": "APPROVED_PROFILE_FACT"})
    projected.sort(key=lambda row: row["fact_id"])
    return by_id, projected, []


def _fact_supports_job_skill(fact: Mapping[str, Any], job: Mapping[str, Any]) -> bool:
    from services.discovery.skill_taxonomy import canonical_skill_id
    from services.matching.skill_evidence import EXPERIENCE_KINDS, collect_positive_skill_evidence

    if fact.get("kind") not in {"skill", *EXPERIENCE_KINDS}:
        return False
    evidence = collect_positive_skill_evidence([fact], {"skill", *EXPERIENCE_KINDS})
    candidate_skills = {canonical_skill_id(label) for label in evidence["labels"]}
    exact = evidence["exact"]
    candidate_skills.update(identifier for identifier in
                            (canonical_skill_id(value) for value in exact) if identifier)
    job_skills = job.get("skills")
    target_skills = {canonical_skill_id(value) for value in job_skills
                     if isinstance(value, str)} if isinstance(job_skills, (list, tuple)) else set()
    return bool((candidate_skills - {None}) & (target_skills - {None}))


def _match_rationale(match: Any, *, profile_id: str, profile_version: str,
                     job_id: str, source_snapshot: Mapping[str, Any], source_version: str,
                     source_sha256: str, approved_facts: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(match, Mapping):
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_MISSING"]
    if (match.get("profile_id") != profile_id or match.get("profile_version") != profile_version
            or match.get("job_id") != job_id or match.get("source_version") != source_version
            or match.get("source_sha256") != source_sha256):
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_STALE_OR_UNBOUND"]
    components = match.get("components")
    contributions = components.get("scoring_contributions") if isinstance(components, Mapping) else None
    if not isinstance(contributions, list) or not contributions or len(contributions) > _MAX_ROWS:
        return {"state": "UNKNOWN", "factors": []}, ["MATCH_RATIONALE_INVALID"]
    factors: list[dict[str, Any]] = []
    unknowns: list[str] = []
    for contribution in contributions:
        if not isinstance(contribution, Mapping) or not isinstance(contribution.get("dimension"), str):
            unknowns.append("MATCH_FACTOR_INVALID")
            continue
        dimension = contribution["dimension"]
        provenance = contribution.get("provenance")
        ref = provenance.get("evidence_ref") if isinstance(provenance, Mapping) else None
        raw_score = contribution.get("raw_score")
        weighted = contribution.get("weighted_contribution")
        if raw_score is None or weighted is None:
            factors.append({"dimension": dimension, "state": "UNKNOWN", "attribution": "UNKNOWN"})
            unknowns.append("MATCH_FACTOR_UNKNOWN")
            continue
        if (type(raw_score) not in (int, float) or type(weighted) not in (int, float)
                or not math.isfinite(raw_score) or not math.isfinite(weighted)
                or not 0 <= raw_score <= 100 or not -100 <= weighted <= 100):
            unknowns.append("MATCH_FACTOR_INVALID")
            continue
        if isinstance(ref, str) and ref in approved_facts:
            fact = approved_facts[ref]
            if (dimension not in {"skills", "experience"}
                    or not _fact_supports_job_skill(fact, source_snapshot["canonical_job"])):
                factors.append({"dimension": dimension, "state": "UNKNOWN",
                                "reason": "APPROVED_FACT_DOES_NOT_SUPPORT_JOB_SKILL",
                                "attribution": "UNKNOWN"})
                unknowns.append("MATCH_FACTOR_PROFILE_FIT_UNRESOLVED")
                continue
            if weighted == 0:
                factors.append({"dimension": dimension, "state": "UNKNOWN",
                                "reason": "ZERO_WEIGHTED_CONTRIBUTION_IS_NEUTRAL",
                                "attribution": "UNKNOWN"})
                unknowns.append("MATCH_FACTOR_ZERO_NEUTRAL")
                continue
            state = "POSITIVE_MATCH_INFERENCE" if weighted > 0 else "NEGATIVE_MATCH_INFERENCE"
            factors.append({"dimension": dimension, "state": state,
                            "inference": "Persisted match contribution interpreted against this approved profile fact.",
                            "profile_fact_ref": f"career_facts:{ref}",
                            "profile_fact_text": fact["text"],
                            "attribution": "INFERENCE_FROM_APPROVED_PROFILE_FACT"})
            continue
        resolved = _resolve_pointer(source_snapshot, ref)
        if resolved is not None:
            # A job-side citation alone cannot establish candidate qualification.
            factors.append({"dimension": dimension, "state": "UNKNOWN",
                            "reason": "JOB_SOURCE_ALONE_DOES_NOT_PROVE_PROFILE_QUALIFICATION",
                            "source_ref": resolved[1], "attribution": "UNKNOWN"})
            unknowns.append("MATCH_FACTOR_PROFILE_EVIDENCE_MISSING")
            continue
        factors.append({"dimension": dimension, "state": "UNKNOWN", "attribution": "UNKNOWN"})
        unknowns.append("MATCH_FACTOR_EVIDENCE_UNRESOLVED")
    return {"state": "PARTIAL" if unknowns else "READY", "factors": factors}, sorted(set(unknowns))


def build_job_decision_brief(*, source_snapshot: Mapping[str, Any],
                             profile_snapshot: Mapping[str, Any],
                             profile_id: str, profile_version: str,
                             match_snapshot: Mapping[str, Any] | None = None,
                             responsibilities: list[dict[str, Any]] | None = None,
                             requirements: list[dict[str, Any]] | None = None,
                             risks: list[dict[str, Any]] | None = None,
                             truncated_sections: list[str] | None = None,
                             router: AITaskRouter | None = None) -> dict[str, Any]:
    """Build a brief from exact persisted source rows and profile facts.

    Quote inputs are ``{text, evidence_ref}`` with RFC 6901 pointers into the
    persisted source envelope. Responsibilities, requirements, and risks are
    omitted when their reference does not resolve to a string containing the
    exact displayed quote. Salary is read directly from persisted revision/job
    fields. Match input must be a persisted match row bound to the exact
    ``source_version`` and ``source_sha256``; current match rows lacking this
    lineage are represented as UNKNOWN.
    """
    snapshot, source_version, job_ids = _validate_source_snapshot(source_snapshot)
    job_id = job_ids[0]
    profile_id = _identifier(profile_id)
    profile_version = _identifier(profile_version)
    source_sha256 = _digest(snapshot)
    profile_by_id, approved_facts, profile_unknowns = _profile_facts(
        profile_snapshot, profile_id, profile_version)
    responsibility_rows, responsibility_unknowns = _source_rows(
        snapshot, responsibilities, field="responsibilities")
    requirement_rows, requirement_unknowns = _source_rows(snapshot, requirements, field="requirements")
    risk_rows, risk_unknowns = _source_rows(snapshot, risks, field="risks")
    rationale, rationale_unknowns = _match_rationale(
        match_snapshot, profile_id=profile_id, profile_version=profile_version,
        job_id=job_id, source_snapshot=snapshot, source_version=source_version,
        source_sha256=source_sha256, approved_facts=profile_by_id)
    truncated = [f"{section.upper()}_TRUNCATED" for section in truncated_sections or []]
    unknowns = sorted(set(profile_unknowns + responsibility_unknowns + requirement_unknowns
                          + risk_unknowns + rationale_unknowns + truncated))
    job = snapshot["canonical_job"]
    scope = {"job_id": job_id, "source_version": source_version,
             "source_sha256": source_sha256, "profile_id": profile_id,
             "profile_version": profile_version}
    compensation = _compensation(snapshot)
    revision = snapshot["description_revision"]
    content = {
        "title": job.get("title") if isinstance(job.get("title"), str) else None,
        "summary": summarize_job_description(
            revision["description"], description_sha256=revision["description_hash"],
            router=router),
        "responsibilities": responsibility_rows,
        "requirements": requirement_rows,
        "compensation": compensation,
        "risks": risk_rows,
        "unknowns": unknowns,
        "approved_profile_facts": approved_facts,
        "match_rationale": rationale,
        "decision_support": build_decision_support(
            job=job, approved_facts=profile_by_id, requirements=requirement_rows,
            risks=risk_rows, compensation=compensation,
            incomplete_source=bool(truncated)),
    }
    result = {"schema_version": 3, "scope": scope, **content}
    result["content_sha256"] = _digest(result)
    return deepcopy(result)
