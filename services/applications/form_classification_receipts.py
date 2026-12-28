"""Immutable, value-free receipts for current mock form validation."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.attempt_history import STARTED, _event_id, input_fingerprint


ACTION = "APPLICATION_FORM_CLASSIFICATION_RECEIPT"
_RESULT = "PASS"
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE = 80.0


def _valid_confidence_score(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(numeric) and 0.0 <= numeric <= 100.0


def has_acceptable_field_classification_confidence(
    field_confidences: object,
    *,
    expected_identities: set[str] | frozenset[str] | None = None,
    minimum_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
) -> bool:
    """Return True iff every expected field identity has an acceptable score."""
    if not _valid_confidence_score(minimum_confidence):
        return False
    threshold = float(minimum_confidence)
    if not isinstance(field_confidences, Mapping) or not field_confidences:
        return False
    if (expected_identities is None
            or isinstance(expected_identities, (str, bytes))
            or not expected_identities):
        return False
    try:
        expected = set(expected_identities)
    except TypeError:
        return False
    if (not expected
            or not all(isinstance(item, str) and bool(item) for item in expected)
            or set(field_confidences) != expected):
        return False
    return all(
        isinstance(key, str) and bool(key)
        and _valid_confidence_score(score)
        and float(score) >= threshold
        for key, score in field_confidences.items()
    )


def _preflight_field_confidence_acceptable(
    preflight: object,
    *,
    expected_identities: set[str] | frozenset[str] | None = None,
    minimum_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
) -> bool:
    """Validate optional numeric field-confidence evidence carried by preflight."""
    if not isinstance(preflight, dict):
        return False
    if not _valid_confidence_score(minimum_confidence):
        return False
    threshold = float(minimum_confidence)
    if "field_confidences" in preflight:
        if not has_acceptable_field_classification_confidence(
            preflight["field_confidences"],
            expected_identities=expected_identities,
            minimum_confidence=threshold,
        ):
            return False
    if "min_field_classification_confidence" in preflight:
        raw_min = preflight["min_field_classification_confidence"]
        if not _valid_confidence_score(raw_min) or float(raw_min) < threshold:
            return False
    return True

# This is the mock adapter's explicit two-page contract.  The questionnaire
# fingerprint still covers all ten questions; these entries only describe
# where the corresponding controls are rendered by the current fixture.
_QUESTION_CONTROLS = {
    "name": ("pre_review", "name", "input", "text", True, "applicant_name"),
    "email": ("pre_review", "email", "input", "email", True, "email_address"),
    "resume": ("pre_review", "resume", "input", "file", True, "resume_upload"),
    "cover-letter": ("pre_review", "cover", "input", "file", True, "cover_letter_upload"),
    "country": ("pre_review", "country", "select", "select-one", True, "country"),
    "remote": ("pre_review", "remote", "input", "radio", True, "remote"),
    "application-id": ("confirmation", "application_id", "input", "text", True, "application_context"),
    "fixture_question": ("confirmation", "answer", "textarea", "textarea", True, "fixture_answer"),
}
_QUESTION_REQUIREMENTS = {
    "name": {"profile_paths": ["name"]},
    "email": {"profile_paths": ["email"]},
    "resume": {"document_kinds": ["resume"]},
    "cover-letter": {"document_kinds": ["cover-letter"]},
    "country": {"answer_ids": ["country"]},
    "remote": {"answer_ids": ["remote"]},
    "application-id": {"application_context": ["application_id"]},
    "fixture_question": {"answer_ids": ["fixture_question"]},
}
_WORKFLOW_CONTROLS = {
    "pre_review": {
        "supporting": ("input", "file", False, True, "supporting_documents"),
        "reviewed": ("input", "checkbox", True, False, "documents_reviewed"),
    },
    "confirmation": {
        "confirmed": ("input", "checkbox", True, False, "synthetic_consent"),
    },
}
_MOCK_STAGE_IDENTITIES: frozenset[str] = frozenset(
    {contract[1] for contract in _QUESTION_CONTROLS.values()}
    | {
        identity_value
        for controls in _WORKFLOW_CONTROLS.values()
        for identity_value in controls
    }
)
_OPTIONAL_QUESTION_ABSENCE = {"optional_note": "NOT_RENDERED_BY_MOCK_FIXTURE"}
_CONDITIONAL_QUESTION_ABSENCE = {
    "region": "RENDERED_ONLY_BY_EXPLICIT_DYNAMIC_FIXTURE_MODE",
}
_QUESTION_ALIASES = {
    "cover": "cover-letter",
    "application_id": "application-id",
    "answer": "fixture_question",
}


def _receipt_id(application_id: str, attempt_id: str) -> str:
    return identity("application-form-classification-receipt-v1", application_id, attempt_id)


def _preflight_has_resolved_required_questions(preflight: object) -> bool:
    """A PASS preflight must also prove no unresolved required question remains."""
    from services.applications.confidence_gate_policy import (
        preflight_questions_resolved,
    )

    return preflight_questions_resolved(preflight)


def has_current_mock_pass(connection, application: dict, route: dict,
                          attempt_id: object, *,
                          minimum_field_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
                          ) -> bool:
    """Validate the exact current ordinary-mock classification before admission.

    This intentionally does not interpret native ATS review receipts. Those
    use a separate adapter contract and are checked by their existing gate.
    """
    if (not isinstance(application, Mapping) or not isinstance(route, Mapping)
            or application.get("target") != "MOCK"
            or route.get("provider") != "mock-ats"
            or not isinstance(attempt_id, str) or not attempt_id
            or application.get("route_id") != route.get("id")
            or application.get("job_id") != route.get("job_id")):
        return False

    # The caller has just validated the exact active attempt and immutable
    # STARTED snapshot through _route_limit_history in this same transaction.
    from services.applications.attempt_history import STARTED, _event_id, input_fingerprint
    started = connection.execute(select(
        m.audit.c.payload,
    ).where(
        m.audit.c.id == _event_id(STARTED, attempt_id),
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == STARTED,
    )).mappings().one_or_none()
    start_payload = started.get("payload") if started else None
    snapshot = start_payload.get("snapshot") if isinstance(start_payload, dict) else None
    try:
        fingerprint_matches = (
            isinstance(snapshot, dict)
            and input_fingerprint(snapshot) == start_payload.get("input_fingerprint")
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        fingerprint_matches = False
    if (not isinstance(start_payload, dict)
            or set(start_payload) != {
                "schema_version", "attempt_id", "adapter", "input_fingerprint",
                "browser_session", "snapshot",
            }
            or start_payload.get("schema_version") != 1
            or start_payload.get("attempt_id") != attempt_id
            or start_payload.get("adapter") != "mock-ats"
            or not isinstance(start_payload.get("input_fingerprint"), str)
            or not _FINGERPRINT.fullmatch(start_payload["input_fingerprint"])
            or not isinstance(snapshot, dict)
            or not fingerprint_matches
            or snapshot.get("mode") != "MOCK_SUBMISSION"
            or snapshot.get("route_id") != route.get("id")
            or snapshot.get("profile_id") != application.get("profile_id")
            or snapshot.get("profile_version") != application.get("profile_version")
            or snapshot.get("document_version") != application.get("document_version")
            or snapshot.get("provider") != route.get("provider")
            or snapshot.get("tenant") != route.get("tenant")
            or snapshot.get("requisition") != route.get("requisition")
            or not isinstance(route.get("url"), str)):
        return False
    try:
        route_url_sha256 = hashlib.sha256(route["url"].encode("utf-8")).hexdigest()
    except UnicodeError:
        return False
    if snapshot.get("route_url_sha256") != route_url_sha256:
        return False

    receipt_rows = list(connection.execute(select(
        m.audit.c.id, m.audit.c.entity_id, m.audit.c.action, m.audit.c.payload,
    ).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == ACTION,
        m.audit.c.payload["attempt_id"].as_string() == attempt_id,
    ).limit(2)).mappings())
    if len(receipt_rows) != 1:
        return False
    row = receipt_rows[0]
    receipt = row.get("payload")
    expected_id = _receipt_id(application["id"], attempt_id)
    if (row.get("id") != expected_id
            or row.get("entity_id") != application["id"]
            or row.get("action") != ACTION
            or not isinstance(receipt, dict)
            or set(receipt) != {
                "schema_version", "application_id", "attempt_id", "route_id",
                "profile_version", "document_version", "input_sha256",
                "questionnaire_sha256", "result",
            }
            or type(receipt.get("schema_version")) is not int
            or receipt.get("schema_version") != 1
            or receipt.get("application_id") != application["id"]
            or receipt.get("attempt_id") != attempt_id
            or receipt.get("route_id") != route.get("id")
            or receipt.get("profile_version") != application.get("profile_version")
            or type(receipt.get("document_version")) is not int
            or receipt.get("document_version") != application.get("document_version")
            or receipt.get("input_sha256") != start_payload["input_fingerprint"]
            or not isinstance(receipt.get("questionnaire_sha256"), str)
            or not _FINGERPRINT.fullmatch(receipt["questionnaire_sha256"])
            or receipt.get("result") != _RESULT
            or application.get("state") != "READY_TO_SUBMIT"):
        return False

    profile_version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == application["profile_id"],
    )).scalar_one_or_none()
    if profile_version != application.get("profile_version"):
        return False
    preflight = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    return (isinstance(preflight, dict)
            and preflight.get("result") == _RESULT
            and _preflight_has_resolved_required_questions(preflight)
            and _preflight_field_confidence_acceptable(
                preflight,
                expected_identities=_MOCK_STAGE_IDENTITIES,
                minimum_confidence=minimum_field_confidence)
            and preflight.get("route_id") == route.get("id")
            and preflight.get("profile_version") == application.get("profile_version")
            and preflight.get("document_version") == application.get("document_version")
            and preflight.get("provider") == route.get("provider")
            and preflight.get("tenant") == route.get("tenant")
            and preflight.get("requisition") == route.get("requisition")
            and preflight.get("metadata_fingerprint") == receipt["questionnaire_sha256"])


def has_current_native_review(connection, application: Mapping, route: Mapping,
                              profile: Mapping, attempt_id: object,
                              native: Mapping, *,
                              minimum_field_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
                              ) -> bool:
    """Recognize the native adapter's separate, current reviewed action."""
    if (not isinstance(attempt_id, str) or not isinstance(native, Mapping)
            or route.get("provider") != "mock-ats"
            or application.get("target") != "MOCK"):
        return False
    from services.applications.owned_ats_execution import _hash, read_native_reviews

    review_rows = list(connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
        m.audit.c.payload["attempt_id"].as_string() == attempt_id,
    ).limit(2)).scalars())
    if len(review_rows) != 1 or not isinstance(review_rows[0], dict) \
            or review_rows[0].get("submit") is not True:
        return False
    review = read_native_reviews(connection, application["id"], [attempt_id]).get(attempt_id)
    if (not isinstance(review, dict)
            or review.get("provider") != native.get("provider")
            or review.get("job_id") != application.get("job_id")
            or review.get("route_sha256") != _hash(dict(route))
            or review.get("profile_sha256") != _hash(dict(profile))):
        return False
    preflight = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    return (isinstance(preflight, dict)
            and preflight.get("result") == _RESULT
            and _preflight_has_resolved_required_questions(preflight)
            and _preflight_field_confidence_acceptable(
                preflight, minimum_confidence=minimum_field_confidence)
            and preflight.get("route_id") == route.get("id")
            and preflight.get("profile_version") == application.get("profile_version")
            and preflight.get("document_version") == application.get("document_version")
            and preflight.get("provider") == route.get("provider")
            and preflight.get("tenant") == route.get("tenant")
            and preflight.get("requisition") == route.get("requisition")
            and preflight.get("metadata_fingerprint") == review.get("metadata_fingerprint"))


