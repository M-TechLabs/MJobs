"""Pure ordered form-matching fallback resolver (MJ-REQ-130).

The specification fixes this fallback order for matching one logical field to
one control on a form:

1. stable adapter-specific selectors
2. labels
3. ARIA roles
4. semantic DOM
5. surrounding text
6. controlled fuzzy matching
7. visual/OCR fallback

This module only evaluates caller-supplied, value-free candidate evidence for
one current form observation. It does not read a page, invoke OCR or any visual
subsystem, fill a control, or submit a form. Callers must bind the
``adapter_selectors`` evidence to the active adapter's stable selector contract
before calling this resolver. The ``aria_roles`` evidence must come from
controls exposing a recognized ARIA form-control role and a matching
accessible name; callers normalize the extracted ``role`` attribute through
``normalize_aria_role`` before reporting that tier. Tiers are evaluated in the
fixed order above; the first tier with usable evidence decides the result and
later tiers (including OCR eligibility) are not consulted.

A tier is usable only when it yields exactly one distinct control identifier.
An ambiguous tier (more than one distinct control), malformed evidence, or an
uncontrolled fuzzy decision fails closed to manual review instead of falling
through to a lower-confidence source. A lower tier is never consulted while an
earlier tier is usable, so OCR eligibility is returned only when all six
non-OCR tiers are absent and the caller attests a literal-true trusted
visual/OCR capability. This result never authorizes or invokes OCR itself.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

STABLE_ADAPTER_SELECTORS = "STABLE_ADAPTER_SELECTORS"
LABELS = "LABELS"
ARIA_ROLES = "ARIA_ROLES"
SEMANTIC_DOM = "SEMANTIC_DOM"
SURROUNDING_TEXT = "SURROUNDING_TEXT"
CONTROLLED_FUZZY = "CONTROLLED_FUZZY"
VISUAL_OCR_FALLBACK = "VISUAL_OCR_FALLBACK"

MATCHING_ORDER = (
    STABLE_ADAPTER_SELECTORS,
    LABELS,
    ARIA_ROLES,
    SEMANTIC_DOM,
    SURROUNDING_TEXT,
    CONTROLLED_FUZZY,
    VISUAL_OCR_FALLBACK,
)

MATCHED = "MATCHED"
OCR_FALLBACK_ELIGIBLE = "OCR_FALLBACK_ELIGIBLE"
MANUAL_REVIEW_REQUIRED = "MANUAL_REVIEW_REQUIRED"

REASON_AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
REASON_AMBIGUOUS_FUZZY_MATCH = "AMBIGUOUS_FUZZY_MATCH"
REASON_INVALID_MATCH_EVIDENCE = "INVALID_MATCH_EVIDENCE"
REASON_OCR_FALLBACK_UNAVAILABLE = "OCR_FALLBACK_UNAVAILABLE"
REASON_OCR_CAPABILITY_ATTESTATION_INVALID = "OCR_CAPABILITY_ATTESTATION_INVALID"

MAX_CONTROL_ID_LENGTH = 200
MINIMUM_FUZZY_SCORE = 0.85
MINIMUM_FUZZY_MARGIN = 0.10

ARIA_FORM_ROLES = frozenset({
    "button",
    "checkbox",
    "combobox",
    "listbox",
    "radio",
    "searchbox",
    "slider",
    "spinbutton",
    "switch",
    "textbox",
})

_SIMPLE_TIERS = (
    STABLE_ADAPTER_SELECTORS,
    LABELS,
    ARIA_ROLES,
    SEMANTIC_DOM,
    SURROUNDING_TEXT,
)
_FUZZY_KEYS = {"control_id", "score"}


@dataclass(frozen=True, slots=True)
class FormMatchDecision:
    """Immutable outcome of ordered form matching for one logical field."""

    status: str
    tier: str | None
    control_id: str | None
    reason: str | None


class _InvalidEvidence(Exception):
    """Internal marker; malformed evidence is never retained or reported."""


def _valid_control_id(value):
    return (
        type(value) is str
        and 0 < len(value) <= MAX_CONTROL_ID_LENGTH
        and value.strip() == value
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def normalize_aria_role(value):
    """Return the first recognized ARIA form-control role token, or ``None``."""
    if type(value) is not str:
        return None
    for token in value.split():
        folded = token.casefold()
        if folded in ARIA_FORM_ROLES:
            return folded
    return None


def _unique_control_id(evidence):
    """Return ``(kind, control_id)`` where kind is MATCHED, ABSENT or ambiguous."""
    if evidence is None:
        return "ABSENT", None
    if type(evidence) is not list and type(evidence) is not tuple:
        raise _InvalidEvidence
    distinct = set()
    for candidate in evidence:
        if not _valid_control_id(candidate):
            raise _InvalidEvidence
        distinct.add(candidate)
    if not distinct:
        return "ABSENT", None
    if len(distinct) > 1:
        return "AMBIGUOUS", None
    return MATCHED, next(iter(distinct))


def _fuzzy_match(evidence):
    """Return ``(kind, control_id)`` for bounded, thresholded fuzzy evidence."""
    if evidence is None:
        return "ABSENT", None
    if type(evidence) is not list and type(evidence) is not tuple:
        raise _InvalidEvidence
    seen = set()
    scored = []
    for candidate in evidence:
        if type(candidate) is not dict or set(candidate) != _FUZZY_KEYS:
            raise _InvalidEvidence
        control_id = candidate["control_id"]
        if not _valid_control_id(control_id) or control_id in seen:
            raise _InvalidEvidence
        seen.add(control_id)
        score = candidate["score"]
        if (isinstance(score, bool) or not isinstance(score, (int, float))
                or not 0 <= score <= 1 or not math.isfinite(score)):
            raise _InvalidEvidence
        if score >= MINIMUM_FUZZY_SCORE:
            scored.append((float(score), control_id))
    if not scored:
        return "ABSENT", None
    scored.sort(key=lambda item: (-item[0], item[1]))
    if len(scored) == 1:
        return MATCHED, scored[0][1]
    top_score, top_control = scored[0]
    second_score = scored[1][0]
    # Rounding keeps the inclusive margin boundary deterministic for scores
    # such as 0.95 and 0.85 whose binary-float difference is slightly under 0.1.
    if round(top_score - second_score, 9) < MINIMUM_FUZZY_MARGIN:
        return "AMBIGUOUS_FUZZY", None
    return MATCHED, top_control


def _manual_review(tier, reason):
    return FormMatchDecision(MANUAL_REVIEW_REQUIRED, tier, None, reason)


def resolve_form_match(
    *,
    adapter_selectors=None,
    labels=None,
    aria_roles=None,
    semantic_dom=None,
    surrounding_text=None,
    fuzzy_candidates=None,
    trusted_visual_ocr_capability=False,
):
    """Resolve one logical field through the fixed seven-tier fallback order.

    Each of the first five tiers accepts ``None``, an empty list/tuple (source
    absent/unusable), or a list/tuple of distinct control identifiers that the
    caller observed for the field through that source. Identifiers must be
    non-empty, trimmed strings of at most ``MAX_CONTROL_ID_LENGTH`` characters
    with no control characters. Repeated identical identifiers are one control.

    ``fuzzy_candidates`` accepts ``None``, an empty list/tuple, or a list/tuple
    of exact ``{"control_id": str, "score": number}`` records. Scores must be
    finite numbers in ``[0, 1]``. Records below ``MINIMUM_FUZZY_SCORE`` are not
    matches; the highest scoring match must lead the runner-up by at least
    ``MINIMUM_FUZZY_MARGIN`` or the fuzzy tier fails closed as ambiguous.

    ``trusted_visual_ocr_capability`` is consulted only after every earlier tier
    is absent. Only the literal boolean ``True`` makes visual/OCR fallback
    eligible, and eligibility never invokes OCR.
    """
    simple_evidence = {
        STABLE_ADAPTER_SELECTORS: adapter_selectors,
        LABELS: labels,
        ARIA_ROLES: aria_roles,
        SEMANTIC_DOM: semantic_dom,
        SURROUNDING_TEXT: surrounding_text,
    }
    for tier in _SIMPLE_TIERS:
        try:
            kind, control_id = _unique_control_id(simple_evidence[tier])
        except _InvalidEvidence:
            return _manual_review(tier, REASON_INVALID_MATCH_EVIDENCE)
        if kind == "AMBIGUOUS":
            return _manual_review(tier, REASON_AMBIGUOUS_MATCH)
        if kind == MATCHED:
            return FormMatchDecision(MATCHED, tier, control_id, None)
        if kind != "ABSENT":  # pragma: no cover - defensive internal invariant
            return _manual_review(tier, REASON_INVALID_MATCH_EVIDENCE)

    try:
        kind, control_id = _fuzzy_match(fuzzy_candidates)
    except _InvalidEvidence:
        return _manual_review(CONTROLLED_FUZZY, REASON_INVALID_MATCH_EVIDENCE)
    if kind == "AMBIGUOUS_FUZZY":
        return _manual_review(CONTROLLED_FUZZY, REASON_AMBIGUOUS_FUZZY_MATCH)
    if kind == MATCHED:
        return FormMatchDecision(MATCHED, CONTROLLED_FUZZY, control_id, None)
    if kind != "ABSENT":  # pragma: no cover - defensive internal invariant
        return _manual_review(CONTROLLED_FUZZY, REASON_INVALID_MATCH_EVIDENCE)

    capability = trusted_visual_ocr_capability
    if capability is True:
        return FormMatchDecision(OCR_FALLBACK_ELIGIBLE, VISUAL_OCR_FALLBACK, None, None)
    if capability is False:
        return _manual_review(VISUAL_OCR_FALLBACK, REASON_OCR_FALLBACK_UNAVAILABLE)
    return _manual_review(
        VISUAL_OCR_FALLBACK, REASON_OCR_CAPABILITY_ATTESTATION_INVALID,
    )
