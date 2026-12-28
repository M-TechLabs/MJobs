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

import hashlib
import json
import math
import re
from collections.abc import Mapping

PASS = "PASS"
DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE = 80.0
_REVIEW_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_PROFILE_PATH = re.compile(
    r"^[A-Za-z0-9_-]{1,80}(?:\.[A-Za-z0-9_-]{1,80})?$",
)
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
_DOCUMENT_KINDS = frozenset({"resume", "cover-letter"})
_DOCUMENT_FILE_FORMATS = frozenset({"docx", "pdf", "txt"})
_FIXTURE_DOCUMENT_TEMPLATE = "fixture"
_APPLICATION_CONTEXT_VALUES = frozenset({"application_id"})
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
_SLOT_BOUND_ANSWER_QUESTIONS = frozenset({
    "country", "remote", "fixture_question",
})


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


def _preflight_document_selection_valid(preflight: Mapping) -> bool:
    """Bind present mapping rows to the ordinary-mock required-document contract.

    Missing or empty mapping lists remain the minimal legacy allowlist. Once
    mapping rows are present, the resume and cover-letter question rows must
    carry their exact required document kinds and no other row may introduce a
    different document requirement.
    """
    mappings = preflight.get("mappings")
    if not isinstance(mappings, list) or not mappings:
        return True
    expected_questions, _, expected_requirements = (
        _ordinary_mock_confidence_contract()
    )
    document_questions = {"resume", "cover-letter"}
    seen_document_questions = set()
    present_canonical = set()
    for row in mappings:
        if not isinstance(row, Mapping):
            return False
        identifier = (
            row.get("question_id")
            if row.get("question_id") is not None
            else row.get("field_id")
        )
        if not isinstance(identifier, str) or not identifier:
            return False
        raw_kinds = row.get("document_kinds", [])
        if (not isinstance(raw_kinds, list)
                or len(raw_kinds) > 50
                or any(
                    not isinstance(value, str)
                    or value not in _DOCUMENT_KINDS
                    for value in raw_kinds
                )
                or len(set(raw_kinds)) != len(raw_kinds)):
            return False
        expected_kinds = expected_requirements.get(
            identifier, {},
        ).get("document_kinds", [])
        if identifier in expected_questions:
            present_canonical.add(identifier)
        if identifier in document_questions:
            if raw_kinds != expected_kinds:
                return False
            seen_document_questions.add(identifier)
        elif raw_kinds:
            return False
    if not present_canonical:
        # Custom questionnaire contracts (for example a single legal-profile
        # question) carry no ordinary-mock canonical rows and remain valid;
        # their own mapping requirements are still bounded and fail closed.
        return True
    return seen_document_questions == document_questions


def _preflight_requirement_values_valid(key: str, values: object) -> bool:
    if (not isinstance(values, list)
            or len(values) > 50
            or any(not isinstance(value, str) for value in values)
            or len(set(values)) != len(values)):
        return False
    if key in {"fact_ids", "answer_ids"}:
        return all(_REVIEW_IDENTIFIER.fullmatch(value) for value in values)
    if key == "profile_paths":
        return all(_PROFILE_PATH.fullmatch(value) for value in values)
    if key == "document_kinds":
        return all(value in _DOCUMENT_KINDS for value in values)
    if key == "application_context":
        return all(value in _APPLICATION_CONTEXT_VALUES for value in values)
    return False


def _canonical_answer_targets(expected_requirements: Mapping) -> frozenset[str]:
    return frozenset(
        value
        for requirements in expected_requirements.values()
        if isinstance(requirements, Mapping)
        for value in requirements.get("answer_ids", [])
        if isinstance(value, str)
    )


def _preflight_requirements_match(
        identifier: str, requirements: Mapping, expected: Mapping,
        canonical_answer_targets: frozenset[str],
) -> bool:
    if requirements == expected:
        return True
    if identifier not in _SLOT_BOUND_ANSWER_QUESTIONS:
        return False
    if any(
        requirements.get(key, []) != expected.get(key, [])
        for key in _MAPPING_REQUIREMENT_KEYS if key != "answer_ids"
    ):
        return False
    expected_ids = expected.get("answer_ids", [])
    supplied_ids = requirements.get("answer_ids", [])
    if len(expected_ids) != 1 or len(supplied_ids) != 1:
        return False
    value = supplied_ids[0]
    return (
        isinstance(value, str)
        and _REVIEW_IDENTIFIER.fullmatch(value) is not None
        and (value == expected_ids[0]
             or value not in canonical_answer_targets)
    )


