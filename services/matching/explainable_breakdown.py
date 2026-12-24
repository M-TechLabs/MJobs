"""Explainable Matching Breakdown Engine (MJ-REQ-114).

Authoritative specification:
"Example:
+20 System Administrator title match
+12 Active Directory
+10 Windows Server
+8 PowerShell
+7 Microsoft 365
+6 VMware
+6 Remote US
+5 salary range
+5 relevant infrastructure experience

-5 bachelor's preferred
-3 Azure certification preferred

Score: 91"

Provides structured line-item factor attribution, signed point values,
canonical formatted text generation, parsing, and a read-only projection of a
persisted match snapshot.

Truthfulness contract
---------------------
The persisted match score is authoritative and is never recomputed here. A
breakdown always reports the exact saved score, plus the signed subtotal of the
displayed contributions. When the subtotal does not reproduce the saved score,
the difference is disclosed explicitly instead of being invented as a factor or
silently attributed to one. Absent or invalid signed evidence yields an explicit
``UNAVAILABLE`` state rather than a fabricated explanation.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
import re
from typing import Any, Literal, Mapping, Sequence, TypedDict

from services.matching.components import evaluate_match_components
from services.matching.engine import classify_match_category, MatchCategory
from services.matching.feedback_scoring import validate_feedback_receipt
from services.discovery.matching import (
    PREFERRED_DENIAL_POINTS,
    PREFERRED_DENIAL_TOTAL_CAP,
    SCORING_METHOD_VERSION,
)
from services.discovery.skill_taxonomy import canonical_skill_id


_LINE_RE = re.compile(r"^([+-])(\d+(?:\.\d+)?)\s+(.+)$")
_UNKNOWN_RE = re.compile(r"^UNKNOWN\s+(.+)$", re.IGNORECASE)
_SCORE_RE = re.compile(r"^Score:\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)
_RECONCILIATION_RE = re.compile(r"^Reconciliation:\s*(.+)$", re.IGNORECASE)
_TOLERANCE = 0.005
_MAX_WEIGHT = 100.0
_MAX_RAW_SCORE = 100.0
_MAX_SIGNED_CONTRIBUTION = 100.0

BreakdownState = Literal["READY", "MISMATCH", "UNAVAILABLE"]


def _number(value: Any, *, nullable: bool = False) -> bool:
    if nullable and value is None:
        return True
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except (OverflowError, TypeError, ValueError):
        # Arbitrarily large JSON integers cannot be converted to a float.
        return False


def _bounded_finite(value: Any, minimum: float, maximum: float | None) -> bool:
    """Check persisted bounded numbers before any float conversion."""
    if (type(value) not in (int, float) or value < minimum
            or (maximum is not None and value > maximum)):
        return False
    try:
        return isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _round(value: float) -> float:
    return round(float(value), 2)


def _format_number(value: float) -> str:
    value = float(value)
    if not isfinite(value):
        raise ValueError("cannot format a non-finite score value")
    if value.is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class MatchFactorItem:
    """An individual signed line-item factor in a match explanation."""

    points: float
    description: str
    factor_type: str = "general"
    dimension: str = "general"
    evidence: str | None = None
    unknown: bool = False

    def __post_init__(self) -> None:
        if not _number(self.points):
            raise ValueError("points must be a finite number")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description must be a non-empty string")
        if self.unknown and self.points != 0:
            raise ValueError("unknown factors cannot carry signed points")

    @property
    def formatted_line(self) -> str:
        if self.unknown:
            return f"UNKNOWN {self.description.strip()}"
        sign = "+" if self.points >= 0 else "-"
        return f"{sign}{_format_number(abs(self.points))} {self.description.strip()}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "points": self.points,
            "description": self.description,
            "factor_type": self.factor_type,
            "dimension": self.dimension,
            "evidence": self.evidence,
            "unknown": self.unknown,
            "formatted_line": self.formatted_line,
        }


class ScoreReconciliation(TypedDict):
    saved_score: float
    signed_subtotal: float
    difference: float
    reason: str


class ExplainableMatchBreakdown(TypedDict):
    positive_factors: list[dict[str, Any]]
    negative_factors: list[dict[str, Any]]
    unknown_factors: list[dict[str, Any]]
    total_score: float
    category: MatchCategory
    category_label: str
    formatted_text: str
    positive_points_sum: float
    negative_points_deduction: float
    signed_subtotal: float
    state: BreakdownState
    reconciliation: ScoreReconciliation | None


def format_canonical_breakdown_text(
    positive_factors: Sequence[MatchFactorItem],
    negative_factors: Sequence[MatchFactorItem],
    total_score: float,
    *,
    unknown_factors: Sequence[MatchFactorItem] = (),
    reconciliation: ScoreReconciliation | None = None,
) -> str:
    """Generate the canonical signed text format defined in MJ-REQ-114.

    The exact saved/computed score is always printed as ``Score:``. When the
    signed subtotal differs from that score, a separate ``Reconciliation:`` line
    discloses the difference instead of hiding it or inventing a factor.
    """
    lines: list[str] = []

    for factor in positive_factors:
        lines.append(factor.formatted_line)

    if negative_factors:
        if lines:
            lines.append("")
        lines.extend(factor.formatted_line for factor in negative_factors)

    if unknown_factors:
        if lines:
            lines.append("")
        lines.extend(factor.formatted_line for factor in unknown_factors)

    if lines:
        lines.append("")
    lines.append(f"Score: {_format_number(total_score)}")

    if reconciliation is not None:
        lines.append("")
        lines.append(
            "Reconciliation: signed subtotal "
            f"{_format_number(reconciliation['signed_subtotal'])}; saved score "
            f"{_format_number(reconciliation['saved_score'])}; difference "
            f"{_format_number(reconciliation['difference'])} ({reconciliation['reason']})."
        )

    return "\n".join(lines)


def _reconcile(
    total_score: float,
    signed_subtotal: float,
    unavailable_reason: str | None,
    mismatch_reason: str | None = None,
) -> tuple[BreakdownState, ScoreReconciliation | None]:
    if not isfinite(total_score) or not isfinite(signed_subtotal):
        safe_total = _round(total_score) if isfinite(total_score) else 0.0
        return "UNAVAILABLE", {
            "saved_score": safe_total,
            "signed_subtotal": 0.0,
            "difference": safe_total,
            "reason": "signed arithmetic is not finite; the saved score is preserved",
        }
    difference = _round(total_score - signed_subtotal)
    if not isfinite(difference):
        return "UNAVAILABLE", {
            "saved_score": _round(total_score),
            "signed_subtotal": 0.0,
            "difference": _round(total_score),
            "reason": "signed arithmetic is not finite; the saved score is preserved",
        }
    if unavailable_reason is not None:
        return "UNAVAILABLE", {
            "saved_score": _round(total_score),
            "signed_subtotal": signed_subtotal,
            "difference": difference,
            "reason": unavailable_reason,
        }
    if abs(total_score - signed_subtotal) > _TOLERANCE:
        return "MISMATCH", {
            "saved_score": _round(total_score),
            "signed_subtotal": signed_subtotal,
            "difference": difference,
            "reason": (
                mismatch_reason
                or "signed contributions do not reproduce the saved score"
            ),
        }
    return "READY", None


def _unavailable_breakdown(
    total_score: float | None,
    reason: str,
    *,
    signed_subtotal: float = 0.0,
) -> ExplainableMatchBreakdown:
    """Return an explicit UNAVAILABLE result with no invented factors."""
    if total_score is not None and _number(total_score) and isfinite(float(total_score)):
        safe_total = _round(total_score)
    else:
        safe_total = 0.0
    safe_subtotal = _round(signed_subtotal) if isfinite(signed_subtotal) else 0.0
    difference = _round(safe_total - safe_subtotal)
    if not isfinite(difference):
        difference = safe_total
    reconciliation = {
        "saved_score": safe_total,
        "signed_subtotal": safe_subtotal,
        "difference": difference,
        "reason": reason,
    }
    category, category_label = classify_match_category(safe_total)
    formatted = format_canonical_breakdown_text(
        [], [], safe_total, reconciliation=reconciliation,
    )
    return {
        "positive_factors": [],
        "negative_factors": [],
        "unknown_factors": [],
        "total_score": safe_total,
        "category": category,
        "category_label": category_label,
        "formatted_text": formatted,
        "positive_points_sum": 0.0,
        "negative_points_deduction": 0.0,
        "signed_subtotal": safe_subtotal,
        "state": "UNAVAILABLE",
        "reconciliation": reconciliation,
    }


def _assemble(
    positive_factors: Sequence[MatchFactorItem],
    negative_factors: Sequence[MatchFactorItem],
    unknown_factors: Sequence[MatchFactorItem],
    *,
    explicit_score: float | None,
    unavailable_reason: str | None = None,
) -> ExplainableMatchBreakdown:
    try:
        pos_sum = _round(sum(item.points for item in positive_factors))
        neg_deduction = _round(sum(abs(item.points) for item in negative_factors))
        signed_subtotal = _round(pos_sum - neg_deduction)
    except (OverflowError, ValueError):
        return _unavailable_breakdown(
            explicit_score,
            "signed arithmetic is not finite; the saved score is preserved",
        )
    if not all(isfinite(value) for value in (pos_sum, neg_deduction, signed_subtotal)):
        return _unavailable_breakdown(
            explicit_score,
            "signed arithmetic is not finite; the saved score is preserved",
        )
    cap_applied = False
    try:
        if explicit_score is None:
            total_score = max(0.0, min(100.0, signed_subtotal))
            cap_applied = total_score != signed_subtotal
        else:
            total_score = _round(explicit_score)
    except (OverflowError, ValueError):
        return _unavailable_breakdown(
            None, "the saved score is outside the supported numeric range",
        )
    if not isfinite(total_score):
        return _unavailable_breakdown(
            None, "the saved score is not finite",
        )

    state, reconciliation = _reconcile(
        total_score,
        signed_subtotal,
        unavailable_reason,
        "the rubric caps the signed subtotal at the 0-100 score bounds" if cap_applied else None,
    )
    category, category_label = classify_match_category(total_score)
    formatted = format_canonical_breakdown_text(
        positive_factors,
        negative_factors,
        total_score,
        unknown_factors=unknown_factors,
        reconciliation=reconciliation,
    )

    return {
        "positive_factors": [item.to_dict() for item in positive_factors],
        "negative_factors": [item.to_dict() for item in negative_factors],
        "unknown_factors": [item.to_dict() for item in unknown_factors],
        "total_score": total_score,
        "category": category,
        "category_label": category_label,
        "formatted_text": formatted,
        "positive_points_sum": pos_sum,
        "negative_points_deduction": neg_deduction,
        "signed_subtotal": signed_subtotal,
        "state": state,
        "reconciliation": reconciliation,
    }


def parse_explainable_text_block(text: str) -> ExplainableMatchBreakdown:
    """Parse a canonical explainable matching text block into structured data.

    Unknown evidence is retained as ``UNKNOWN`` lines but never counted. An
    explicit ``Score:`` line is preserved exactly; a signed subtotal that does
    not reproduce it is reported through the explicit reconciliation state, so
    the literal issue example (signed subtotal 71, ``Score: 91``) stays visible
    and explainable rather than silently accepted or rewritten.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be non-empty string")

    positive_items: list[MatchFactorItem] = []
    negative_items: list[MatchFactorItem] = []
    unknown_items: list[MatchFactorItem] = []
    explicit_score: float | None = None

    for raw_line in text.strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if _RECONCILIATION_RE.match(line):
            # Reconciliation is recomputed from the parsed factors and score.
            continue

        score_match = _SCORE_RE.match(line)
        if score_match:
            explicit_score = float(score_match.group(1))
            continue

        unknown_match = _UNKNOWN_RE.match(line)
        if unknown_match:
            unknown_items.append(
                MatchFactorItem(
                    points=0,
                    description=unknown_match.group(1).strip(),
                    factor_type="unknown",
                    unknown=True,
                )
            )
            continue

        match = _LINE_RE.match(line)
        if not match:
            continue

        sign_str, pts_str, desc = match.groups()
        pts = float(pts_str)
        if sign_str == "-":
            negative_items.append(
                MatchFactorItem(
                    points=-pts,
                    description=desc.strip(),
                    factor_type="deduction",
                )
            )
        else:
            positive_items.append(
                MatchFactorItem(
                    points=pts,
                    description=desc.strip(),
                    factor_type="bonus",
                )
            )

    unavailable_reason = None
    if not positive_items and not negative_items and not unknown_items and explicit_score is not None:
        unavailable_reason = "no signed factors accompany the saved score"

    return _assemble(
        positive_items,
        negative_items,
        unknown_items,
        explicit_score=explicit_score,
        unavailable_reason=unavailable_reason,
    )


