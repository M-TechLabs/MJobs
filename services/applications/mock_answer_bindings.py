"""Exact, bounded bindings from reviewed profile answers to mock ATS slots."""
from __future__ import annotations

import math
import re

from packages.domain.safety import Fact
from services.documents.answers import normalize_question


MOCK_ANSWER_SLOTS = {
    "country": "Country",
    "remote": "Remote role",
    "fixture_question": "Approved fixture answer",
}
_ANSWER_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def normalize_mock_question(value: str) -> str:
    """Use the shared question key; do not apply semantic or fuzzy matching."""
    return normalize_question(value)


def same_mock_question(left: str, right: str) -> bool:
    """An empty question key never matches any slot or label."""
    key = normalize_mock_question(left)
    return bool(key) and key == normalize_mock_question(right)


def _matches_slot(answer: dict, slot_id: str, label: str) -> bool:
    question = answer.get("question")
    if isinstance(question, str) and question.strip():
        return same_mock_question(question, label)
    return answer.get("id") == slot_id and question is None


def _eligible_fact(answer: dict) -> Fact | None:
    if (not isinstance(answer.get("id"), str) or not _ANSWER_ID.fullmatch(answer["id"])
            or not isinstance(answer.get("text"), str) or not answer["text"].strip()
            or not isinstance(answer.get("source"), str) or not answer["source"].strip()
            or answer.get("verified") is not True
            or answer.get("user_approved") is not True
            or type(answer.get("confidence")) not in (int, float)
            or not math.isfinite(answer["confidence"])
            or answer["confidence"] < 80):
        return None
    try:
        return Fact(**{key: answer[key] for key in
                       ("id", "text", "source", "verified", "user_approved", "confidence")})
    except (KeyError, TypeError, ValueError):
        return None


def _slot_fact(answers, slot_id: str, label: str) -> Fact | None:
    """The one eligible saved answer for a slot; ambiguity yields nothing."""
    candidates = [answer for answer in answers
                  if isinstance(answer, dict) and _matches_slot(answer, slot_id, label)]
    return _eligible_fact(candidates[0]) if len(candidates) == 1 else None


def bind_mock_answer_slots(answers, approvals=(), *, reviewed_answer_ids=None) -> dict[str, Fact]:
    """Return only unique exact-question answers the user reviewed for this application.

    Legacy fixed IDs remain usable only when they have no saved question. A saved
    different question always defeats that ID fallback. Ambiguous, ineligible or
    unreviewed candidates produce no binding, so callers must leave that question
    unresolved. ``approvals`` holds validated application-scoped reviews; profile
    flags and profile-level approvals never authorize a binding.
    """
    if not isinstance(answers, (list, tuple)):
        return {}
    bindings = {}
    for slot_id, label in MOCK_ANSWER_SLOTS.items():
        fact = _slot_fact(answers, slot_id, label)
        reviewed_by_current_api = (
            isinstance(reviewed_answer_ids, (set, frozenset, list, tuple))
            and fact is not None
            and (fact.id, normalize_mock_question(label)) in reviewed_answer_ids
        )
        if fact is not None and (reviewed_by_current_api or review_approves_answer(
                approvals, label, fact.text, answer_id=fact.id,
                answer=next((row for row in answers if isinstance(row, dict)
                             and row.get("id") == fact.id), None))):
            bindings[slot_id] = fact
    counts = {}
    for fact in bindings.values():
        counts[fact.id] = counts.get(fact.id, 0) + 1
    return {slot_id: fact for slot_id, fact in bindings.items()
            if counts[fact.id] == 1}


def slot_candidate_ids(answers, slot_id, label):
    """ID of the one saved answer a review could approve for a slot, if any."""
    fact = _slot_fact(answers, slot_id, label) if isinstance(answers, (list, tuple)) else None
    return [fact.id] if fact is not None else []


def preflight_profile_answers(profile: dict, bindings: dict[str, Fact]) -> dict:
    """Exclude invalid slot candidates and keep unique accepted values in preflight input."""
    answers = profile.get("answers", [])
    slot_labels = {normalize_mock_question(label) for label in MOCK_ANSWER_SLOTS.values()}
    slot_ids = set(MOCK_ANSWER_SLOTS)
    fact_slots = {fact.id: slot_id for slot_id, fact in bindings.items()}
    kept = []
    for answer in answers if isinstance(answers, list) else []:
        if not isinstance(answer, dict):
            continue
        question = answer.get("question")
        belongs_to_slot = (answer.get("id") in slot_ids
                           or (isinstance(question, str)
                               and normalize_mock_question(question) in slot_labels))
        if not belongs_to_slot:
            kept.append(answer)
            continue
        # A lone eligible answer awaiting review stays visible to the preflight
        # review gate. Reviewed answers are re-added below in slot form.
        if any(slot_id not in bindings
               and answer.get("id") in slot_candidate_ids(answers, slot_id, label)
               and _matches_slot(answer, slot_id, label)
               for slot_id, label in MOCK_ANSWER_SLOTS.items()):
            kept.append(answer)
    kept.extend({
        "id": fact.id, "question": MOCK_ANSWER_SLOTS[fact_slots[fact.id]],
        "text": fact.text, "source": fact.source,
        "verified": fact.verified, "user_approved": fact.user_approved,
        "confidence": fact.confidence,
    } for fact in bindings.values())
    return {**profile, "answers": kept}


def review_approves_answer(approvals, label, text, *, answer_id=None, answer=None):
    """True only for a validated application-scoped review record, not profile flags."""
    from services.documents.answer_approvals import is_answer_approved, question_key

    for approval in approvals or ():
        if not isinstance(approval, dict):
            continue
        if (approval.get("application_id") and approval.get("answer_sha256")
                and approval.get("answer_id") == answer_id
                and isinstance(approval.get("question"), str)
                and same_mock_question(approval["question"], label)):
            from services.applications.answer_review_gate import answer_digest

            if answer is not None and answer_digest(answer) == approval["answer_sha256"]:
                return True
        if any(key not in approval for key in (
                "version", "profile_id", "application_id", "question_id",
                "answer_id", "answer_sha256", "question_key", "text")):
            continue
        if answer_id is not None and approval.get("answer_id") != answer_id:
            continue
        if (approval.get("question_key") != question_key(label)
                or approval.get("text") != text.strip()):
            continue
        if is_answer_approved([approval], label, text):
            return True
    return False