def _preflight_mapping_rows_valid(preflight: Mapping) -> bool:
    """Validate present mapping rows without rejecting eligible extras.

    Missing or empty mappings and a minimal document-only mapping list keep
    legacy compatibility. Otherwise every row must use the bounded mapping
    shape, canonical rows must match the ordinary-mock contract, complete
    metadata must agree with the preflight scope, and reviewed dynamic or
    attachment extras may add only valid non-contradictory requirement data.
    """
    mappings = preflight.get("mappings")
    if not isinstance(mappings, list) or not mappings:
        return True
    expected_questions, _, expected_requirements = (
        _ordinary_mock_confidence_contract()
    )
    canonical_answer_targets = _canonical_answer_targets(expected_requirements)
    expected_revision = 1
    dynamic_metadata = preflight.get("dynamic_form_metadata")
    if isinstance(dynamic_metadata, Mapping):
        scope = dynamic_metadata.get("scope")
        if isinstance(scope, Mapping):
            revision = scope.get("revision")
            if type(revision) is int and revision >= 1:
                expected_revision = revision
    identifiers = []
    present_canonical = []
    canonical_labels = {}
    for question_id in expected_questions:
        for label in _ORDINARY_MOCK_QUESTION_LABELS.get(question_id, ()):
            canonical_labels.setdefault(label, set()).add(question_id)
    for row in mappings:
        if not isinstance(row, Mapping):
            return False
        if not set(row) <= _CONFIDENCE_MAPPING_KEYS:
            return False
        identifier = (
            row.get("question_id")
            if row.get("question_id") is not None
            else row.get("field_id")
        )
        if (not isinstance(identifier, str)
                or not _REVIEW_IDENTIFIER.fullmatch(identifier)
                or identifier in identifiers):
            return False
        if ("field_id" in row and "question_id" in row
                and row.get("field_id") != row.get("question_id")):
            return False
        label = row.get("question") if "question" in row else row.get("label")
        if (not isinstance(label, str) or not label.strip()
                or len(label) > _MAX_QUESTION_LABEL):
            return False
        if (identifier in expected_questions
                and label not in _ORDINARY_MOCK_QUESTION_LABELS.get(identifier, ())):
            return False
        requirements = {}
        for key in _MAPPING_REQUIREMENT_KEYS:
            values = row.get(key, [])
            if not _preflight_requirement_values_valid(key, values):
                return False
            requirements[key] = values
        metadata_keys = set(row) & _CONFIDENCE_MAPPING_REVISION_KEYS
        if metadata_keys:
            if metadata_keys != _CONFIDENCE_MAPPING_REVISION_KEYS:
                return False
            if (row.get("metadata_provider") != preflight.get("provider")
                    or row.get("metadata_tenant") != preflight.get("tenant")
                    or row.get("metadata_requisition") != preflight.get("requisition")
                    or type(row.get("metadata_revision")) is not int
                    or row.get("metadata_revision") != expected_revision):
                return False
        if identifier in expected_questions:
            if not _preflight_requirements_match(
                    identifier, requirements,
                    expected_requirements.get(identifier, {}),
                    canonical_answer_targets):
                return False
            present_canonical.append(identifier)
        elif any(requirements.values()):
            matching_canonical = canonical_labels.get(label, set())
            if len(matching_canonical) == 1:
                canonical_id = next(iter(matching_canonical))
                if requirements != expected_requirements.get(canonical_id):
                    return False
        elif label in canonical_labels and "dynamic_form_metadata" not in preflight:
            return False
        identifiers.append(identifier)
    non_document_canonical = [
        identifier for identifier in present_canonical
        if identifier not in {"resume", "cover-letter"}
    ]
    if non_document_canonical:
        extras = [
            identifier for identifier in identifiers
            if identifier not in expected_questions
        ]
        missing = set(expected_questions) - set(present_canonical)
        if missing == {"region"} and extras:
            expected_order = tuple(
                identifier for identifier in _ORDINARY_MOCK_QUESTION_ORDER
                if identifier != "region"
            )
            if tuple(present_canonical) != expected_order:
                return False
        elif (set(present_canonical) != expected_questions
              or tuple(present_canonical) != _ORDINARY_MOCK_QUESTION_ORDER):
            return False
    if not _preflight_dynamic_row_binding_valid(preflight, set(identifiers)):
        return False
    return True