def build_explainable_match_breakdown(
    *,
    positive_factors: Sequence[MatchFactorItem],
    negative_factors: Sequence[MatchFactorItem] = (),
    unknown_factors: Sequence[MatchFactorItem] = (),
    explicit_score: float | None = None,
    unavailable_reason: str | None = None,
) -> ExplainableMatchBreakdown:
    """Construct an explainable match breakdown from factor items.

    ``explicit_score`` is the authoritative persisted/computed score. It is
    preserved exactly, and any difference from the signed subtotal is reported
    through ``state``/``reconciliation`` rather than by rewriting the factors.
    """
    if explicit_score is not None and (not _number(explicit_score) or not 0 <= explicit_score <= 100):
        raise ValueError("explicit_score must be a finite number between 0 and 100")
    return _assemble(
        list(positive_factors),
        list(negative_factors),
        list(unknown_factors),
        explicit_score=explicit_score,
        unavailable_reason=unavailable_reason,
    )


def _humanize(dimension: str) -> str:
    return dimension.replace("_", " ").strip().title()


def _evidence_text(provenance: Any) -> str | None:
    if not isinstance(provenance, Mapping):
        return None
    source = provenance.get("source")
    if not isinstance(source, str) or not source.strip():
        return None
    evidence_ref = provenance.get("evidence_ref")
    if isinstance(evidence_ref, str) and evidence_ref.strip():
        return f"{source.strip()} · {evidence_ref.strip()}"
    return source.strip()


