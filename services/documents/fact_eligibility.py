"""Fail-closed eligibility gate for approved career-profile facts.

Every document path that copies, reorders, rephrases, or grounds a claim in a
career fact must agree on the same approval boundary.  A missing, malformed, or
non-boolean approval field is never treated as truthy approval.
"""
from __future__ import annotations

from collections.abc import Mapping
from math import isfinite


MAX_FACT_ID_CHARS = 128


def approved_fact_row(row: object) -> dict | None:
    """Return a normalized copy of one approved fact, or ``None`` otherwise.

    The complete approval boundary is strict: identity, text, nonempty source
    provenance, boolean verification and user approval, and a finite confidence
    between 80 and 100.  Invalid rows are ineligible rather than crashing or,
    worse, passing through a truthy value such as ``"false"``.
    """
    if not isinstance(row, Mapping):
        return None
    identifier = row.get("fact_id")
    if identifier is None:
        identifier = row.get("id")
    text = row.get("text")
    source = row.get("source")
    confidence = row.get("confidence")
    if (not isinstance(identifier, str) or not identifier.strip()
            or len(identifier) > MAX_FACT_ID_CHARS
            or not isinstance(text, str) or not text.strip()
            or not isinstance(source, str) or not source.strip()
            or row.get("verified") is not True
            or row.get("user_approved") is not True
            or type(confidence) not in (int, float)
            or not isfinite(confidence)
            or not 80 <= confidence <= 100):
        return None
    normalized = dict(row)
    normalized["fact_id"] = identifier
    return normalized


def eligible_fact_rows(facts: object) -> list[dict]:
    """Return every eligible approved fact row in its original order."""
    if not isinstance(facts, (list, tuple)):
        return []
    return [approved for row in facts
            if (approved := approved_fact_row(row)) is not None]