def _dynamic_snapshot_integrity_valid(
        preflight: Mapping, metadata: Mapping) -> bool:
    """Bind the reviewed dynamic snapshot to the exact preflight approval."""
    if (type(metadata.get("schema_version")) is not int
            or metadata.get("schema_version") != 1):
        return False
    metadata_fingerprint = preflight.get("metadata_fingerprint")
    if (not isinstance(metadata_fingerprint, str)
            or not _FINGERPRINT.fullmatch(metadata_fingerprint)
            or metadata.get("fingerprint") != metadata_fingerprint):
        return False
    snapshot_digest = metadata.get("snapshot_fingerprint")
    if (not isinstance(snapshot_digest, str)
            or not _FINGERPRINT.fullmatch(snapshot_digest)):
        return False
    canonical = {
        key: value for key, value in metadata.items()
        if key != "snapshot_fingerprint"
    }
    try:
        encoded = json.dumps(
            canonical, sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return False
    return hashlib.sha256(encoded).hexdigest() == snapshot_digest


def _preflight_dynamic_row_binding_valid(
        preflight: Mapping, mapping_ids: set[str]) -> bool:
    """Keep reviewed dynamic rows and their stored metadata non-contradictory."""
    dynamic_keys = {
        "dynamic_fields", "dynamic_fields_fingerprint", "dynamic_form_metadata",
    }
    if not dynamic_keys & set(preflight):
        return True
    if not dynamic_keys <= set(preflight):
        return False
    metadata = preflight.get("dynamic_form_metadata")
    dynamic_fields = preflight.get("dynamic_fields")
    if (not isinstance(metadata, Mapping)
            or not isinstance(dynamic_fields, list) or not dynamic_fields):
        return False
    if not _dynamic_snapshot_integrity_valid(preflight, metadata):
        return False
    if preflight.get("dynamic_fields_fingerprint") != metadata.get("fingerprint"):
        return False
    scope = metadata.get("scope")
    if (not isinstance(scope, Mapping)
            or scope.get("provider") != preflight.get("provider")
            or scope.get("tenant") != preflight.get("tenant")
            or scope.get("requisition") != preflight.get("requisition")
            or type(scope.get("revision")) is not int
            or scope.get("revision") < 1):
        return False
    field_rows = metadata.get("fields")
    if not isinstance(field_rows, list) or not field_rows:
        return False
    if field_rows != dynamic_fields:
        return False
    field_labels = {}
    mapping_by_id = {}
    for row in preflight.get("mappings", []):
        identifier = (
            row.get("question_id")
            if row.get("question_id") is not None
            else row.get("field_id")
        )
        mapping_by_id[identifier] = row
    expected_questions, _, _ = _ordinary_mock_confidence_contract()
    field_sections = {}
    redacted_label = "Sensitive or ambiguous question requires manual review"
    for field in field_rows:
        if not isinstance(field, Mapping):
            return False
        field_id = field.get("field_id")
        if (not isinstance(field_id, str)
                or not _REVIEW_IDENTIFIER.fullmatch(field_id)
                or field_id in field_labels):
            return False
        if ("question_id" in field and field.get("question_id") != field_id):
            return False
        label = field.get("label")
        if not isinstance(label, str) or not label.strip():
            return False
        required = field.get("required")
        optional = field.get("optional")
        if (("required" in field) != ("optional" in field)):
            return False
        if "required" in field and type(required) is not bool:
            return False
        if "optional" in field and type(optional) is not bool:
            return False
        for boolean_key in (
            "visible", "conditional", "repeatable", "supported",
            "ambiguous", "manual_review_required", "type_explicit",
        ):
            if boolean_key in field and type(field.get(boolean_key)) is not bool:
                return False
        if (type(required) is bool and type(optional) is bool
                and optional != (not required)):
            return False
        if (field_id in expected_questions and type(required) is bool
                and required != (field_id not in {"optional_note", "region"})):
            return False
        section_ids = field.get("optional_sections", [])
        if (not isinstance(section_ids, list)
                or any(not isinstance(section_id, str)
                       or not _REVIEW_IDENTIFIER.fullmatch(section_id)
                       for section_id in section_ids)
                or len(set(section_ids)) != len(section_ids)):
            return False
        for section_id in section_ids:
            field_sections.setdefault(section_id, []).append(field_id)
        sensitivity = field.get("sensitivity", "UNKNOWN")
        ambiguous = field.get("ambiguous") is True
        if (sensitivity not in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}
                and "sensitivity" in field):
            return False
        if (sensitivity != "STANDARD" or ambiguous):
            if (field.get("supported") is not False
                    or field.get("manual_review_required") is not True):
                return False
        if "label" in field:
            if field.get("label") == redacted_label:
                if (sensitivity == "STANDARD"
                        and field.get("ambiguous") is not True):
                    return False
                if field.get("options", []) != []:
                    return False
            elif (sensitivity != "STANDARD" or ambiguous):
                return False
        row = mapping_by_id.get(field_id)
        if row is None:
            return False
        mapping_label = row.get("question") if "question" in row else row.get("label")
        field_label = field.get("label")
        if field_label != mapping_label and field_label != redacted_label:
            return False
        if required is True:
            if not any(
                row.get(key, []) for key in _MAPPING_REQUIREMENT_KEYS
            ):
                return False
        field_labels[field_id] = field_label
    expected_sections = [
        {"section_id": section_id, "field_ids": sorted(field_ids)}
        for section_id, field_ids in sorted(field_sections.items())
    ]
    metadata_sections = metadata.get("optional_sections", [])
    if not isinstance(metadata_sections, list):
        return False
    if metadata_sections != expected_sections:
        return False
    if "optional_sections" in preflight:
        derived_sections = [{
            "id": section["section_id"],
            "field_ids": section["field_ids"],
        } for section in metadata_sections]
        if preflight.get("optional_sections") != derived_sections:
            return False
    elif metadata_sections:
        return False
    if set(field_labels) != mapping_ids:
        return False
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
    if not _preflight_document_selection_valid(preflight):
        return False
    if not _preflight_mapping_rows_valid(preflight):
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
        canonical_answer_targets = _canonical_answer_targets(
            expected_requirements)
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
            row_requirements = {
                key: row.get(key, []) for key in _MAPPING_REQUIREMENT_KEYS
            }
            if not _preflight_requirements_match(
                    identifier, row_requirements,
                    expected_requirements.get(identifier, {}),
                    canonical_answer_targets):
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
    mapping_ids = set()
    if isinstance(preflight.get("mappings"), list) and preflight["mappings"]:
        for row in preflight["mappings"]:
            if not isinstance(row, Mapping):
                return False
            identifier = (
                row.get("question_id")
                if row.get("question_id") is not None
                else row.get("field_id")
            )
            if not isinstance(identifier, str) or not identifier:
                return False
            mapping_ids.add(identifier)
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
        if mapping_ids and question_id not in mapping_ids:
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
    fact ids, content hashes and claim-validation evidence. When the current
    document rows expose their persisted metadata, the template/model/files
    contract, profile version, context consistency and any quality-audit
    identity must also match the current revision.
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
    matched_ids = set()
    seen_kinds = set()
    for document in documents:
        if not isinstance(document, Mapping):
            return False
        context = document.get("generation_context")
        if context is None:
            context = {}
        elif not isinstance(context, Mapping):
            return False
        document_id = document.get("id")
        if (not isinstance(document_id, str) or document_id not in by_id
                or document_id in matched_ids):
            return False
        if ("profile_version" in document
                and document.get("profile_version") != profile_version):
            return False
        kind = document.get("kind")
        if "kind" in document:
            if not isinstance(kind, str) or kind not in _DOCUMENT_KINDS:
                return False
            if kind in seen_kinds:
                return False
            seen_kinds.add(kind)
        fact_ids = document.get("fact_ids")
        if (not isinstance(fact_ids, list)
                or any(not isinstance(item, str) or not item for item in fact_ids)
                or len(set(fact_ids)) != len(fact_ids)):
            return False
        sha256 = document.get("sha256")
        if not _document_sha256_valid(sha256):
            return False
        if not _document_metadata_acceptable(
            document, context=context, kind=kind, profile_version=profile_version,
        ):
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
        matched_ids.add(document_id)
    return matched_ids == set(by_id)


