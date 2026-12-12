"""Narrow recognition helpers for legally significant explicit values."""
from __future__ import annotations

import re


_WORK_AUTHORIZATION = re.compile(
    r"\b(?:authorized|legally authorized|eligible|permitted|allowed|have the right)\b"
    r".*\b(?:work|employment)\b.*\b(?:us|united states|america)\b"
    r"|\b(?:work|employment)\b.*\b(?:authorization|eligibility|right)\b.*"
    r"\b(?:us|united states|america)\b",
    re.IGNORECASE,
)


def recognize_explicit_question(question: object) -> str | None:
    """Identify only the supported US work-authorization question family.

    Recognition is a routing hint, never evidence that an answer is true or
    reusable. Other legal questions remain under the existing review gate.
    """
    if not isinstance(question, str) or len(question) > 2000:
        return None
    normalized = " ".join(question.casefold().split())
    if _WORK_AUTHORIZATION.search(normalized):
        return "WORK_AUTHORIZATION_US"
    return None