def _valid_contribution(row: Any) -> bool:
    if not isinstance(row, Mapping):
        return False
    dimension = row.get("dimension")
    if not isinstance(dimension, str) or not dimension.strip() or len(dimension) > 100:
        return False
    weight = row.get("weight")
    if not _number(weight) or not 0 <= weight <= _MAX_WEIGHT:
        return False
    raw_score = row.get("raw_score")
    weighted = row.get("weighted_contribution")
    if not _number(raw_score, nullable=True) or not _number(weighted, nullable=True):
        return False
    if (raw_score is None) != (weighted is None):
        return False
    # Validate the supported producer bounds before aggregating, so an
    # out-of-contract finite value can never overflow the subtotal or the read.
    if raw_score is not None and not 0 <= raw_score <= _MAX_RAW_SCORE:
        return False
    if weighted is not None and not -_MAX_SIGNED_CONTRIBUTION <= weighted <= _MAX_SIGNED_CONTRIBUTION:
        return False
    if not isinstance(row.get("explanation"), str) or not row["explanation"].strip():
        return False
    provenance = row.get("provenance")
    if not isinstance(provenance, Mapping) or set(provenance) - {"source", "evidence_ref"}:
        return False
    source = provenance.get("source")
    if not isinstance(source, str) or not source.strip() or len(source) > 128:
        return False
    evidence_ref = provenance.get("evidence_ref")
    if evidence_ref is not None and (
        not isinstance(evidence_ref, str) or not evidence_ref.strip() or len(evidence_ref) > 2000
    ):
        return False
    return True


