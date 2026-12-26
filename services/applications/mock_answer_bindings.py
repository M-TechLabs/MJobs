"""Exact, bounded bindings from reviewed profile answers to mock ATS slots."""
from __future__ import annotations

import math
import re

from packages.domain.safety import Fact
from services.answers.question_sensitivity import safe_question_key


MOCK_ANSWER_SLOTS = {
    "country": "Country",
    "remote": "Phone",
    "fixture_question": "Email",
}
_ANSWER_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def normalize_mock_question(value: str) -> str:
    """Use the shared question key; do not apply semantic or fuzzy matching."""
    return safe_question_key(value)


def same_mock_question(left: str, right: str) -> bool:
    """An empty question key never matches any slot or label."""
    key = normalize_mock_question(left)
    return bool(key) and key == normalize_mock_question(right)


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


def bind_mock_answer_slots(answers) -> dict[str, Fact]:
    """Saved answers, even if previously reviewed, never supply form values."""
    return {}


def preflight_profile_answers(profile: dict, bindings: dict[str, Fact]) -> dict:
    """Preflight never receives one-use values or a reusable answer bank."""
    return {**profile, "answers": []}
