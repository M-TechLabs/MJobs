"""Provider-neutral, fail-closed application confirmation text detection."""

from __future__ import annotations

import re


_CONFIRMATION_INDICATORS = frozenset(
    {
        "thank you for applying",
        "application received",
        "we've received your application",
        "confirmation id",
        "application reference",
    }
)


def is_application_confirmation(text: object) -> bool:
    """Return whether *text* is exactly one recognized confirmation indicator.

    Only harmless case and whitespace differences are normalized. Additional
    words, punctuation, or surrounding page content fail closed so a vague or
    negated message cannot be treated as a positive confirmation.
    """
    if not isinstance(text, str):
        return False

    normalized = re.sub(r"\s+", " ", text).strip().casefold()
    return normalized in _CONFIRMATION_INDICATORS