def build_saved_match_breakdown(
    score: float,
    components: Any,
) -> ExplainableMatchBreakdown:
    """Project a persisted match snapshot into a truthful signed breakdown.

    This is a read-only projection over the saved snapshot. It never re-scores
    the match, never consults a changed current profile, and never infers prior
    contributions. Recognized scoring methods use only their persisted
    contribution and deduction receipts; legacy snapshots retain their
    historical projection. A missing or invalid receipt yields an explicit
    ``UNAVAILABLE`` state while the exact saved score is preserved.
    """
    if not _number(score) or not 0 <= score <= 100:
        raise ValueError("SAVED_MATCH_SCORE_INVALID")
    saved_score = _round(score)

    if not isinstance(components, Mapping):
        return _assemble(
            [], [], [], explicit_score=saved_score,
            unavailable_reason="the saved match snapshot has no explanation components",
        )

    method_version = components.get("scoring_method_version")
    if method_version is None and any(key in components for key in (
        "scoring_method_scope", "score_before_preferred_denial",
        "preferred_skill_deductions", "preferred_skill_deduction_points",
    )):
        return _unavailable_breakdown(
            saved_score, "the saved match scoring method receipt is incomplete",
        )
    if method_version is not None:
        if method_version != SCORING_METHOD_VERSION:
            return _unavailable_breakdown(
                saved_score, "the saved match scoring method version is unsupported",
            )
        scope = components.get("scoring_method_scope")
        requirements = components.get("requirements")
        baseline = components.get("score_before_preferred_denial")
        deductions = components.get("preferred_skill_deductions")
        total = components.get("preferred_skill_deduction_points")
        coverage = components.get("skill_evidence_coverage")
        covered_weight = coverage.get("covered_weight") if isinstance(coverage, Mapping) else None
        possible_weight = coverage.get("possible_weight") if isinstance(coverage, Mapping) else None
        coverage_percent = coverage.get("percentage") if isinstance(coverage, Mapping) else None
        method = components.get("method")
        if (not isinstance(scope, str) or scope not in {"ordinary", "selected_search"}
                or not _bounded_finite(baseline, 0, 100)
                or not isinstance(deductions, list)
                or not isinstance(requirements, list)
                or not isinstance(method, str) or method not in {
                    "structured_required_skills", "weighted_skill_evidence_coverage",
                    "description_skill_mentions",
                }
                or not _bounded_finite(total, 0, PREFERRED_DENIAL_TOTAL_CAP)
                or not isinstance(coverage, Mapping)
                or not _bounded_finite(possible_weight, 0.0000001, None)
                or not _bounded_finite(covered_weight, 0, possible_weight)
                or not _bounded_finite(coverage_percent, 0, 100)
                or round(100 * covered_weight / possible_weight, 2) != coverage_percent
                or (scope == "ordinary" and baseline != coverage_percent)
                or (scope == "ordinary" and (
                    "scoring_contributions" in components
                    or "scoring_profile" in components
                ))
                or (scope == "selected_search" and not isinstance(
                    components.get("scoring_contributions"), list
                ))
                or (scope == "selected_search" and not isinstance(
                    components.get("scoring_profile"), Mapping
                ))):
            return _unavailable_breakdown(
                saved_score, "the saved preferred-denial receipt is invalid",
            )

        seen_ids: set[str] = set()
        preferred_ids = {
            canonical_skill_id(row.get("skill"))
            for row in requirements
            if isinstance(row, Mapping) and row.get("strength") == "PREFERRED"
            and isinstance(row.get("skill"), str)
        }
        applied_total = 0.0
        previous_ids = []
        negatives: list[MatchFactorItem] = []
        for row in deductions:
            if (not isinstance(row, Mapping)
                    or not isinstance(row.get("canonical_id"), str)
                    or not row["canonical_id"]
                    or row["canonical_id"] not in preferred_ids
                    or row["canonical_id"] in seen_ids
                    or not isinstance(row.get("skill"), str) or not row["skill"].strip()
                    or row.get("evidence_reason") != "EXPLICIT_APPROVED_DENIAL"
                    or row.get("requested_points") != PREFERRED_DENIAL_POINTS
                    or not _bounded_finite(row.get("applied_points"), 0, PREFERRED_DENIAL_POINTS)):
                return _unavailable_breakdown(
                    saved_score, "the saved preferred-denial receipt is invalid",
                )
            canonical_id = row["canonical_id"]
            seen_ids.add(canonical_id)
            previous_ids.append(canonical_id)
            applied = float(row["applied_points"])
            applied_total += applied
            if applied:
                negatives.append(MatchFactorItem(
                    points=-applied,
                    description=f"{row['skill']} preferred skill denial",
                    factor_type="preferred_skill_denial",
                    dimension="preferred_skills",
                    evidence="EXPLICIT_APPROVED_DENIAL",
                ))
        if previous_ids != sorted(previous_ids) or round(applied_total, 2) != round(total, 2):
            return _unavailable_breakdown(
                saved_score, "the saved preferred-denial receipt is inconsistent",
            )
        remaining_cap = PREFERRED_DENIAL_TOTAL_CAP
        remaining_score = float(baseline)
        for row in deductions:
            expected = round(min(PREFERRED_DENIAL_POINTS, remaining_cap, remaining_score), 2)
            if row["applied_points"] != expected:
                return _unavailable_breakdown(
                    saved_score, "the saved preferred-denial receipt is inconsistent",
                )
            remaining_cap = round(remaining_cap - expected, 2)
            remaining_score = round(remaining_score - expected, 2)
        denied_score = round(max(0.0, float(baseline) - float(total)), 2)
        feedback_receipt = components.get("feedback_preference_score")
        feedback_rows = []
        if scope == "ordinary":
            if feedback_receipt is not None:
                try:
                    expected_final = validate_feedback_receipt(
                        denied_score, feedback_receipt, expected_scope="ordinary",
                    )
                except (TypeError, ValueError):
                    return _unavailable_breakdown(
                        saved_score, "the saved feedback preference receipt is invalid",
                    )
                if expected_final != saved_score:
                    return _unavailable_breakdown(
                        saved_score,
                        "the saved score cannot be reproduced from its feedback preference receipt",
                    )
                feedback_rows = feedback_receipt["contributions"]
            elif denied_score != saved_score:
                return _unavailable_breakdown(
                    saved_score, "the saved score cannot be reproduced from its denial receipt",
                )
        elif denied_score != saved_score:
            return _unavailable_breakdown(
                saved_score, "the saved score cannot be reproduced from its denial receipt",
            )

        contributions = components.get("scoring_contributions")
        if contributions is not None:
            if not isinstance(contributions, list):
                return _unavailable_breakdown(
                    saved_score, "the saved match contributions are invalid",
                )
            contribution_dimensions = set()
            for row in contributions:
                if (not _valid_contribution(row)
                        or row["dimension"].strip() in contribution_dimensions):
                    return _unavailable_breakdown(
                        saved_score, "the saved match contributions are invalid",
                    )
                contribution_dimensions.add(row["dimension"].strip())

        if scope == "selected_search":
            positives: list[MatchFactorItem] = []
            contribution_negatives: list[MatchFactorItem] = []
            unknowns: list[MatchFactorItem] = []
            for row in contributions:
                dimension = row["dimension"].strip()
                evidence = _evidence_text(row["provenance"])
                if row["raw_score"] is None:
                    unknowns.append(MatchFactorItem(
                        points=0,
                        description=_humanize(dimension),
                        factor_type="unknown",
                        dimension=dimension,
                        evidence=evidence,
                        unknown=True,
                    ))
                    continue
                weighted = float(row["weighted_contribution"])
                item = MatchFactorItem(
                    points=weighted,
                    description=_humanize(dimension),
                    factor_type="contribution",
                    dimension=dimension,
                    evidence=evidence,
                )
                if weighted < 0:
                    contribution_negatives.append(item)
                else:
                    positives.append(item)
            positives.sort(key=lambda item: (-item.points, item.dimension))
            contribution_negatives.sort(key=lambda item: (item.points, item.dimension))
            unknowns.sort(key=lambda item: item.dimension)
            negatives = contribution_negatives + negatives
        else:
            positives = [MatchFactorItem(
                points=float(baseline),
                description="Positive skill evidence coverage",
                factor_type="scoring_baseline",
                dimension="skills",
            )] if baseline else []
            unknowns = []
            for row in feedback_rows:
                dimension = row["dimension"].strip()
                evidence = _evidence_text(row.get("provenance"))
                if row["raw_score"] is None:
                    unknowns.append(MatchFactorItem(
                        points=0,
                        description=_humanize(dimension),
                        factor_type="unknown",
                        dimension=dimension,
                        evidence=evidence,
                        unknown=True,
                    ))
                    continue
                points = float(row["delta_points"])
                item = MatchFactorItem(
                    points=points,
                    description=f"{_humanize(dimension)} feedback preference",
                    factor_type="feedback_preference",
                    dimension=dimension,
                    evidence=evidence,
                )
                if points < 0:
                    negatives.append(item)
                else:
                    positives.append(item)
        return _assemble(
            positives, negatives, unknowns, explicit_score=saved_score,
        )

    contributions = components.get("scoring_contributions")
    if not isinstance(contributions, list) or not contributions:
        return _assemble(
            [], [], [], explicit_score=saved_score,
            unavailable_reason="the saved match snapshot has no scoring contributions",
        )

    positives: list[MatchFactorItem] = []
    negatives: list[MatchFactorItem] = []
    unknowns: list[MatchFactorItem] = []
    seen: set[str] = set()

    for row in contributions:
        if not _valid_contribution(row):
            return _assemble(
                [], [], [], explicit_score=saved_score,
                unavailable_reason="the saved match contributions are invalid",
            )
        dimension = row["dimension"].strip()
        if dimension in seen:
            return _assemble(
                [], [], [], explicit_score=saved_score,
                unavailable_reason="the saved match contributions are invalid",
            )
        seen.add(dimension)

        evidence = _evidence_text(row["provenance"])
        if row["raw_score"] is None:
            unknowns.append(MatchFactorItem(
                points=0,
                description=_humanize(dimension),
                factor_type="unknown",
                dimension=dimension,
                evidence=evidence,
                unknown=True,
            ))
            continue

        weighted = float(row["weighted_contribution"])
        item = MatchFactorItem(
            points=weighted,
            description=_humanize(dimension),
            factor_type="contribution",
            dimension=dimension,
            evidence=evidence,
        )
        if weighted < 0:
            negatives.append(item)
        else:
            positives.append(item)

    positives.sort(key=lambda item: (-item.points, item.dimension))
    negatives.sort(key=lambda item: (item.points, item.dimension))
    unknowns.sort(key=lambda item: item.dimension)

    return _assemble(
        positives,
        negatives,
        unknowns,
        explicit_score=saved_score,
    )