def _expected_questionnaire(questionnaire: object, fixture_mode: str | None):
    if (not isinstance(questionnaire, dict)
            or not isinstance(questionnaire.get("questions"), list)
            or fixture_mode not in {None, "known", "unknown"}):
        return None
    questions = questionnaire["questions"]
    by_id = {}
    for question in questions:
        if not isinstance(question, dict) or not isinstance(question.get("id"), str):
            return None
        question_id = question["id"]
        if question_id in by_id:
            return None
        by_id[question_id] = question

    expected_ids = set(_QUESTION_CONTROLS) | set(_OPTIONAL_QUESTION_ABSENCE) | set(_CONDITIONAL_QUESTION_ABSENCE)
    if set(by_id) != expected_ids:
        return None

    # The absence rules are tied to the actual current mock fixture contract,
    # not to a generic optional-question filter.
    optional = by_id["optional_note"]
    region = by_id["region"]
    if (optional.get("required") is not False
            or optional.get("requirements") != {"answer_ids": ["optional_note"]}
            or region.get("required") is not False
            or region.get("condition") != {"question_id": "country", "equals": "United States"}
            or region.get("requirements") != {"answer_ids": ["state"]}):
        return None
    if fixture_mode == "unknown":
        return None

    stages = {"pre_review": [], "confirmation": []}
    for question_id, contract in _QUESTION_CONTROLS.items():
        stage, identity_value, tag, input_type, required, category = contract
        question = by_id[question_id]
        if (question.get("required") is not required
                or question.get("requirements") != _QUESTION_REQUIREMENTS[question_id]):
            return None
        # The mock questionnaire may omit widget type, but any explicit type
        # must agree with the adapter's fixed structural contract.
        raw_tag = question.get("tag")
        raw_type = question.get("input_type", question.get("type"))
        if raw_tag is not None and raw_tag != tag:
            return None
        if raw_type is not None and raw_type != input_type:
            return None
        stages[stage].append({
            "question_id": question_id, "identity": identity_value,
            "tag": tag, "input_type": input_type,
            "required": required, "multiple": False, "category": category,
        })

    # The default mock route does not render the conditional region control.
    # An explicit known dynamic route is outside this two-page receipt shape;
    # it must be reviewed by the existing dynamic-form path instead.
    if fixture_mode == "known":
        return None
    for stage, controls in _WORKFLOW_CONTROLS.items():
        for identity_value, (tag, input_type, required, multiple, category) in controls.items():
            stages[stage].append({
                "question_id": None, "identity": identity_value,
                "tag": tag, "input_type": input_type,
                "required": required, "multiple": multiple, "category": category,
            })
    return {"status": "PASS", "stages": stages}


