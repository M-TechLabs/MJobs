"""Pure provider-independent recommendation engine for profile sections.

Staged module: this deterministic engine is intentionally not mounted. Store and
migration persistence, the HTTP router, and UI integration are separate follow-up
work and remain untouched here. It makes no provider calls and emits only exact,
verified, user-approved fact text.
"""
from __future__ import annotations

import hashlib
from math import isfinite
import re


SECTIONS = ("headline", "about", "experience", "skills")
SECTION_FACT_KINDS = {
    "headline": {"summary", "skill", "technology_experience", "certification"},
    "about": {"summary", "experience", "responsibility", "accomplishment", "project", "skill", "technology_experience"},
    "experience": {"experience", "responsibility", "accomplishment", "project", "technology_experience"},
    "skills": {"skill", "technology_experience", "certification"},
}
_WORD = re.compile(r"[\w]+", re.UNICODE)
MAX_FACT_ID_LENGTH = 128
MAX_FACT_TEXT_LENGTH = 10_000
MAX_SECTION_TEXT_LENGTH = 20_000
MAX_GOAL_LENGTH = 500
MAX_GOALS = 20
MIN_FACT_CONFIDENCE = 80
MAX_FACT_CONFIDENCE = 100


class SectionRecommendationError(ValueError):
    """Stable safe-to-report domain failure."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def selectable_goals(profile: dict) -> list[str]:
    if not isinstance(profile, dict):
        return []
    preferences = profile.get("preferences")
    if not isinstance(preferences, dict):
        return []
    roles = preferences.get("desired_roles", [])
    values = list(roles) if isinstance(roles, list) else []
    career_goals = preferences.get("career_goals", "")
    if isinstance(career_goals, str):
        values.extend(career_goals.splitlines())
    result = []
    seen = set()
    for value in values:
        if isinstance(value, str) and value.strip() and len(value.strip()) <= MAX_GOAL_LENGTH:
            goal = value.strip()
            folded = goal.casefold()
            if folded not in seen:
                seen.add(folded)
                result.append(goal)
    return result[:MAX_GOALS]


def _fact_authorized(fact: dict) -> bool:
    """Match canonical story_bank fact authorization and confidence bounds."""
    confidence = fact.get("confidence")
    return (
        fact.get("verified") is True
        and fact.get("user_approved") is True
        and type(confidence) in (int, float)
        and MIN_FACT_CONFIDENCE <= confidence <= MAX_FACT_CONFIDENCE
        and isfinite(confidence)
        and isinstance(fact.get("text"), str)
        and bool(fact["text"].strip())
        and isinstance(fact.get("source"), str)
        and bool(fact["source"].strip())
    )


def _eligible_facts(profile: dict) -> list[dict]:
    if not isinstance(profile, dict):
        return []
    facts = profile.get("facts")
    if type(facts) is not list:
        return []
    id_counts: dict[str, int] = {}
    for fact in facts:
        if type(fact) is not dict:
            continue
        fact_id = fact.get("fact_id", fact.get("id"))
        if type(fact_id) is str:
            id_counts[fact_id] = id_counts.get(fact_id, 0) + 1
    result = []
    for fact in facts:
        if type(fact) is not dict:
            continue
        fact_id = fact.get("fact_id", fact.get("id"))
        kind = fact.get("kind")
        text = fact.get("text")
        source = fact.get("source")
        if (type(fact_id) is not str or not fact_id.strip()
                or len(fact_id) > MAX_FACT_ID_LENGTH or id_counts.get(fact_id) != 1
                or type(kind) is not str
                or type(text) is not str or not text.strip()
                or len(text) > MAX_FACT_TEXT_LENGTH
                or type(source) is not str or not source.strip()
                or not _fact_authorized(fact)):
            continue
        result.append({"fact_id": fact_id, "kind": kind, "text": text.strip()})
    return result


def _relevance(goal_words: set[str], text: str) -> int:
    """Rank with lexical overlap only; provenance eligibility is checked separately."""
    words = {word.casefold() for word in _WORD.findall(text) if len(word) > 2}
    return len(goal_words & words)


def build_recommendations(profile: dict, selected_goals: list[str], before: dict[str, str]) -> list[dict]:
    """Build four read-only suggestions using exact approved fact text only."""
    available_goals = selectable_goals(profile)
    if type(selected_goals) is not list or not selected_goals:
        raise SectionRecommendationError("SELECT_GOAL_REQUIRED")
    if (any(type(goal) is not str or goal not in available_goals for goal in selected_goals)
            or len(set(selected_goals)) != len(selected_goals)):
        raise SectionRecommendationError("GOAL_NOT_AVAILABLE")
    if type(before) is not dict or set(before) != set(SECTIONS):
        raise SectionRecommendationError("SECTION_INPUT_INVALID")
    for key, value in before.items():
        if type(value) is not str or len(value) > MAX_SECTION_TEXT_LENGTH:
            raise SectionRecommendationError("SECTION_INPUT_INVALID")

    facts = _eligible_facts(profile)
    goal_words = {word.casefold() for goal in selected_goals for word in _WORD.findall(goal)
                  if len(word) > 2}
    recommendations = []
    for section in SECTIONS:
        eligible = [fact for fact in facts if fact["kind"] in SECTION_FACT_KINDS[section]]
        eligible.sort(key=lambda fact: (-_relevance(goal_words, fact["text"]), facts.index(fact)))
        fact_ids = [fact["fact_id"] for fact in eligible]
        # Never rewrite, combine, or embellish facts. Each line maps directly to one citation.
        after_text = "\n".join(fact["text"] for fact in eligible)
        missing = []
        if not before[section].strip():
            missing.append("NO_CURRENT_SECTION_TEXT")
        if not eligible:
            missing.append("NO_APPROVED_FACTS_FOR_SECTION")
        else:
            for goal in selected_goals:
                if not any(goal.casefold() in fact["text"].casefold() for fact in eligible):
                    missing.append(f"GOAL_NOT_DIRECTLY_SUPPORTED:{goal}")
        identity = hashlib.sha256((section + "\0" + "\0".join(selected_goals)).encode()).hexdigest()[:24]
        recommendations.append({
            "recommendation_id": f"{section}-{identity}",
            "section": section,
            "before_text": before[section],
            "after_text": after_text,
            "fact_ids": fact_ids,
            "supporting_facts": [{"fact_id": fact["fact_id"], "text": fact["text"]}
                                 for fact in eligible],
            "missing_evidence": missing,
        })
    return recommendations


def initial_decisions(recommendations: list[dict]) -> dict[str, dict]:
    return {item["recommendation_id"]: {"decision": "PENDING", "edited_text": None}
            for item in recommendations}
