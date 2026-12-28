"""Fail-closed MJ-REQ-140 confidence-gate policy over existing decisions.

The policy validates evidence already persisted by the existing decision
points rather than creating a new submission path:

- adapter confidence: derived score and configured threshold in admission.
- field classification confidence: preflight maps and classification receipts.
- unresolved required questions: preflight result, reason, missing rows and
  answer-review gates.
- validated documents: DOCUMENTS_VALIDATED evidence bound to current rows.
- duplicate-submission check: durable route/tracking evidence in admission.
- source policy: source autosubmit gate in admission.
- user rule: application rules and the refusal-only auto-submit rule gate.

Missing, malformed or contradictory evidence is refused. Nothing here fetches,
writes, submits, or enables external or automatic final submission.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

PASS = "PASS"
DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE = 80.0
_REVIEW_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_MAX_PREFLIGHT_ROWS = 200
_MAX_QUESTION_LABEL = 300
_MAPPING_REQUIREMENT_KEYS = (
    "fact_ids", "answer_ids", "profile_paths", "document_kinds",
    "application_context",
)
_CONFIDENCE_MAPPING_KEYS = frozenset({
    "question_id", "field_id", "question", "label",
    *_MAPPING_REQUIREMENT_KEYS,
    "metadata_provider", "metadata_tenant", "metadata_requisition",
    "metadata_revision",
})
_CONFIDENCE_MAPPING_REVISION_KEYS = frozenset({
    "metadata_provider", "metadata_tenant", "metadata_requisition",
    "metadata_revision",
})
_ORDINARY_MOCK_QUESTION_ORDER = (
    "name", "email", "resume", "cover-letter", "country", "remote",
    "fixture_question", "application-id", "optional_note", "region",
)
_ORDINARY_MOCK_QUESTION_LABELS = {
    "name": frozenset({"Name"}),
    "email": frozenset({"Email"}),
    "resume": frozenset({"Resume"}),
    "cover-letter": frozenset({"Cover letter"}),
    "country": frozenset({"Country"}),
    "remote": frozenset({"Remote work", "Remote role"}),
    "fixture_question": frozenset({
        "Fictional test question", "Approved fixture answer",
    }),
    "application-id": frozenset({"Application ID"}),
    "optional_note": frozenset({"Optional note"}),
    "region": frozenset({"Region", "State or province"}),
}
_ANSWER_REVIEW_KEYS = frozenset({
    "question_id", "fingerprint", "reason", "review_required",
})
_DOCUMENT_VALIDATION_KEYS = frozenset({
    "validator", "profile_version", "documents",
})
_DOCUMENT_EVIDENCE_REQUIRED_KEYS = frozenset({
    "id", "fact_ids", "sha256", "claim_validation",
})
_DOCUMENT_EVIDENCE_ALLOWED_KEYS = _DOCUMENT_EVIDENCE_REQUIRED_KEYS | frozenset({
    "jd_quality_audit",
})
UNRESOLVED_QUESTION_REASONS = frozenset({
    "UNMAPPED_REQUIRED_QUESTION",
    "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
    "LEGAL_PROFILE_VALUE_UNAVAILABLE",
    "UNSUPPORTED_ATS",
    "QUESTION_METADATA_UNAVAILABLE",
    "INVALID_QUESTION_METADATA",
    "INVALID_ANSWER_REVIEW_POLICY",
    "ANSWER_REVIEW_SENSITIVE_QUESTION",
    "ANSWER_REVIEW_CHANGED_ANSWER",
    "ANSWER_REVIEW_UNKNOWN_ANSWER",
    "ANSWER_REVIEW_CONFLICTING_ANSWERS",
    "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED",
})
_SENSITIVE_QUESTION_REASON = "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"
_ANSWER_REVIEW_SENSITIVE_REASON = "SENSITIVE_QUESTION"


def _valid_confidence_score(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(numeric) and 0.0 <= numeric <= 100.0


def field_classification_confidence_acceptable(
        preflight: object,
        *,
        minimum_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
        expected_identities: object = None,
) -> bool:
    """Validate persisted field-classification confidence evidence fail closed.

    Absent optional evidence keeps legacy preflight compatibility. Present
    evidence must be bounded, finite, meet the configured threshold, and agree
    between the persisted minimum and the complete field map.
    """
    if not isinstance(preflight, Mapping) or not _valid_confidence_score(minimum_confidence):
        return False
    threshold = float(minimum_confidence)
    has_minimum = "min_field_classification_confidence" in preflight
    has_map = "field_confidences" in preflight
    if not has_minimum and not has_map:
        return True
    map_minimum = None
    if has_map:
        scores = preflight["field_confidences"]
        if not isinstance(scores, Mapping) or not scores:
            return False
        if expected_identities is not None:
            if (isinstance(expected_identities, (str, bytes))
                    or not expected_identities):
                return False
            try:
                expected = set(expected_identities)
            except TypeError:
                return False
            if (not expected
                    or any(not isinstance(item, str) or not item
                           for item in expected)
                    or set(scores) != expected):
                return False
        numeric_scores = []
        for key, score in scores.items():
            if not isinstance(key, str) or not key or not _valid_confidence_score(score):
                return False
            numeric = float(score)
            if numeric < threshold:
                return False
            numeric_scores.append(numeric)
        map_minimum = min(numeric_scores)
    if has_minimum:
        raw_minimum = preflight["min_field_classification_confidence"]
        if not _valid_confidence_score(raw_minimum):
            return False
        minimum_value = float(raw_minimum)
        if minimum_value < threshold:
            return False
        if map_minimum is not None and minimum_value != map_minimum:
            return False
    return True


def _ordinary_mock_confidence_contract() -> tuple[
        frozenset[str], frozenset[str], dict[str, dict[str, list[str]]]]:
    """Return the bounded ordinary-mock question and stage identity contract."""
    from services.applications.form_classification_receipts import (
        _CONDITIONAL_QUESTION_ABSENCE,
        _MOCK_STAGE_IDENTITIES,
        _OPTIONAL_QUESTION_ABSENCE,
        _QUESTION_CONTROLS,
        _QUESTION_REQUIREMENTS,
    )

    question_ids = (
        frozenset(_QUESTION_CONTROLS)
        | frozenset(_OPTIONAL_QUESTION_ABSENCE)
        | frozenset(_CONDITIONAL_QUESTION_ABSENCE)
    )
    expected_requirements: dict[str, dict[str, list[str]]] = {}
    for question_id in question_ids:
        expected = {key: [] for key in _MAPPING_REQUIREMENT_KEYS}
        supplied = _QUESTION_REQUIREMENTS.get(question_id)
        if supplied is None:
            supplied = {
                "optional_note": {"answer_ids": ["optional_note"]},
                "region": {"answer_ids": ["state"]},
            }.get(question_id, {})
        for key, values in supplied.items():
            if key in expected:
                expected[key] = list(values)
        expected_requirements[question_id] = expected
    return (
        question_ids,
        frozenset(_MOCK_STAGE_IDENTITIES),
        expected_requirements,
    )


def _preflight_mappings_valid(mappings: object) -> bool:
    """Accept only bounded, identifiable, unique mapping rows."""
    if not isinstance(mappings, list) or len(mappings) > _MAX_PREFLIGHT_ROWS:
        return False
    seen = set()
    for row in mappings:
        if not isinstance(row, Mapping):
            return False
        identifier = row.get("question_id")
        if identifier is None:
            identifier = row.get("field_id")
        if (not isinstance(identifier, str)
                or not _REVIEW_IDENTIFIER.fullmatch(identifier)
                or identifier in seen):
            return False
        labels = [row[key] for key in ("question", "label") if key in row]
        if not labels or any(
            not isinstance(label, str) or not label.strip()
            or len(label) > _MAX_QUESTION_LABEL
            for label in labels
        ):
            return False
        seen.add(identifier)
    return True


def preflight_questions_resolved(preflight: object) -> bool:
    """Return True only for a complete PASS preflight with no unresolved gate.

    A PASS record must have no failure reason, an empty missing list, and only
    exact, current-shaped review gates that neither require review nor carry a
    review reason. Malformed or contradictory evidence is refused.
    """
    if not isinstance(preflight, Mapping):
        return False
    if preflight.get("result") != PASS or preflight.get("reason") is not None:
        return False
    missing = preflight.get("missing")
    if not isinstance(missing, list) or missing:
        return False
    if not field_classification_confidence_acceptable(preflight):
        return False
    if "mappings" in preflight and not _preflight_mappings_valid(preflight["mappings"]):
        return False
    if ("mappings" in preflight
            and isinstance(preflight["mappings"], list)
            and ("min_field_classification_confidence" in preflight
                 or "field_confidences" in preflight)):
        (
            expected_questions,
            expected_identities,
            expected_requirements,
        ) = _ordinary_mock_confidence_contract()
        mapping_identities = set()
        mapping_order = []
        for row in preflight["mappings"]:
            if not isinstance(row, Mapping):
                return False
            identifier = (
                row.get("question_id")
                if row.get("question_id") is not None
                else row.get("field_id")
            )
            if not isinstance(identifier, str) or not set(row) <= _CONFIDENCE_MAPPING_KEYS:
                return False
            if ("field_id" in row
                    and row.get("field_id") != row.get("question_id")):
                return False
            label = row.get("question") if "question" in row else row.get("label")
            if (not isinstance(label, str)
                    or label not in _ORDINARY_MOCK_QUESTION_LABELS.get(identifier, ())):
                return False
            metadata_keys = set(row) & _CONFIDENCE_MAPPING_REVISION_KEYS
            if metadata_keys and metadata_keys != _CONFIDENCE_MAPPING_REVISION_KEYS:
                return False
            if metadata_keys:
                if (row.get("metadata_provider") != preflight.get("provider")
                        or row.get("metadata_tenant") != preflight.get("tenant")
                        or row.get("metadata_requisition") != preflight.get("requisition")
                        or type(row.get("metadata_revision")) is not int
                        or row.get("metadata_revision") != 1):
                    return False
            if {key: row.get(key, []) for key in _MAPPING_REQUIREMENT_KEYS} != expected_requirements.get(identifier):
                return False
            mapping_identities.add(identifier)
            mapping_order.append(identifier)
        if (mapping_identities != expected_questions
                or tuple(mapping_order) != _ORDINARY_MOCK_QUESTION_ORDER):
            return False
        if "field_confidences" in preflight and not (
            field_classification_confidence_acceptable(
                preflight, expected_identities=expected_identities,
            )
        ):
            return False
    if "answer_review" not in preflight:
        return True
    review = preflight["answer_review"]
    if not isinstance(review, list):
        return False
    seen = set()
    for row in review:
        if not isinstance(row, Mapping) or set(row) != _ANSWER_REVIEW_KEYS:
            return False
        question_id = row.get("question_id")
        fingerprint = row.get("fingerprint")
        if (not isinstance(question_id, str)
                or not _REVIEW_IDENTIFIER.fullmatch(question_id)
                or question_id in seen):
            return False
        if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
            return False
        if row.get("reason") is not None or row.get("review_required") is not False:
            return False
        seen.add(question_id)
    return True


def preflight_sensitive_review_required(preflight: object) -> bool | None:
    """Project the sensitive-review fact conservatively from preflight.

    True means review is required (including contradictory sensitive evidence);
    False only when strict question resolution proves no review is pending;
    None means the evidence cannot decide.
    """
    if not isinstance(preflight, Mapping):
        return None
    if preflight.get("reason") == _SENSITIVE_QUESTION_REASON:
        return True
    reviews = preflight.get("answer_review", [])
    if not isinstance(reviews, list):
        return None
    if any(
        not isinstance(row, Mapping)
        or type(row.get("review_required")) is not bool
        for row in reviews
    ):
        return None
    if any(row["review_required"] for row in reviews):
        return True
    if any(row.get("reason") == _ANSWER_REVIEW_SENSITIVE_REASON for row in reviews):
        return True
    return False if preflight_questions_resolved(preflight) else None


def document_validation_acceptable(
        payload: object,
        *,
        profile_version: object,
        documents: object) -> bool:
    """Return True only for exact current DOCUMENTS_VALIDATED evidence.

    The payload must use the recognized document validator, contain only the
    persisted contract keys, and bind every current document revision by id,
    fact ids, content hashes and claim-validation evidence.
    """
    if (not isinstance(payload, Mapping)
            or set(payload) != _DOCUMENT_VALIDATION_KEYS):
        return False
    from services.documents.validation import VALIDATOR

    if payload.get("validator") != VALIDATOR:
        return False
    if (not isinstance(profile_version, str) or not profile_version
            or payload.get("profile_version") != profile_version
            or not isinstance(documents, list) or not documents):
        return False
    evidence = payload.get("documents")
    if not isinstance(evidence, list) or len(evidence) != len(documents):
        return False
    by_id = {}
    for row in evidence:
        if (not isinstance(row, Mapping)
                or not _DOCUMENT_EVIDENCE_REQUIRED_KEYS <= set(row) <= _DOCUMENT_EVIDENCE_ALLOWED_KEYS):
            return False
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id or row_id in by_id:
            return False
        by_id[row_id] = row
    for document in documents:
        if not isinstance(document, Mapping):
            return False
        context = document.get("generation_context")
        if context is None:
            context = {}
        elif not isinstance(context, Mapping):
            return False
        document_id = document.get("id")
        if not isinstance(document_id, str) or document_id not in by_id:
            return False
        row = by_id[document_id]
        if (row.get("fact_ids") != document.get("fact_ids")
                or row.get("sha256") != document.get("sha256")
                or row.get("claim_validation")
                != context.get("claim_validation")
                or ("jd_quality_audit" in row)
                != ("jd_quality_audit" in context)
                or row.get("jd_quality_audit")
                != context.get("jd_quality_audit")):
            return False
    return True