def analyze_visible_questionnaire(questionnaire: object, *, fixture_mode: str | None = None) -> dict:
    """Classify the fixed questionnaire identities at their actual mock stages."""
    expected = _expected_questionnaire(questionnaire, fixture_mode)
    return expected if expected is not None else {"status": "UNKNOWN", "stages": {}}


def ordinary_mock_field_confidences(
        questionnaire: object, analysis: object, *,
        fixture_mode: str | None = None,
) -> dict[str, float] | None:
    """Derive per-field confidence for the fixed two-stage ordinary mock flow.

    The ordinary mock contract explicitly classifies each questionnaire question
    into a rendered stage identity, and the fixed workflow controls have only
    their reviewed contract identity and structural input type. Each staged
    identity receives the deterministic metadata confidence for that
    classification evidence. Missing, ambiguous, malformed or non-canonical
    evidence returns None so no confidence record is produced.
    """
    from services.applications.form_analysis import (
        field_metadata_confidence,
        is_valid_confidence_score,
    )

    if (not isinstance(questionnaire, dict)
            or "owned_native" in questionnaire
            or "template_version" in questionnaire
            or "contract_sha256" in questionnaire):
        return None
    expected = analyze_visible_questionnaire(
        questionnaire, fixture_mode=fixture_mode,
    )
    if expected.get("status") != "PASS":
        return None
    if (not isinstance(questionnaire.get("questions"), list)
            or not isinstance(analysis, dict)
            or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list)):
        return None
    questions = questionnaire["questions"]
    fields = analysis["fields"]
    if (len(questions) != len(fields)
            or any(not isinstance(question, dict) for question in questions)
            or any(not isinstance(field, dict)
                   or field.get("ambiguous") is True for field in fields)):
        return None
    fields_by_question = {}
    for question, field in zip(questions, fields):
        question_id = question.get("id")
        if (not isinstance(question_id, str) or not question_id
                or question_id in fields_by_question):
            return None
        fields_by_question[question_id] = field
    scores: dict[str, float] = {}
    stages = expected.get("stages")
    if not isinstance(stages, dict):
        return None
    for stage in ("pre_review", "confirmation"):
        rows = stages.get(stage)
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                return None
            identity = row.get("identity")
            question_id = row.get("question_id")
            if (not isinstance(identity, str) or not identity
                    or identity in scores):
                return None
            if question_id is not None:
                field = fields_by_question.get(question_id)
                if field is None:
                    return None
                score = field_metadata_confidence(field)
            else:
                # Fixed workflow controls have no questionnaire metadata row.
                score = field_metadata_confidence({
                    "name": identity,
                    "input_type": row.get("input_type"),
                    "ambiguous": False,
                })
            if not is_valid_confidence_score(score):
                return None
            scores[identity] = score
    if set(scores) != set(_MOCK_STAGE_IDENTITIES):
        return None
    return scores


