"""Shared legal/salary question wording rules for preflight and answer gates.

The bounded regex rules live in ``contracts/legal_question_classifier.v1.json``
so Python and browser gates compile the same sources. A match is a recognition hint
only: it sends the question to review or requires an explicit profile mapping;
it never supplies or infers an answer.
"""
from __future__ import annotations

import json
import re
from pathlib import Path


_RULES_PATH = Path(__file__).resolve().parents[2] / "contracts" / "legal_question_classifier.v1.json"
_RULES = json.loads(_RULES_PATH.read_text(encoding="utf-8"))

_TOKEN_CLASS = _RULES["token_class"]


def _compile_rule(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern.replace("{TOKEN}", _TOKEN_CLASS), re.IGNORECASE)


LEGAL_QUESTION_CLASSES = {
    path: _compile_rule(pattern)
    for path, pattern in _RULES["legal_classes"].items()
}
_PATTERNS = {
    name: _compile_rule(pattern)
    for name, pattern in _RULES["patterns"].items()
}
_FALLBACK_SENSITIVE_SIGNALS = tuple(
    _compile_rule(pattern) for pattern in _RULES.get("fallback_sensitive_signals", {}).values()
)
_ALWAYS_HELD_FALLBACK_KEYS = {
    "employment_eligibility", "criminal_or_background", "minimum_age",
    "conflict_of_interest", "legal_attestation", "restrictive_covenant",
}
ALWAYS_HELD_QUESTION_PATTERNS = tuple(
    _compile_rule(pattern)
    for name, pattern in _RULES.get("fallback_sensitive_signals", {}).items()
    if name in _ALWAYS_HELD_FALLBACK_KEYS
) + tuple(pattern for name, pattern in _PATTERNS.items() if name != "sensitive_terms")
SAFE_ANSWER_QUESTIONS = frozenset(label.lower() for label in _RULES["safe_answer_questions"])

MANUAL_DRAFT_EXCLUSIONS = _compile_rule(_RULES["manual_draft_exclusions"])
SENSITIVE_TERMS = _PATTERNS["sensitive_terms"]
AGE_QUESTION = _PATTERNS["age"]
CERTIFICATION_QUESTION = _PATTERNS["certification"]
WORK_AUTHORIZATION_QUESTION = _PATTERNS["work_authorization"]
SPONSORSHIP_QUESTION = _PATTERNS["sponsorship"]
CRIMINAL_HISTORY_QUESTION = _PATTERNS["criminal_history"]
NON_COMPETE_QUESTION = _PATTERNS["non_compete"]
LEGAL_OR_PRIVATE_QUESTION = _PATTERNS["legal_or_private"]


def legal_question_classes(value: object) -> list[str]:
    """Return the exact single legal/salary preflight class(es) for a question."""
    if not isinstance(value, str):
        return []
    return [
        path for path, pattern in LEGAL_QUESTION_CLASSES.items()
        if pattern.fullmatch(value) is not None
    ]


def matches_legal_question_wording(value: object) -> bool:
    """Return True when preflight legal/salary class or broad legal wording matches."""
    if not isinstance(value, str):
        return False
    return bool(
        legal_question_classes(value)
        or AGE_QUESTION.search(value)
        or CERTIFICATION_QUESTION.search(value)
        or WORK_AUTHORIZATION_QUESTION.search(value)
        or SPONSORSHIP_QUESTION.search(value)
        or CRIMINAL_HISTORY_QUESTION.search(value)
        or NON_COMPETE_QUESTION.search(value)
        or LEGAL_OR_PRIVATE_QUESTION.search(value)
        or any(pattern.search(value) for pattern in _FALLBACK_SENSITIVE_SIGNALS)
    )
