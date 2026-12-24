"""Match Components Engine (MJ-REQ-113).

Authoritative requirement:
"Score dimensions may include:
title similarity
required skills
preferred skills
experience
education
certifications
remote/location
salary
employment type
industry
company preference
negative requirements"

This module evaluates all 12 score dimensions with mathematical rigor,
honest UNKNOWN semantics, dynamic denominator scaling, and transparent explanations.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite
import re
from typing import Any, Literal, TypedDict

from services.discovery.skill_taxonomy import canonical_skill_id, extract_skills
from services.discovery.requirement_parsers import parse_experience_requirements
from services.discovery.search_semantics import normalize_title, parse_salary
from services.matching.skill_evidence import (
    classify_skill_fact,
    has_denial_or_aspiration,
)
from services.matching.feedback_scoring import feedback_contribution_rows


MATCH_DIMENSIONS = (
    "title_similarity",
    "required_skills",
    "preferred_skills",
    "experience",
    "education",
    "certifications",
    "remote_location",
    "salary",
    "employment_type",
    "industry",
    "company_preference",
    "negative_requirements",
)

DimensionName = Literal[
    "title_similarity",
    "required_skills",
    "preferred_skills",
    "experience",
    "education",
    "certifications",
    "remote_location",
    "salary",
    "employment_type",
    "industry",
    "company_preference",
    "negative_requirements",
]

DEFAULT_DIMENSION_WEIGHTS: dict[DimensionName, float] = {
    "title_similarity": 15.0,
    "required_skills": 20.0,
    "preferred_skills": 10.0,
    "experience": 15.0,
    "education": 5.0,
    "certifications": 5.0,
    "remote_location": 10.0,
    "salary": 10.0,
    "employment_type": 5.0,
    "industry": 5.0,
    "company_preference": 0.0,  # Advisory preference
    "negative_requirements": 0.0,  # Gate / penalty dimension
}


class DimensionContribution(TypedDict):
    dimension: DimensionName
    label: str
    weight: float
    raw_score: float | None
    weighted_contribution: float | None
    status: Literal["KNOWN", "UNKNOWN"]
    explanation: str
    provenance: dict[str, Any]


class MatchComponentsResult(TypedDict):
    score: float | None
    coverage_percent: float
    dimensions: list[DimensionContribution]
    known_dimensions: list[str]
    unknown_dimensions: list[str]
    negative_signals_triggered: list[str]
    advisory: bool


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text or "").casefold()))


def _jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return round(100.0 * intersection / union, 2) if union else 0.0


def _contains_bounded_term(text: str, term: str) -> bool:
    cleaned = term.strip().strip(",;:").casefold()
    if not cleaned:
        return False
    pattern = rf"(?<![a-z0-9]){re.escape(cleaned)}(?![a-z0-9])"
    return re.search(pattern, text.casefold()) is not None


def _normalize_enum_token(value: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().upper())


_PERIOD_ALIASES: dict[str, str] = {
    "YEAR": "YEAR",
    "YEARS": "YEAR",
    "YEARLY": "YEAR",
    "ANNUAL": "YEAR",
    "ANNUALLY": "YEAR",
    "PER_YEAR": "YEAR",
    "YR": "YEAR",
    "YRS": "YEAR",
    "HOUR": "HOUR",
    "HOURS": "HOUR",
    "HOURLY": "HOUR",
    "PER_HOUR": "HOUR",
    "HR": "HOUR",
    "HRS": "HOUR",
    "MONTH": "MONTH",
    "MONTHS": "MONTH",
    "MONTHLY": "MONTH",
    "PER_MONTH": "MONTH",
    "MO": "MONTH",
    "WEEK": "WEEK",
    "WEEKS": "WEEK",
    "WEEKLY": "WEEK",
    "PER_WEEK": "WEEK",
    "WK": "WEEK",
    "DAY": "DAY",
    "DAYS": "DAY",
    "DAILY": "DAY",
    "PER_DAY": "DAY",
    "UNKNOWN": "UNKNOWN",
    "NONE": "UNKNOWN",
    "": "UNKNOWN",
}


def _normalize_period_token(value: Any) -> str:
    tok = _normalize_enum_token(value)
    return _PERIOD_ALIASES.get(tok, tok)


_FALSE_LIKE_ATTR_VALUES = frozenset({
    "",
    "false",
    "0",
    "no",
    "none",
    "none_stated",
    "none_specified",
    "n/a",
    "na",
    "unknown",
})
_TRUE_LIKE_ATTR_VALUES = frozenset({"true", "1", "yes"})


def _collect_negative_attr_parts(key: str, value: Any) -> list[str]:
    """Recursively flatten active job attribute keys/values for negative filtering.

    Skips False, None, zero, empty containers, and false-like sentinel strings
    (e.g. ``"false"``, ``"0"``, ``"NONE_STATED"``) so unset normalized metadata
    does not false-trigger negative gates while active dict structures and
    string-encoded booleans (e.g. ``"true"``, ``"1"``) are preserved.
    """
    key_text = str(key).replace("_", " ").strip()
    if value is False or value is None:
        return []
    if value is True:
        return [key_text] if key_text else []
    if isinstance(value, (int, float)):
        if not isfinite(value) or value == 0:
            return []
        return [p for p in (key_text, str(value)) if p]
    if isinstance(value, str):
        cleaned = value.strip()
        folded = cleaned.casefold()
        if folded in _FALSE_LIKE_ATTR_VALUES:
            return []
        if folded in _TRUE_LIKE_ATTR_VALUES:
            return [key_text] if key_text else []
        parts: list[str] = []
        if key_text:
            parts.append(key_text)
        parts.append(cleaned)
        if "_" in cleaned:
            parts.append(cleaned.replace("_", " "))
        return parts
    if isinstance(value, Mapping):
        nested: list[str] = []
        for sub_k, sub_v in value.items():
            nested.extend(_collect_negative_attr_parts(str(sub_k), sub_v))
        if not nested:
            return []
        return ([key_text] if key_text else []) + nested
    if isinstance(value, (list, tuple, set)):
        nested = []
        for item in value:
            if isinstance(item, Mapping):
                for sub_k, sub_v in item.items():
                    nested.extend(_collect_negative_attr_parts(str(sub_k), sub_v))
            elif isinstance(item, str):
                cleaned = item.strip()
                if cleaned and cleaned.casefold() not in _FALSE_LIKE_ATTR_VALUES:
                    nested.append(cleaned)
                    if "_" in cleaned:
                        nested.append(cleaned.replace("_", " "))
            elif isinstance(item, (list, tuple, set)):
                nested.extend(_collect_negative_attr_parts("", item))
            elif isinstance(item, (int, float)) and not isinstance(item, bool) and isfinite(item) and item != 0:
                nested.append(str(item))
        if not nested:
            return []
        return ([key_text] if key_text else []) + nested
    return []


def _required_years_from_entries(entries: Sequence[Any]) -> float | None:
    """Extract maximum positive required minimum_years from structured entries.

    Normalizes strength case/whitespace; absent or blank strength in structured
    entries defaults to ``REQUIRED`` while explicit ``PREFERRED``/``UNKNOWN``
    entries are excluded.
    """
    valid_mins: list[float] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        raw_strength = entry.get("requirement_strength")
        if raw_strength is None:
            raw_strength = entry.get("strength")
        if raw_strength is None or (isinstance(raw_strength, str) and not raw_strength.strip()):
            strength = "REQUIRED"
        else:
            strength = str(raw_strength).strip().upper()
        if strength != "REQUIRED":
            continue
        val = _finite_nonnegative_number(entry.get("minimum_years"))
        if val is not None and 0 < val <= 60.0:
            valid_mins.append(val)
    return max(valid_mins) if valid_mins else None


def _finite_nonnegative_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if isfinite(num) and num >= 0.0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            num = float(stripped)
        except ValueError:
            return None
        return num if isfinite(num) and num >= 0.0 else None
    return None


def _extract_candidate_years(facts: Sequence[str]) -> float | None:
    """Extract maximum explicit years-of-experience value from tenure texts.

    Excludes relative/age mentions such as "3 years ago" or "10 years old".
    Callers should pass tenure-bearing fact kinds (``experience`` and
    ``technology_experience``) rather than project/accomplishment blurbs.
    """
    years_found: list[float] = []
    pattern = re.compile(r"\b(\d+(?:\.\d+)?)\s*\+?\s*years?\b(?!\s+(?:ago|old)\b)", re.I)
    for text in facts:
        for match in pattern.finditer(text):
            val = float(match.group(1))
            if isfinite(val) and 0.0 <= val <= 60.0:
                years_found.append(val)
    return max(years_found) if years_found else None


_IN_PROGRESS_DEGREE_RE = re.compile(
    r"\b(?:"
    r"incomplete|"
    r"not\s+completed|"
    r"not\s+conferred|"
    r"no\s+(?:college\s+|formal\s+|completed\s+)?degree|"
    r"did\s+not\s+(?:complete|finish|graduate|earn)|"
    r"never\s+(?:completed|finished|graduated|earned)|"
    r"dropped\s+out|"
    r"withdrew(?:\s+from)?|"
    r"left\s+(?:before\s+graduating|the\s+program|school|college|university)|"
    r"in[\s\-]+progress|"
    r"expected(?=\s*(?:$|[),;:]|\d{4}|in\b|graduation\b|spring\b|summer\b|fall\b|winter\b|jan\b|feb\b|mar\b|apr\b|may\b|jun\b|jul\b|aug\b|sep\b|sept\b|oct\b|nov\b|dec\b))|"
    r"pursuing|"
    r"candidate\s+for|"
    r"abd|"
    r"all\s+but\s+dissertation|"
    r"anticipated|"
    r"enrolled\s+in|"
    r"currently\s+studying"
    r")\b",
    re.I,
)


def _degree_rank(text: str) -> int | None:
    raw = str(text or "").strip()
    folded = raw.casefold()
    if not folded or _IN_PROGRESS_DEGREE_RE.search(folded):
        return None
    normalized_dots = re.sub(r"\b([a-z])\.\s*([a-z])\.\s*([a-z])\.?(?=\s|,|\(|$)", r"\1\2\3", folded)
    normalized_dots = re.sub(r"\b([a-z])\.\s*([a-z]{1,4})\.?(?=\s|,|\(|$)", r"\1\2", normalized_dots)

    if re.search(
        r"\b(?:phd|ph\.d\.?|doctor\s+of\s+philosophy|doctorate|doctoral|dphil|edd|scd|doctor\s+of\s+medicine|jd)\b",
        normalized_dots,
    ) or re.search(r"\b(?:d\.phil|ed\.d|sc\.d|j\.d|m\.d)\.?", folded):
        return 4
    if re.search(
        r"\b(?:masters?|msc|meng|mtech|mba|mfa|mph)\b",
        normalized_dots,
    ) or re.search(r"\bm\.(?:s|a|ed)\.?(?=\s|,|\(|$)", folded) or re.search(
        r"(?<!,\s)\b(?:ms|ma)\b(?:\s+(?:in|of)\b|\s*,|\s*$)",
        folded,
    ):
        return 3
    if re.search(
        r"\b(?:bachelors?|bsc|beng|btech|bfa|bsw|barch)\b",
        normalized_dots,
    ) or re.search(r"\bb\.(?:s|a)\.?(?=\s|,|\(|$)", folded) or re.search(
        r"(?<!,\s)\b(?:bs|ba)\b(?:\s+(?:in|of)\b|\s*,|\s*$)",
        folded,
    ):
        return 2
    if re.search(
        r"\b(?:associates?|aas)\b",
        normalized_dots,
    ) or re.search(r"\ba\.(?:s|a)\.?(?=\s|,|\(|$)", folded) or re.search(
        r"(?<!,\s)\b(?:as|aa)\b\s+(?:in|of)\b",
        folded,
    ):
        return 1
    if re.search(r"\bdegree\b", folded):
        return 2
    return None


def _required_degree_rank(edu_req: str) -> int | None:
    cleaned = re.sub(r"[_\-/]+", " ", str(edu_req or "")).strip()
    cleaned = re.sub(r"\.", "", cleaned)
    upper = cleaned.upper()
    tokens = set(upper.split())
    if tokens & {"PHD", "DOCTORATE", "DOCTORAL"} or "DOCTOR OF PHILOSOPHY" in upper:
        return 4
    if tokens & {"MASTER", "MASTERS", "MS", "MSC", "MA", "MBA", "MENG", "MTECH"}:
        return 3
    if tokens & {"BACHELOR", "BACHELORS", "BS", "BSC", "BA", "BENG", "BTECH"}:
        return 2
    if tokens & {"ASSOCIATE", "ASSOCIATES", "AAS"}:
        return 1
    return None


def _evaluate_title_similarity(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    job_title = job.get("title")
    if not isinstance(job_title, str) or not job_title.strip():
        return None, "Title similarity is UNKNOWN: job title is missing.", {"source": "UNKNOWN"}

    # Target titles from preferences or approved title facts (preserve order, deduplicate)
    target_titles: list[str] = []
    seen_targets: set[str] = set()

    def _add_target(value: str) -> None:
        cleaned = value.strip()
        key = cleaned.casefold()
        if cleaned and key not in seen_targets:
            seen_targets.add(key)
            target_titles.append(cleaned)

    preferences = profile.get("preferences")
    if isinstance(preferences, Mapping):
        for pref_key in ("desired_roles", "desired_titles", "include_titles"):
            desired = preferences.get(pref_key)
            if isinstance(desired, (list, tuple)):
                for item in desired:
                    if isinstance(item, str):
                        _add_target(item)

    experience_title_fallbacks: list[str] = []
    facts = profile.get("facts")
    if isinstance(facts, (list, tuple)):
        for fact in facts:
            if not isinstance(fact, Mapping) or fact.get("user_approved") is not True:
                continue
            if fact.get("verified") is not True:
                continue
            text = fact.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            if fact.get("kind") == "title":
                _add_target(text)
            elif fact.get("kind") == "experience":
                experience_title_fallbacks.append(text.strip())

    if not target_titles and experience_title_fallbacks:
        for text in experience_title_fallbacks:
            _add_target(text)

    if not target_titles:
        return None, "Title similarity is UNKNOWN: candidate profile has no approved target titles or role facts.", {"source": "UNKNOWN"}

    job_tokens = _tokenize(job_title)
    best_sim = 0.0
    best_match = target_titles[0]
    for target in target_titles:
        target_tokens = _tokenize(target)
        sim = _jaccard_similarity(job_tokens, target_tokens)
        if sim > best_sim:
            best_sim = sim
            best_match = target

    norm_job = normalize_title(job_title)
    provenance: dict[str, Any] = {
        "source": "APPROVED_TITLE_OVERLAP",
        "target_title": best_match,
    }
    if norm_job.get("title_family"):
        provenance["title_family"] = norm_job["title_family"]

    return (
        best_sim,
        f"Title similarity is {best_sim:.1f}% based on overlap with approved title '{best_match}'.",
        provenance,
    )


def _approved_skills_set(profile: Mapping[str, Any]) -> set[str]:
    positive_ids: set[str] = set()
    denied_or_uncertain_ids: set[str] = set()
    exact_labels: set[str] = set()
    facts = profile.get("facts")
    if isinstance(facts, (list, tuple)):
        for fact in facts:
            if not isinstance(fact, Mapping) or fact.get("user_approved") is not True or fact.get("verified") is not True:
                continue
            text = fact.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            cleaned = text.strip()
            pos, neg, unc = classify_skill_fact(cleaned)
            positive_ids.update(pos)
            denied_or_uncertain_ids.update(neg)
            denied_or_uncertain_ids.update(unc)
            for label in extract_skills(cleaned).get("labels", []):
                cid = canonical_skill_id(label)
                if cid and cid in pos and cid not in neg and cid not in unc:
                    positive_ids.add(cid)
                    exact_labels.add(label.casefold())
            if not neg and not unc and not has_denial_or_aspiration(cleaned):
                exact_labels.add(cleaned.casefold())

    supported_ids = positive_ids - denied_or_uncertain_ids
    approved = {label for label in exact_labels if canonical_skill_id(label) not in denied_or_uncertain_ids}
    approved.update(supported_ids)
    return approved


def _evaluate_skills(job: Mapping[str, Any], profile: Mapping[str, Any], *, required_only: bool) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    key = "required_skills" if required_only else "preferred_skills"
    raw_list = attributes.get(key)
    preferred_keys: set[str] = set()

    if not isinstance(raw_list, (list, tuple, set)) or not raw_list:
        # If no explicit list, fallback for required_skills to general job skills,
        # excluding any skill explicitly classified as preferred to avoid double-counting.
        if required_only:
            job_skills = job.get("skills")
            if isinstance(job_skills, (list, tuple, set)) and job_skills:
                pref_list = attributes.get("preferred_skills")
                if isinstance(pref_list, (list, tuple, set)):
                    for item in pref_list:
                        if isinstance(item, str) and item.strip():
                            cid = canonical_skill_id(item)
                            preferred_keys.add(cid if cid else item.strip().casefold())
                raw_list = job_skills
            else:
                return None, "Required skills are UNKNOWN: posting does not classify skills.", {"source": "UNKNOWN"}
        else:
            return None, "Preferred skills are UNKNOWN: posting lists no preferred skills.", {"source": "UNKNOWN"}

    approved = _approved_skills_set(profile)
    recognized_skills: list[str] = []
    seen_skill_keys: set[str] = set()
    matched_skills: list[str] = []

    for item in raw_list:
        if not isinstance(item, str) or not item.strip():
            continue
        cleaned = item.strip()
        cid = canonical_skill_id(cleaned)
        dedupe_key = cid if cid else cleaned.casefold()
        if required_only and preferred_keys and dedupe_key in preferred_keys:
            continue
        if dedupe_key in seen_skill_keys:
            continue
        seen_skill_keys.add(dedupe_key)
        recognized_skills.append(cleaned)
        if (cid and cid in approved) or cleaned.casefold() in approved:
            matched_skills.append(cleaned)

    if not recognized_skills:
        return None, f"No normalized {'required' if required_only else 'preferred'} skills detected.", {"source": "UNKNOWN"}

    score = round(100.0 * len(matched_skills) / len(recognized_skills), 2)
    missing_skills = [skill for skill in recognized_skills if skill not in matched_skills]
    label = "Required" if required_only else "Preferred"
    return (
        score,
        f"{label} skill evidence covers {len(matched_skills)} of {len(recognized_skills)} recognized skills ({score:.1f}%).",
        {"source": f"APPROVED_{label.upper()}_SKILLS", "matched": matched_skills, "matched_skills": matched_skills, "missing_skills": missing_skills, "total": len(recognized_skills)},
    )


def _evaluate_experience(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    approved_experience: list[str] = []
    tenure_facts: list[str] = []
    facts = profile.get("facts")
    if isinstance(facts, (list, tuple)):
        for fact in facts:
            if isinstance(fact, Mapping) and fact.get("kind") in (
                "experience", "responsibility", "project", "technology_experience", "accomplishment"
            ):
                if fact.get("verified") is True and fact.get("user_approved") is True:
                    text = fact.get("text")
                    if isinstance(text, str) and text.strip():
                        cleaned = text.strip()
                        approved_experience.append(cleaned)
                        if fact.get("kind") in ("experience", "technology_experience"):
                            tenure_facts.append(cleaned)

    if not approved_experience:
        return None, "Relevant experience is UNKNOWN: no verified, user-approved experience facts are available.", {"source": "UNKNOWN"}

    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    required_years: float | None = None
    for years_key in ("min_years", "minimum_years", "required_years"):
        val = _finite_nonnegative_number(attributes.get(years_key))
        if val is not None and val > 0:
            required_years = val if required_years is None else max(required_years, val)

    if required_years is None:
        exp_reqs = attributes.get("experience_requirements")
        candidates: list[float] = []
        if isinstance(exp_reqs, Mapping):
            direct_min = _finite_nonnegative_number(exp_reqs.get("minimum_years"))
            if direct_min is not None and direct_min > 0:
                candidates.append(direct_min)
            req_entries = exp_reqs.get("requirements")
            if isinstance(req_entries, Sequence) and not isinstance(req_entries, (str, bytes)):
                entry_min = _required_years_from_entries(req_entries)
                if entry_min is not None and entry_min > 0:
                    candidates.append(entry_min)
        elif isinstance(exp_reqs, Sequence) and not isinstance(exp_reqs, (str, bytes)):
            entry_min = _required_years_from_entries(exp_reqs)
            if entry_min is not None and entry_min > 0:
                candidates.append(entry_min)
        if candidates:
            required_years = max(candidates)

    if required_years is None and isinstance(job.get("description"), str) and job["description"].strip():
        parsed_reqs = parse_experience_requirements(job["description"])
        entry_min = _required_years_from_entries(parsed_reqs)
        if entry_min is not None and entry_min > 0:
            required_years = entry_min

    level = attributes.get("experience_level")
    candidate_years = _extract_candidate_years(tenure_facts)
    if required_years is not None and required_years > 0:
        if candidate_years is not None:
            score = 100.0 if candidate_years >= required_years else round(100.0 * candidate_years / required_years, 2)
            return (
                score,
                f"Candidate discloses {candidate_years:g} year(s) of approved experience against {required_years:g} required year(s).",
                {
                    "source": "EXPERIENCE_YEARS_COMPARISON",
                    "candidate_years": candidate_years,
                    "required_years": required_years,
                    "fact_count": len(approved_experience),
                },
            )
        score = min(60.0, 40.0 + len(approved_experience) * 5.0)
        provenance: dict[str, Any] = {
            "source": "APPROVED_EXPERIENCE_FACTS",
            "required_years": required_years,
            "candidate_years": None,
            "level_verified": False,
            "fact_count": len(approved_experience),
        }
        if isinstance(level, str) and level.strip():
            provenance["level"] = level.strip().upper()
        return (
            score,
            (
                f"Posting requires {required_years:g} year(s) of experience, but candidate's "
                f"{len(approved_experience)} verified, user-approved experience fact(s) do not "
                "specify comparable tenure."
            ),
            provenance,
        )

    score = min(100.0, 50.0 + len(approved_experience) * 10.0)
    if isinstance(level, str) and level.strip():
        cleaned_level = level.strip().upper()
        return (
            score,
            (
                f"Candidate has {len(approved_experience)} verified, user-approved experience fact(s); "
                f"target level '{cleaned_level}' alignment is not independently verified without comparable tenure."
            ),
            {
                "source": "APPROVED_EXPERIENCE_FACTS",
                "level": cleaned_level,
                "level_verified": False,
                "fact_count": len(approved_experience),
            },
        )

    return (
        score,
        f"Candidate has {len(approved_experience)} verified, user-approved experience fact(s) supporting this domain.",
        {"source": "APPROVED_EXPERIENCE_FACTS", "fact_count": len(approved_experience)},
    )


def _evaluate_education(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    edu_req = attributes.get("education_requirement") or attributes.get("education")
    if not isinstance(edu_req, str) or edu_req.strip().upper() in ("NONE_SPECIFIED", "UNKNOWN", ""):
        return None, "Education requirement is UNKNOWN or not specified in posting.", {"source": "UNKNOWN"}

    edu_upper = edu_req.strip().upper()
    required_rank = _required_degree_rank(edu_upper)

    # Experience substitution strictly requires verified is True (matching _evaluate_experience).
    # Education facts reject any explicit non-True ``verified`` value; omitted ``verified`` is
    # retained as an explicit legacy exception for existing user_approved education records
    # (see test_matching_requirements_sustain_219.py) and disclosed in provenance.
    degrees: list[str] = []
    has_legacy_unverified_education = False
    has_approved_experience = False
    facts = profile.get("facts")
    if isinstance(facts, (list, tuple)):
        for fact in facts:
            if not isinstance(fact, Mapping) or fact.get("user_approved") is not True:
                continue
            text = fact.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            kind = fact.get("kind")
            if kind == "education":
                if "verified" in fact and fact.get("verified") is not True:
                    continue
                if "verified" not in fact:
                    has_legacy_unverified_education = True
                degrees.append(text.strip())
            elif kind in ("experience", "responsibility", "project", "technology_experience", "accomplishment"):
                if fact.get("verified") is True:
                    has_approved_experience = True

    has_noncompletion = any(_IN_PROGRESS_DEGREE_RE.search(d) for d in degrees)
    ranks = [rank for rank in (_degree_rank(d) for d in degrees) if rank is not None]
    highest_rank = max(ranks) if ranks else None
    has_degree = highest_rank is not None
    meets_required_rank = has_degree and (required_rank is None or highest_rank >= required_rank)

    def _edu_prov(base: dict[str, Any]) -> dict[str, Any]:
        if has_legacy_unverified_education:
            base["verification_omitted"] = True
        return base

    # A preferred degree is a bonus, not a mandatory qualification. Keep an
    # unmet preference neutral instead of applying the required-degree penalty.
    if not meets_required_rank and edu_upper.endswith("_PREFERRED"):
        if has_degree:
            return (
                75.0,
                "Candidate holds a degree below the preferred level; no required-qualification penalty applies.",
                _edu_prov({"source": "EDUCATION_PREFERRED", "candidate_rank": highest_rank, "required_rank": required_rank}),
            )
        return (
            60.0,
            "Candidate does not confirm a degree listed as preferred; "
            "no required-qualification penalty applies.",
            _edu_prov({"source": "EDUCATION_PREFERRED"}),
        )

    if meets_required_rank:
        return (
            100.0,
            "Candidate possesses approved degree meeting the education requirement.",
            _edu_prov({"source": "EDUCATION_FACTS", "candidate_rank": highest_rank, "required_rank": required_rank}),
        )
    if "EQUIVALENT" in edu_upper and has_approved_experience:
        return (
            80.0,
            "Posting accepts equivalent experience; approved candidate experience facts substitute.",
            {"source": "EXPERIENCE_SUBSTITUTION", "candidate_rank": highest_rank, "required_rank": required_rank},
        )
    if has_noncompletion and not has_degree:
        return (
            20.0,
            "Candidate notes incomplete, in-progress, or absent degree while posting specifies an education requirement.",
            _edu_prov({"source": "EDUCATION_FACTS"}),
        )
    if has_degree and required_rank is not None and highest_rank < required_rank:
        return (
            50.0,
            "Candidate holds an approved degree below the level required by the posting.",
            _edu_prov({"source": "EDUCATION_FACTS", "candidate_rank": highest_rank, "required_rank": required_rank}),
        )

    return 40.0, "Candidate facts do not confirm a degree; requirement is not met.", _edu_prov({"source": "EDUCATION_FACTS"})


def _evaluate_certifications(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    job_certs = attributes.get("certifications")
    if not isinstance(job_certs, (list, tuple)) or not job_certs:
        return None, "Certifications are UNKNOWN: posting lists no certifications.", {"source": "UNKNOWN"}

    candidate_certs: list[str] = []
    facts = profile.get("facts")
    if isinstance(facts, (list, tuple)):
        for fact in facts:
            if not isinstance(fact, Mapping) or fact.get("kind") != "certification":
                continue
            if fact.get("user_approved") is not True or fact.get("verified") is not True:
                continue
            text = fact.get("text")
            if isinstance(text, str) and text.strip():
                candidate_certs.append(text.strip())

    def _cert_matches(req_name: str, cand_name: str) -> bool:
        r_fold = req_name.strip().casefold()
        c_fold = cand_name.strip().casefold()
        if not r_fold or not c_fold:
            return False
        if r_fold == c_fold:
            return True
        if len(r_fold) >= 2 and _contains_bounded_term(c_fold, r_fold):
            return True
        if len(c_fold) >= 4 and _contains_bounded_term(r_fold, c_fold):
            return True
        return False

    strength_weights = {"REQUIRED": 1.0, "PREFERRED": 0.5, "NICE_TO_HAVE": 0.25}
    matched_certs: list[str] = []
    missing_certs: list[str] = []
    matched_weight = 0.0
    total_weight = 0.0

    for cert in job_certs:
        if isinstance(cert, Mapping):
            raw_name = cert.get("name")
            strength = str(cert.get("strength") or "REQUIRED").strip().upper()
        elif isinstance(cert, str):
            raw_name = cert
            strength = "REQUIRED"
        else:
            continue
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        cert_label = raw_name.strip()
        weight = strength_weights.get(strength, 1.0)
        total_weight += weight
        if any(_cert_matches(cert_label, c) for c in candidate_certs):
            matched_certs.append(cert_label)
            matched_weight += weight
        else:
            missing_certs.append(cert_label)

    total = len(matched_certs) + len(missing_certs)
    if total == 0 or total_weight <= 0.0:
        return None, "Certifications are UNKNOWN: no recognized certification entries found.", {"source": "UNKNOWN"}

    score = round(100.0 * matched_weight / total_weight, 2)
    return (
        score,
        f"Candidate holds {len(matched_certs)} of {total} recognized certifications ({score:.1f}%).",
        {
            "source": "APPROVED_CERTIFICATIONS",
            "matched": len(matched_certs),
            "total": total,
            "matched_certifications": matched_certs,
            "missing_certifications": missing_certs,
        },
    )


def _evaluate_remote_location(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    raw_remote = job.get("remote_type") or attributes.get("remote_type") or "UNKNOWN"
    remote_type = _normalize_enum_token(raw_remote)
    if remote_type == "ON_SITE":
        remote_type = "ONSITE"

    preferences = profile.get("preferences") if isinstance(profile.get("preferences"), Mapping) else {}
    work_arrangements = preferences.get("work_arrangements")
    if isinstance(work_arrangements, (list, tuple, set)) and work_arrangements:
        desired_list = []
        for w in work_arrangements:
            tok = _normalize_enum_token(w)
            if tok == "ON_SITE":
                tok = "ONSITE"
            if tok:
                desired_list.append(tok)
        desired_remote = ", ".join(desired_list)
    else:
        raw_pref = _normalize_enum_token(preferences.get("remote") or preferences.get("work_arrangement") or "")
        if raw_pref == "ON_SITE":
            raw_pref = "ONSITE"
        desired_remote = raw_pref
        desired_list = [desired_remote] if desired_remote else []

    if remote_type in ("UNKNOWN", "") or not desired_list:
        return None, "Remote/location fit is UNKNOWN: remote type or candidate preference is not specified.", {"source": "UNKNOWN"}

    if any("REMOTE" in d for d in desired_list) and "REMOTE" in remote_type:
        return 100.0, f"Work arrangement aligns: remote opportunity matches candidate remote preference ({remote_type}).", {"source": "LOCATION_ALIGNMENT"}
    if any(remote_type == d for d in desired_list):
        return 100.0, f"Work arrangement exactly matches: {remote_type}.", {"source": "LOCATION_ALIGNMENT"}
    if "REMOTE" in remote_type:
        return 75.0, "Posting offers remote work; candidate is open to alternative arrangements.", {"source": "LOCATION_ALIGNMENT"}

    return 20.0, f"Location mismatch: posting is {remote_type} whereas candidate preference is {desired_remote}.", {"source": "LOCATION_ALIGNMENT"}


def _evaluate_salary(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    raw_job_min = attributes.get("salary_min")
    raw_job_max = attributes.get("salary_max")
    preferences = profile.get("preferences") if isinstance(profile.get("preferences"), Mapping) else {}
    target_min: Any = preferences.get("salary_min")
    if target_min is None:
        target_min = preferences.get("minimum_salary")

    pref_period = _normalize_period_token(preferences.get("salary_period") or "UNKNOWN")
    pref_currency = str(preferences.get("salary_currency") or "USD").strip().upper() or "USD"

    if target_min is None and preferences.get("salary_expectations"):
        raw_exp = str(preferences["salary_expectations"])
        parsed = parse_salary(raw_exp)
        if parsed.get("salary_min") is not None:
            target_min = parsed["salary_min"]
            parsed_period = _normalize_period_token(parsed.get("salary_period") or "UNKNOWN")
            if pref_period == "UNKNOWN" and parsed_period != "UNKNOWN":
                pref_period = parsed_period
        else:
            m_sal = re.search(r"\b(\d{2,3})[kK]\b|\$?(\d[\d,]{3,})", raw_exp)
            if m_sal:
                if m_sal.group(1):
                    target_min = float(m_sal.group(1)) * 1000
                elif m_sal.group(2):
                    target_min = float(m_sal.group(2).replace(",", ""))

    if raw_job_min is None and raw_job_max is None:
        return None, "Salary match is UNKNOWN: posting discloses no salary range.", {"source": "UNKNOWN"}
    if target_min is None:
        return None, "Salary match is UNKNOWN: candidate profile has no declared salary minimum.", {"source": "UNKNOWN"}

    t_min = _finite_nonnegative_number(target_min)
    parsed_j_min = _finite_nonnegative_number(raw_job_min) if raw_job_min is not None else None
    parsed_j_max = _finite_nonnegative_number(raw_job_max) if raw_job_max is not None else None
    if t_min is None or (parsed_j_min is None and parsed_j_max is None):
        return None, "Salary values are non-numeric, negative, or non-finite; unable to evaluate.", {"source": "UNKNOWN"}
    if (raw_job_min is not None and parsed_j_min is None) or (raw_job_max is not None and parsed_j_max is None):
        return None, "Salary values are non-numeric, negative, or non-finite; unable to evaluate.", {"source": "UNKNOWN"}

    j_min = parsed_j_min if parsed_j_min is not None else parsed_j_max
    j_max = parsed_j_max if parsed_j_max is not None else parsed_j_min
    assert j_min is not None and j_max is not None
    if j_min > j_max:
        return None, "Salary range is inverted (minimum exceeds maximum); unable to evaluate.", {"source": "UNKNOWN"}

    job_currency = str(attributes.get("salary_currency") or "USD").strip().upper() or "USD"
    if job_currency != pref_currency:
        return (
            None,
            f"Salary match is UNKNOWN: currency mismatch ({job_currency} posting vs {pref_currency} preference).",
            {"source": "UNKNOWN", "reason": "CURRENCY_MISMATCH", "job_currency": job_currency, "preference_currency": pref_currency},
        )

    job_period = _normalize_period_token(attributes.get("salary_period") or "UNKNOWN")
    period_mismatch = False
    period_assumed_comparable = False
    if job_period != pref_period:
        if job_period != "UNKNOWN" and pref_period != "UNKNOWN":
            period_mismatch = True
        elif job_period != "UNKNOWN" and job_period != "YEAR":
            period_mismatch = True
        elif pref_period != "UNKNOWN" and pref_period != "YEAR":
            period_mismatch = True
        else:
            # One side is YEAR and the other is UNKNOWN: only compare when both
            # amounts are plausibly annual magnitude (>= 1000).
            if j_max < 1000.0 or t_min < 1000.0:
                period_mismatch = True
            else:
                period_assumed_comparable = True
    elif job_period == "UNKNOWN" and pref_period == "UNKNOWN":
        # Guard against comparing clearly hourly-magnitude values (< 1000) to
        # annual-magnitude targets (>= 1000) when both pay periods are omitted.
        if (j_max < 1000.0 and t_min >= 1000.0) or (t_min < 1000.0 and j_min >= 1000.0):
            period_mismatch = True

    if period_mismatch:
        return (
            None,
            f"Salary match is UNKNOWN: pay period mismatch ({job_period} posting vs {pref_period} preference).",
            {"source": "UNKNOWN", "reason": "PERIOD_MISMATCH", "job_period": job_period, "preference_period": pref_period},
        )

    salary_prov: dict[str, Any] = {"currency": job_currency}
    if job_period != "UNKNOWN":
        salary_prov["job_period"] = job_period
    if pref_period != "UNKNOWN":
        salary_prov["preference_period"] = pref_period
    if period_assumed_comparable:
        salary_prov["period_assumed_comparable"] = True

    unit_prefix = "$" if job_currency == "USD" else f"{job_currency} "
    if j_max >= t_min:
        score = 100.0 if j_min >= t_min else 80.0
        return (
            score,
            f"Salary aligns: job max ({unit_prefix}{j_max:,.0f}) meets candidate target minimum ({unit_prefix}{t_min:,.0f}).",
            {"source": "SALARY_OVERLAP", **salary_prov},
        )

    return (
        20.0,
        f"Salary is below target: job max ({unit_prefix}{j_max:,.0f}) is below candidate minimum ({unit_prefix}{t_min:,.0f}).",
        {"source": "SALARY_BELOW_TARGET", **salary_prov},
    )


def _evaluate_employment_type(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    job_type = attributes.get("employment_type") or job.get("employment_type")
    preferences = profile.get("preferences") if isinstance(profile.get("preferences"), Mapping) else {}
    desired_types = preferences.get("employment_types")

    if not job_type or not desired_types:
        return None, "Employment type is UNKNOWN: posting or preference missing.", {"source": "UNKNOWN"}

    job_str = _normalize_enum_token(job_type)
    raw_desired = desired_types if isinstance(desired_types, (list, tuple, set)) else [desired_types]
    desired_set = {_normalize_enum_token(t) for t in raw_desired if isinstance(t, str) and t.strip()}
    if not job_str or not desired_set:
        return None, "Employment type is UNKNOWN: posting or preference missing.", {"source": "UNKNOWN"}

    if job_str in desired_set:
        return 100.0, f"Employment type aligns: {job_str} matches candidate preference.", {"source": "EMPLOYMENT_TYPE"}
    return 30.0, f"Employment type mismatch: job is {job_str}, candidate requested {', '.join(sorted(desired_set))}.", {"source": "EMPLOYMENT_TYPE"}


def _evaluate_industry(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict]:
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}
    job_industry = attributes.get("industry") or job.get("industry")
    preferences = profile.get("preferences") if isinstance(profile.get("preferences"), Mapping) else {}
    desired_industries = preferences.get("industries") or preferences.get("preferred_industries")

    if not isinstance(job_industry, str) or not job_industry.strip() or not desired_industries:
        return None, "Industry is UNKNOWN: posting or preference not specified.", {"source": "UNKNOWN"}

    ind_clean = job_industry.strip()
    ind_str = ind_clean.casefold()
    raw_prefs = desired_industries if isinstance(desired_industries, (list, tuple, set)) else [desired_industries]
    pref_list = [p.strip().casefold() for p in raw_prefs if isinstance(p, str) and p.strip()]
    if not pref_list:
        return None, "Industry is UNKNOWN: posting or preference not specified.", {"source": "UNKNOWN"}

    if any(
        ind_str == p
        or _contains_bounded_term(ind_str, p)
        or (len(ind_str) >= 3 and _contains_bounded_term(p, ind_str))
        for p in pref_list
    ):
        return 100.0, f"Industry aligns: '{ind_clean}' matches preferred industry.", {"source": "INDUSTRY_PREFERENCE"}
    return 60.0, f"Industry neutral: '{ind_clean}' is not in candidate preferred list.", {"source": "INDUSTRY_NEUTRAL"}


def _evaluate_company_preference(job: Mapping[str, Any], company_preferences: Mapping[str, str] | None) -> tuple[float | None, str, dict]:
    company_id = job.get("company_id")
    if not company_id or not company_preferences or company_id not in company_preferences:
        return None, "Company preference is UNKNOWN: no preference recorded for this employer.", {"source": "UNKNOWN"}

    raw_status = company_preferences.get(company_id)
    if not isinstance(raw_status, str):
        return None, "Company preference is UNKNOWN: invalid preference value recorded.", {"source": "UNKNOWN"}

    status = raw_status.strip().upper()
    if status == "PREFERRED":
        return 100.0, "Employer is marked PREFERRED by the user (+bonus).", {"source": "COMPANY_PREFERENCE", "status": "PREFERRED"}
    if status == "BLACKLISTED":
        return 0.0, "Employer is marked BLACKLISTED by the user.", {"source": "COMPANY_PREFERENCE", "status": "BLACKLISTED"}
    if status == "NEUTRAL":
        return 60.0, "Employer is NEUTRAL in candidate company preferences.", {"source": "COMPANY_PREFERENCE", "status": "NEUTRAL"}
    return None, "Company preference is UNKNOWN: unrecognized preference status.", {"source": "UNKNOWN"}


def _evaluate_negative_requirements(job: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[float | None, str, dict, list[str]]:
    preferences = profile.get("preferences") if isinstance(profile.get("preferences"), Mapping) else {}
    raw_terms = preferences.get("avoid_terms") or preferences.get("negative_keywords") or preferences.get("disallowed_skills") or []
    if not isinstance(raw_terms, (list, tuple, set)):
        raw_terms = []
    disallowed_terms = [t.strip() for t in raw_terms if isinstance(t, str) and t.strip()]

    title_text = str(job.get("title") or "")
    description_text = str(job.get("description") or "")
    skills_list = job.get("skills")
    skills_text = " | ".join(str(s) for s in skills_list) if isinstance(skills_list, (list, tuple, set)) else ""
    attributes = job.get("attributes") if isinstance(job.get("attributes"), Mapping) else {}

    attr_parts: list[str] = []
    for k, v in attributes.items():
        attr_parts.extend(_collect_negative_attr_parts(str(k), v))
    attr_text = " | ".join(attr_parts)

    searchable_text = " | ".join(part for part in (title_text, description_text, skills_text, attr_text) if part)
    triggered: list[str] = []

    for term in disallowed_terms:
        if _contains_bounded_term(searchable_text, term):
            triggered.append(term)

    if triggered:
        return (
            0.0,
            f"Negative requirement triggered: posting mentions explicitly disallowed term(s): {', '.join(triggered)}.",
            {"source": "NEGATIVE_REQUIREMENT_TRIGGERED", "terms": triggered, "gate_applied": True},
            triggered,
        )

    if disallowed_terms:
        return 100.0, "No negative requirements or disallowed keywords found in posting.", {"source": "NEGATIVE_REQUIREMENTS_CLEAN"}, []
    return None, "Negative requirements are UNKNOWN: no negative keyword filters configured.", {"source": "UNKNOWN"}, []


def evaluate_match_components(
    job: Mapping[str, Any],
    profile: Mapping[str, Any],
    *,
    weights: Mapping[DimensionName, float] | None = None,
    company_preferences: Mapping[str, str] | None = None,
    feedback_preferences: Sequence[Mapping[str, Any]] | None = None,
) -> MatchComponentsResult:
    """Evaluate all 12 score dimensions defined in MJ-REQ-113.

    Calculates transparent dimensional breakdown, honest UNKNOWNs, dynamic
    denominator normalization, and negative requirement checks. Explicitly
    reviewed feedback preferences may add deterministic explainable factors;
    they never alter the negative-requirement hard gate.
    """
    if not isinstance(job, Mapping):
        raise ValueError("Job must be a mapping")
    if not isinstance(profile, Mapping):
        raise ValueError("Profile must be a mapping")

    configured_weights = dict(DEFAULT_DIMENSION_WEIGHTS)
    if weights:
        for k, v in weights.items():
            if (
                k in configured_weights
                and not isinstance(v, bool)
                and isinstance(v, (int, float))
                and isfinite(v)
                and v >= 0
            ):
                configured_weights[k] = float(v)

    evaluators = {
        "title_similarity": lambda: _evaluate_title_similarity(job, profile),
        "required_skills": lambda: _evaluate_skills(job, profile, required_only=True),
        "preferred_skills": lambda: _evaluate_skills(job, profile, required_only=False),
        "experience": lambda: _evaluate_experience(job, profile),
        "education": lambda: _evaluate_education(job, profile),
        "certifications": lambda: _evaluate_certifications(job, profile),
        "remote_location": lambda: _evaluate_remote_location(job, profile),
        "salary": lambda: _evaluate_salary(job, profile),
        "employment_type": lambda: _evaluate_employment_type(job, profile),
        "industry": lambda: _evaluate_industry(job, profile),
        "company_preference": lambda: _evaluate_company_preference(job, company_preferences),
    }

    contributions: list[DimensionContribution]
    contributions = []
    known_dimensions: list[str] = []
    unknown_dimensions: list[str] = []
    negative_signals_triggered: list[str] = []

    # Evaluate 11 standard dimensions
    for dim in MATCH_DIMENSIONS[:-1]:
        label = dim.replace("_", " ").title()
        weight = configured_weights.get(dim, 0.0)
        score_val, explanation, provenance = evaluators[dim]()
        if score_val is not None:
            status = "KNOWN"
            known_dimensions.append(dim)
        else:
            status = "UNKNOWN"
            unknown_dimensions.append(dim)

        contributions.append({
            "dimension": dim,
            "label": label,
            "weight": weight,
            "raw_score": score_val,
            "weighted_contribution": None,  # will be computed after active denominator
            "status": status,
            "explanation": explanation,
            "provenance": provenance,
        })

    # Evaluate 12th dimension: negative requirements
    neg_score, neg_expl, neg_prov, neg_triggered = _evaluate_negative_requirements(job, profile)
    neg_weight = configured_weights.get("negative_requirements", 0.0)
    negative_signals_triggered.extend(neg_triggered)
    contributions.append({
        "dimension": "negative_requirements",
        "label": "Negative Requirements",
        "weight": neg_weight,
        "raw_score": neg_score,
        "weighted_contribution": None,
        "status": "KNOWN" if neg_score is not None else "UNKNOWN",
        "explanation": neg_expl,
        "provenance": neg_prov,
    })
    if neg_score is not None:
        known_dimensions.append("negative_requirements")
    else:
        unknown_dimensions.append("negative_requirements")

    if feedback_preferences is not None:
        feedback_rows = feedback_contribution_rows(
            job, profile, feedback_preferences, include_engine_fields=True,
        )
        for row in feedback_rows:
            contributions.append({
                "dimension": row["dimension"],
                "label": row["label"],
                "weight": row["weight"],
                "raw_score": row["raw_score"],
                "weighted_contribution": None,
                "status": row["status"],
                "explanation": row["explanation"],
                "provenance": row["provenance"],
            })
            if row["status"] == "KNOWN":
                known_dimensions.append(row["dimension"])
            else:
                unknown_dimensions.append(row["dimension"])

    # Compute overall score and weighted contributions
    active_weight = sum(c["weight"] for c in contributions if c["raw_score"] is not None and c["weight"] > 0)
    if active_weight > 0:
        weighted_points = sum(
            c["weight"] * c["raw_score"]
            for c in contributions
            if c["raw_score"] is not None and c["weight"] > 0
        )
        overall_score = round(weighted_points / active_weight, 2)
        for c in contributions:
            if c["raw_score"] is not None and c["weight"] > 0:
                c["weighted_contribution"] = round(c["weight"] * c["raw_score"] / active_weight, 2)
    else:
        overall_score = None

    # Severely penalize overall score if negative requirements are explicitly triggered
    if negative_signals_triggered and overall_score is not None:
        overall_score = 0.0

    total_possible_weight = sum(configured_weights.values())
    coverage_percent = round(100.0 * active_weight / total_possible_weight, 2) if total_possible_weight else 0.0

    return {
        "score": overall_score,
        "coverage_percent": coverage_percent,
        "dimensions": contributions,
        "known_dimensions": known_dimensions,
        "unknown_dimensions": unknown_dimensions,
        "negative_signals_triggered": negative_signals_triggered,
        "advisory": True,
    }