def analyze_rendered_stages(pre_review_controls: object, confirmation_controls: object) -> dict:
    """Project two bounded DOM snapshots to structural categories only."""
    stages = {}
    for stage, controls in (("pre_review", pre_review_controls),
                            ("confirmation", confirmation_controls)):
        if not isinstance(controls, list) or not controls:
            return {"status": "UNKNOWN", "stages": {}}
        rows = []
        seen = set()
        for control in controls:
            if not isinstance(control, dict):
                return {"status": "UNKNOWN", "stages": {}}
            identity_value = control.get("name")
            if not isinstance(identity_value, str) or not identity_value:
                return {"status": "UNKNOWN", "stages": {}}
            question_id = _QUESTION_ALIASES.get(identity_value, identity_value)
            contract = _QUESTION_CONTROLS.get(question_id)
            if contract is not None and contract[0] == stage:
                _, expected_identity, tag, input_type, required, category = contract
                if identity_value != expected_identity:
                    return {"status": "UNKNOWN", "stages": {}}
                multiple = False
            else:
                workflow = _WORKFLOW_CONTROLS.get(stage, {}).get(identity_value)
                if workflow is None:
                    return {"status": "UNKNOWN", "stages": {}}
                tag, input_type, required, multiple, category = workflow
                question_id = None
            if identity_value in seen:
                return {"status": "UNKNOWN", "stages": {}}
            seen.add(identity_value)
            observed_question_id = control.get("question_id")
            if observed_question_id not in (None, question_id):
                return {"status": "UNKNOWN", "stages": {}}
            control_id = control.get("id")
            if control_id is not None and control_id != identity_value:
                return {"status": "UNKNOWN", "stages": {}}
            rows.append({
                "question_id": question_id,
                "identity": identity_value,
                "tag": control.get("tag"),
                "input_type": control.get("input_type"),
                "required": control.get("required"),
                "multiple": control.get("multiple"),
                "category": category,
            })
        stages[stage] = rows
    return {"status": "PASS", "stages": stages}


