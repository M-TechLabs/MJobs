"""Offline canonical-URL row matcher for sheet rows. No I/O, network, or sheet writes.

Supported shapes:
- ``rows`` is None (treated as empty) or any non-string, non-bytes, non-mapping iterable
  of row objects. The iterable is materialized once so indexes refer to positions in that
  snapshot. Mappings, strings and bytes raise TypeError rather than being iterated.
- Each row must be a dict; other row objects are skipped and never match.
- URL values are used only when they are ``str``. Non-string values (None, numbers, bytes,
  lists, arbitrary objects) never match, regardless of their string coercion.
"""
from __future__ import annotations

from collections.abc import Mapping

from services.dedupe.signals import canonical_application_url

MATCH_UNIQUE = "UNIQUE"
MATCH_NONE = "NONE"
MATCH_AMBIGUOUS = "AMBIGUOUS"


def _canonical_or_empty(value):
    if not isinstance(value, str):
        return ""
    return canonical_application_url(value)


def match_row_by_canonical_url(rows, url, url_field="url"):
    """Match ``url`` against ``rows`` by canonical application URL.

    Returns a dict with ``status`` set to UNIQUE, NONE, or AMBIGUOUS.
    ``row`` is set only for UNIQUE; ``candidates`` lists every matching position in the
    materialized row snapshot. Ambiguity is reported explicitly and never resolved by
    choosing a row.
    """
    if rows is None:
        rows = []
    if isinstance(rows, (str, bytes, Mapping)):
        raise TypeError("rows must be an iterable of row dicts, not a string, bytes, or mapping")
    snapshot = list(rows)
    key = _canonical_or_empty(url)
    if not key:
        return {"status": MATCH_NONE, "row": None, "candidates": [], "canonical_url": ""}
    candidates = []
    for index, row in enumerate(snapshot):
        if not isinstance(row, dict):
            continue
        if _canonical_or_empty(row.get(url_field)) == key:
            candidates.append(index)
    if not candidates:
        return {"status": MATCH_NONE, "row": None, "candidates": [], "canonical_url": key}
    if len(candidates) > 1:
        return {"status": MATCH_AMBIGUOUS, "row": None, "candidates": candidates, "canonical_url": key}
    return {"status": MATCH_UNIQUE, "row": snapshot[candidates[0]], "candidates": candidates, "canonical_url": key}