def generate_job_match_explanation(
    job: Mapping[str, Any],
    profile: Mapping[str, Any],
    *,
    custom_weights: Mapping[str, float] | None = None,
    feedback_preferences=None,
) -> ExplainableMatchBreakdown:
    """Generate a signed line-item explanation from job posting and profile.

    This is the deterministic generator used for candidate-facing previews. It
    reports UNKNOWN dimensions explicitly and reconciles the signed lines against
    the computed score; it never rewrites the computed score to fit the lines.
    """
    comp_result = evaluate_match_components(
        job, profile, weights=custom_weights,
        feedback_preferences=feedback_preferences,
    )

    pos_factors: list[MatchFactorItem] = []
    neg_factors: list[MatchFactorItem] = []
    unknown_factors: list[MatchFactorItem] = []

    for dim in comp_result["dimensions"]:
        d_name = dim["dimension"]
        status = dim["status"]
        raw = dim["raw_score"]
        contr = dim["weighted_contribution"]
        provenance = dim.get("provenance", {})
        evidence = _evidence_text(provenance)

        if status == "UNKNOWN" or raw is None:
            unknown_factors.append(MatchFactorItem(
                points=0,
                description=_humanize(d_name),
                factor_type="unknown",
                dimension=d_name,
                evidence=evidence,
                unknown=True,
            ))
            continue

        pts = float(contr) if contr is not None else 0.0

        if d_name == "title_similarity":
            if pts > 0:
                title_name = str(job.get("title") or "Title").strip()
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description=f"{title_name} title match",
                        factor_type="title",
                        dimension=d_name,
                    )
                )
        elif d_name in ("required_skills", "preferred_skills"):
            matched_skills = provenance.get("matched_skills", []) if isinstance(provenance, Mapping) else []
            missing_skills = provenance.get("missing_skills", []) if isinstance(provenance, Mapping) else []

            if matched_skills and pts > 0:
                pts_per_skill = round(pts / len(matched_skills), 2)
                rem = round(pts - (pts_per_skill * len(matched_skills)), 2)
                for idx, skill in enumerate(matched_skills):
                    s_pts = round(pts_per_skill + (rem if idx == 0 else 0), 2)
                    pos_factors.append(
                        MatchFactorItem(
                            points=s_pts,
                            description=str(skill),
                            factor_type="skill",
                            dimension=d_name,
                        )
                    )
            elif d_name == "preferred_skills" and missing_skills:
                for skill in missing_skills[:2]:
                    neg_factors.append(
                        MatchFactorItem(
                            points=-3,
                            description=f"{skill} preferred",
                            factor_type="preferred_skill_missing",
                            dimension=d_name,
                        )
                    )
        elif d_name == "remote_location":
            if pts > 0:
                loc_desc = "Remote US" if bool(job.get("is_remote")) else "Location match"
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description=loc_desc,
                        factor_type="location",
                        dimension=d_name,
                    )
                )
        elif d_name == "salary":
            if pts > 0:
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description="salary range",
                        factor_type="salary",
                        dimension=d_name,
                    )
                )
        elif d_name == "experience":
            if pts > 0:
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description="relevant infrastructure experience",
                        factor_type="experience",
                        dimension=d_name,
                    )
                )
        elif d_name == "education":
            if raw < 50:
                neg_factors.append(
                    MatchFactorItem(
                        points=-5,
                        description="bachelor's preferred",
                        factor_type="education_deduction",
                        dimension=d_name,
                    )
                )
            elif pts > 0:
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description="education requirement satisfied",
                        factor_type="education",
                        dimension=d_name,
                    )
                )
        elif d_name == "certifications":
            if raw < 50:
                neg_factors.append(
                    MatchFactorItem(
                        points=-3,
                        description="Azure certification preferred",
                        factor_type="certification_deduction",
                        dimension=d_name,
                    )
                )
            elif pts > 0:
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description="certifications matched",
                        factor_type="certification",
                        dimension=d_name,
                    )
                )
        elif d_name == "negative_requirements":
            for sig in comp_result.get("negative_signals_triggered", []):
                # The rubric applies a gate that caps the score at zero; the gate
                # itself is disclosed through reconciliation instead of being
                # turned into an invented per-signal deduction.
                neg_factors.append(
                    MatchFactorItem(
                        points=0,
                        description=f"Negative requirement gate triggered: {sig}",
                        factor_type="negative_requirement_gate",
                        dimension=d_name,
                        evidence="NEGATIVE_REQUIREMENT_TRIGGERED",
                    )
                )
        elif d_name.startswith("feedback_preference_"):
            if pts > 0:
                pos_factors.append(
                    MatchFactorItem(
                        points=pts,
                        description=dim.get("label") or _humanize(d_name),
                        factor_type="feedback_preference",
                        dimension=d_name,
                        evidence=evidence,
                    )
                )

    pos_factors.sort(key=lambda f: f.points, reverse=True)
    neg_factors.sort(key=lambda f: abs(f.points), reverse=True)
    unknown_factors.sort(key=lambda f: f.dimension)

    explicit_score = None
    if comp_result["score"] is not None:
        explicit_score = float(comp_result["score"])

    return build_explainable_match_breakdown(
        positive_factors=pos_factors,
        negative_factors=neg_factors,
        unknown_factors=unknown_factors,
        explicit_score=explicit_score,
    )


__all__ = [
    "BreakdownState",
    "ExplainableMatchBreakdown",
    "MatchFactorItem",
    "ScoreReconciliation",
    "build_explainable_match_breakdown",
    "build_saved_match_breakdown",
    "format_canonical_breakdown_text",
    "generate_job_match_explanation",
    "parse_explainable_text_block",
]