def classification_result(
    expected: object,
    observed: object,
    *,
    field_confidences: Mapping[str, float] | None = None,
    minimum_field_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
) -> str:
    """Pass only when both real mock stages match structurally and meet confidence."""
    if not _valid_confidence_score(minimum_field_confidence):
        return "REVIEW_REQUIRED"
    threshold = float(minimum_field_confidence)
    if (not isinstance(expected, dict) or expected.get("status") != "PASS"
            or not isinstance(observed, dict) or observed.get("status") != "PASS"
            or not isinstance(expected.get("stages"), dict)
            or not isinstance(observed.get("stages"), dict)
            or set(expected["stages"]) != {"pre_review", "confirmation"}
            or set(observed["stages"]) != {"pre_review", "confirmation"}):
        return "REVIEW_REQUIRED"
    all_identities: set[str] = set()
    for stage in ("pre_review", "confirmation"):
        wanted_rows = expected["stages"][stage]
        current_rows = observed["stages"][stage]
        if (not isinstance(wanted_rows, list) or not isinstance(current_rows, list)
                or len(wanted_rows) != len(current_rows)):
            return "REVIEW_REQUIRED"
        wanted = {row.get("identity"): row for row in wanted_rows if isinstance(row, dict)}
        current = {row.get("identity"): row for row in current_rows if isinstance(row, dict)}
        if (len(wanted) != len(wanted_rows) or len(current) != len(current_rows)
                or set(wanted) != set(current)):
            return "REVIEW_REQUIRED"
        for identity_value in wanted:
            wanted_row = wanted[identity_value]
            current_row = current[identity_value]
            if "classification_confidence" in current_row:
                raw_score = current_row["classification_confidence"]
                if not _valid_confidence_score(raw_score) or float(raw_score) < threshold:
                    return "REVIEW_REQUIRED"
                current_row = {
                    key: value for key, value in current_row.items()
                    if key != "classification_confidence"
                }
            if wanted_row != current_row:
                return "REVIEW_REQUIRED"
            if isinstance(identity_value, str) and identity_value:
                all_identities.add(identity_value)
    if field_confidences is not None and not has_acceptable_field_classification_confidence(
        field_confidences,
        expected_identities=all_identities,
        minimum_confidence=threshold,
    ):
        return "REVIEW_REQUIRED"
    return _RESULT