def _document_sha256_valid(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    for format_name, digest in value.items():
        if (format_name not in _DOCUMENT_FILE_FORMATS
                or not isinstance(digest, str) or not digest
                or not _FINGERPRINT.fullmatch(digest)):
            return False
    return True


def _document_string_list(value: object, *, allow_empty: bool = True) -> bool:
    return (
        isinstance(value, list)
        and (allow_empty or bool(value))
        and all(isinstance(item, str) and item for item in value)
        and len(set(value)) == len(value)
    )


def _document_files_valid(files: object, kind: object) -> bool:
    if not isinstance(files, Mapping):
        return False
    for format_name, relative_path in files.items():
        if (format_name not in _DOCUMENT_FILE_FORMATS
                or not isinstance(relative_path, str)
                or not relative_path or len(relative_path) > 500
                or relative_path.startswith(("/", "\\"))
                or "\\" in relative_path
                or ".." in relative_path.split("/")):
            return False
        if kind in _DOCUMENT_KINDS:
            basename = relative_path.rsplit("/", 1)[-1]
            if basename != f"{kind}.{format_name}":
                return False
    return True


def _document_quality_audit_valid(
        audit: object,
        document: Mapping,
        context: Mapping,
        *,
        profile_version: object) -> bool:
    if not isinstance(audit, Mapping):
        return False
    if audit.get("document_id") != document.get("id"):
        return False
    if audit.get("profile_version") != profile_version:
        return False
    if "application_id" in document and audit.get("application_id") != document.get("application_id"):
        return False
    if "version" in document and audit.get("document_version") != document.get("version"):
        return False
    job_id = audit.get("job_id")
    job_fingerprint = audit.get("job_fingerprint")
    if (not isinstance(job_id, str) or not job_id
            or not isinstance(job_fingerprint, str)
            or not _FINGERPRINT.fullmatch(job_fingerprint)):
        return False
    for context_key in ("job_id", "story_job_id"):
        if context_key in context and context.get(context_key) != job_id:
            return False
    for context_key in ("target_fingerprint", "story_job_fingerprint"):
        if context_key in context and context.get(context_key) != job_fingerprint:
            return False
    return True


def _document_prompt_provenance_valid(
        context: Mapping,
        *,
        kind: str,
        template: str,
        model: object) -> bool:
    if "prompt_provenance" not in context:
        return True
    snapshot = context.get("prompt_provenance")
    if not isinstance(snapshot, Mapping):
        return False
    try:
        from services.ai.prompt_provenance import resolve_provenance

        manifest = resolve_provenance(snapshot)
    except (TypeError, ValueError):
        return False
    target = "resume" if kind == "resume" else "cover_letter"
    return (
        manifest.get("target") == target
        and manifest.get("template_id") == template
        and manifest.get("model_id") == model
    )


def _document_resume_context_valid(
        document: Mapping, context: Mapping, *, profile_version: object) -> bool:
    if not isinstance(context.get("claim_validation"), Mapping):
        return False
    if not _document_prompt_provenance_valid(
        context, kind="resume", template=document.get("template"),
        model=document.get("generation_model"),
    ):
        return False
    fact_ids = document.get("fact_ids")
    if "ordered_fact_ids" in context and context.get("ordered_fact_ids") != fact_ids:
        return False
    if "emphasized_fact_ids" in context:
        emphasized = context.get("emphasized_fact_ids")
        if (not _document_string_list(emphasized)
                or not set(emphasized) <= set(fact_ids)):
            return False
    if "selected_fact_ids" in context:
        selected = context.get("selected_fact_ids")
        if (not _document_string_list(selected)
                or not set(fact_ids) <= set(selected)):
            return False
    if "jd_quality_audit" in context and not _document_quality_audit_valid(
        context.get("jd_quality_audit"), document, context,
        profile_version=profile_version,
    ):
        return False
    for key in ("source_language", "document_language"):
        if key in context and (
            not isinstance(context.get(key), str) or not context.get(key)
        ):
            return False
    return True


def _document_cover_letter_context_valid(
        document: Mapping, context: Mapping, *, template: str) -> bool:
    from services.documents.cover_letter import (
        COVER_LETTER_TEMPLATE, LENGTHS, STYLES,
    )

    if not isinstance(context.get("claim_validation"), Mapping):
        return False
    if "jd_quality_audit" in context:
        return False
    if not _document_prompt_provenance_valid(
        context, kind="cover-letter", template=template,
        model=document.get("generation_model"),
    ):
        return False
    if document.get("generation_model") == "deterministic-reviewed-preview-v1":
        if template != COVER_LETTER_TEMPLATE:
            return False
        if context.get("review_status") != "APPROVED":
            return False
        if (not isinstance(context.get("approval_request_id"), str)
                or not context.get("approval_request_id")
                or not isinstance(context.get("reviewed_preview_sha256"), str)
                or not _FINGERPRINT.fullmatch(context.get("reviewed_preview_sha256"))
                or not isinstance(context.get("profile_id"), str)
                or not context.get("profile_id")
                or not isinstance(context.get("job_fingerprint"), str)
                or not _FINGERPRINT.fullmatch(context.get("job_fingerprint"))):
            return False
        if ("profile_version" in document
                and context.get("profile_version") != document.get("profile_version")):
            return False
    elif context.get("review_status") is not None:
        return False
    if template != COVER_LETTER_TEMPLATE:
        return True
    if context.get("mode") != "JOB_SPECIFIC_APPROVED_FACTS":
        return False
    if context.get("style") not in STYLES or context.get("length") not in LENGTHS:
        return False
    snapshot = context.get("job_snapshot")
    if not isinstance(snapshot, Mapping):
        return False
    if (not isinstance(snapshot.get("title"), str) or not snapshot.get("title", "").strip()
            or not isinstance(snapshot.get("company"), str)
            or not snapshot.get("company", "").strip()):
        return False
    if context.get("fact_ids") != document.get("fact_ids"):
        return False
    job_id = context.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return False
    if "responsibilities" in context and not isinstance(context.get("responsibilities"), list):
        return False
    if "skills" in context and not isinstance(context.get("skills"), list):
        return False
    if "matched_terms" in context and not isinstance(context.get("matched_terms"), Mapping):
        return False
    return True


def _document_metadata_acceptable(
        document: Mapping,
        *,
        context: Mapping,
        kind: object,
        profile_version: object) -> bool:
    files = document.get("files")
    if "files" in document and not _document_files_valid(
        files, kind,
    ):
        return False
    if "template" not in document:
        return True
    template = document.get("template")
    if not isinstance(template, str) or not template or len(template) > 128:
        return False
    model = document.get("generation_model")
    if "generation_model" in document and (
        model is not None and (not isinstance(model, str) or not model or len(model) > 128)
    ):
        return False
    if template == _FIXTURE_DOCUMENT_TEMPLATE:
        if model is not None:
            return False
        if context:
            return False
        if files not in (None, {}) and "files" in document:
            return False
        return kind in (None, *_DOCUMENT_KINDS)
    from services.documents.cover_letter import (
        COVER_LETTER_TEMPLATE,
    )
    from services.documents.templates import CONTRACTS, contract_role

    if kind not in _DOCUMENT_KINDS:
        return False
    if template == COVER_LETTER_TEMPLATE:
        if kind != "cover-letter":
            return False
        if model not in {
            "deterministic-job-evidence-v1", "deterministic-reviewed-preview-v1",
        }:
            return False
        return _document_cover_letter_context_valid(
            document, context, template=template,
        )
    if kind == "cover-letter" and template == "verified-facts-v1":
        if model != "deterministic-fact-copy-v1":
            return False
        return _document_cover_letter_context_valid(
            document, context, template=template,
        )
    if kind != "resume" or template not in CONTRACTS:
        return False
    if contract_role(template, model, allow_legacy_unrecorded=True) is None:
        return False
    if (files is not None and not files and "files" in document):
        return False
    return _document_resume_context_valid(
        document, context, profile_version=profile_version,
    )
