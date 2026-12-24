"""Shared prompt-authority checks for review-first application adapters.

Visible labels, aria-label values, and placeholders are candidate-authored
prompt signals. Every non-empty signal must independently be a known contact
prompt before a field can be treated as safe without human review.
"""
from __future__ import annotations

from collections.abc import Mapping
import re


_PROMPT_KEYS = ("labels", "aria_label", "placeholder")


def _prompt_values(field: Mapping, keys):
    for key in keys:
        value = field.get(key)
        values = ([value] if isinstance(value, str)
                  else value if isinstance(value, list) else ())
        for item in values:
            if isinstance(item, str) and item.strip():
                yield item


def prompt_signals_known(field: Mapping, known_prompts, keys=_PROMPT_KEYS):
    """Classify non-empty prompt signals for a single field.

    Returns True when at least one non-empty prompt signal exists and every
    such signal is ASCII and normalizes to a known contact prompt. Returns
    False when any non-empty prompt signal is non-ASCII or unrecognized, and
    None when the field has no non-empty prompt signal in ``keys``.
    """
    found = False
    for prompt in _prompt_values(field, keys):
        found = True
        if not prompt.isascii():
            return False
        normalized = re.sub(r"[^a-z0-9]+", " ", prompt.casefold()).strip()
        if normalized not in known_prompts:
            return False
    return True if found else None