def record_form_classification_receipt(
        store, *, application_id: str, attempt_id: str, route_id: str,
        profile_version: str, document_version: int,
        questionnaire_sha256: str, form_valid: bool,
        confirmation_form_valid: bool,
        expected_analysis: object, observed_analysis: object,
        field_confidences: Mapping[str, float] | None = None,
        minimum_field_confidence: float = DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
) -> bool:
    """Append one exact-scope PASS receipt; invalid or stale inputs produce none."""
    if (not all(isinstance(value, str) and value for value in
                (application_id, attempt_id, route_id))
            or not isinstance(profile_version, str) or not profile_version
            or len(profile_version) > 128
            or type(document_version) is not int or document_version < 1
            or not isinstance(questionnaire_sha256, str)
            or not _FINGERPRINT.fullmatch(questionnaire_sha256)
            or form_valid is not True or confirmation_form_valid is not True
            or classification_result(
                expected_analysis,
                observed_analysis,
                field_confidences=field_confidences,
                minimum_field_confidence=minimum_field_confidence,
            ) != _RESULT):
        return False

    receipt = {
        "schema_version": 1,
        "application_id": application_id,
        "attempt_id": attempt_id,
        "route_id": route_id,
        "profile_version": profile_version,
        "document_version": document_version,
        "questionnaire_sha256": questionnaire_sha256,
        "result": _RESULT,
    }
    receipt_id = _receipt_id(application_id, attempt_id)
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id).with_for_update()).mappings().one_or_none()
        if (application is None
                or application["state"] not in {
                    "READY_TO_SUBMIT", "SUBMITTING", "CONFIRMED",
                    "SUBMISSION_UNCONFIRMED",
                }
                or application["target"] != "MOCK"
                or application["route_id"] != route_id
                or application["profile_version"] != profile_version
                or application["document_version"] != document_version):
            return False
        profile = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == application["profile_id"])).scalar_one_or_none()
        if profile != profile_version:
            return False
        company_id = connection.execute(select(m.jobs.c.company_id).where(
            m.jobs.c.id == application["job_id"])).scalar_one_or_none()
        route = connection.execute(select(m.routes).where(
            m.routes.c.id == route_id, m.routes.c.job_id == application["job_id"],
            m.routes.c.company_id == company_id)).mappings().one_or_none()
        if route is None:
            return False
        attempt = connection.execute(select(m.attempts).where(
            m.attempts.c.id == attempt_id,
            m.attempts.c.application_id == application_id).with_for_update()).mappings().one_or_none()
        started = connection.execute(select(m.audit).where(
            m.audit.c.id == _event_id(STARTED, attempt_id),
            m.audit.c.entity_id == application_id,
            m.audit.c.action == STARTED)).mappings().one_or_none()
        start_payload = started["payload"] if started else None
        snapshot = start_payload.get("snapshot") if isinstance(start_payload, dict) else None
        if (attempt is None or attempt["state"] not in {
                "RUNNING", "CONFIRMED", "SUBMISSION_UNCONFIRMED",
        }
                or not isinstance(start_payload, dict)
                or start_payload.get("schema_version") != 1
                or start_payload.get("attempt_id") != attempt_id
                or start_payload.get("adapter") != "mock-ats"
                or not isinstance(start_payload.get("input_fingerprint"), str)
                or not _FINGERPRINT.fullmatch(start_payload["input_fingerprint"])
                or not isinstance(snapshot, dict)
                or input_fingerprint(snapshot) != start_payload["input_fingerprint"]
                or snapshot.get("route_id") != route_id
                or snapshot.get("profile_id") != application["profile_id"]
                or snapshot.get("profile_version") != profile_version
                or snapshot.get("document_version") != document_version
                or snapshot.get("mode") != "MOCK_SUBMISSION"
                or route is None or route["provider"] != "mock-ats"
                or route["provider"] != snapshot.get("provider")
                or route["tenant"] != snapshot.get("tenant")
                or route["requisition"] != snapshot.get("requisition")
                or not isinstance(route["url"], str)
                or snapshot.get("route_url_sha256") != hashlib.sha256(
                    route["url"].encode("utf-8")).hexdigest()):
            return False
        receipt["input_sha256"] = start_payload["input_fingerprint"]
        preflight = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        if (not isinstance(preflight, dict) or preflight.get("result") != "PASS"
                or not _preflight_has_resolved_required_questions(preflight)
                or preflight.get("route_id") != route_id
                or preflight.get("profile_version") != profile_version
                or preflight.get("document_version") != document_version
                or preflight.get("metadata_fingerprint") != questionnaire_sha256):
            return False

        values = {"id": receipt_id, "entity_id": application_id,
                  "action": ACTION, "payload": receipt, "timestamp": now()}
        existing = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.id == receipt_id, m.audit.c.action == ACTION)).scalar_one_or_none()
        if existing is not None:
            return existing == receipt
        if application["state"] != "READY_TO_SUBMIT" or attempt["state"] != "RUNNING":
            return False
        if connection.dialect.name == "sqlite":
            statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
                index_elements=[m.audit.c.id])
        elif connection.dialect.name == "postgresql":
            statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
                index_elements=[m.audit.c.id])
        else:
            return False
        connection.execute(statement)
        persisted = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.id == receipt_id, m.audit.c.action == ACTION)).scalar_one_or_none()
        return persisted == receipt
