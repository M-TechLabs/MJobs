"""Immutable, value-free receipts for current mock form validation."""

from __future__ import annotations

import hashlib
import re

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.attempt_history import STARTED, _event_id, input_fingerprint
from services.applications.form_analysis import analyze_questionnaire


ACTION = "APPLICATION_FORM_CLASSIFICATION_RECEIPT"
_RESULT = "PASS"
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


def _receipt_id(application_id: str, attempt_id: str) -> str:
    return identity("application-form-classification-receipt-v1", application_id, attempt_id)


def _supported_shape(analysis: object):
    if not isinstance(analysis, dict) or analysis.get("status") != "PASS":
        return None
    fields = analysis.get("fields")
    if not isinstance(fields, list) or not fields:
        return None
    shape = []
    for index, field in enumerate(fields):
        if (not isinstance(field, dict) or field.get("ambiguous") is not False
                or field.get("semantic_classification") not in {"standard", "sensitive"}):
            return None
        input_type = field.get("input_type")
        if field.get("tag") == "select" and input_type in {"select-one", "select-multiple"}:
            input_type = "select"
        identity_value = field.get("id") or field.get("name")
        if not isinstance(identity_value, str) or not identity_value:
            return None
        shape.append({
            "index": field.get("index"), "identity": identity_value,
            "tag": field.get("tag"), "input_type": input_type,
            "semantic_field_id": field.get("semantic_field_id"),
            "semantic_classification": field.get("semantic_classification"),
            "sensitivity": field.get("sensitivity"),
            "ambiguous": field.get("ambiguous"),
        })
        if shape[-1]["index"] != index:
            return None
    return shape


def analyze_visible_questionnaire(questionnaire: object) -> dict:
    """Classify only explicitly visible, enabled questionnaire controls."""
    if not isinstance(questionnaire, dict) or not isinstance(questionnaire.get("questions"), list):
        return {"status": "UNKNOWN", "fields": []}
    supported = []
    for question in questionnaire["questions"]:
        if not isinstance(question, dict):
            return {"status": "UNKNOWN", "fields": []}
        visible = question.get("visible", True)
        disabled = question.get("disabled", False)
        if type(visible) is not bool or type(disabled) is not bool:
            return {"status": "UNKNOWN", "fields": []}
        if visible and not disabled:
            supported.append(question)
    if not supported:
        return {"status": "UNKNOWN", "fields": []}
    return analyze_questionnaire({**questionnaire, "questions": supported})


def classification_result(expected: object, observed: object) -> str:
    """Pass only when current observed controls match the supported preflight shape."""
    expected_shape = _supported_shape(expected)
    observed_shape = _supported_shape(observed)
    if (expected_shape is None or observed_shape is None
            or len(expected_shape) != len(observed_shape)):
        return "REVIEW_REQUIRED"
    for wanted, current in zip(expected_shape, observed_shape):
        if any(wanted[key] != current[key] for key in (
                "index", "identity", "tag", "semantic_field_id",
                "semantic_classification", "sensitivity", "ambiguous")):
            return "REVIEW_REQUIRED"
        if wanted["input_type"] is not None and wanted["input_type"] != current["input_type"]:
            return "REVIEW_REQUIRED"
    return _RESULT


def record_form_classification_receipt(
        store, *, application_id: str, attempt_id: str, route_id: str,
        profile_version: str, document_version: int,
        questionnaire_sha256: str, form_valid: bool,
        expected_analysis: object, observed_analysis: object) -> bool:
    """Append one exact-scope PASS receipt; invalid or stale inputs produce none."""
    if (not all(isinstance(value, str) and value for value in
                (application_id, attempt_id, route_id))
            or not isinstance(profile_version, str) or not profile_version
            or len(profile_version) > 128
            or type(document_version) is not int or document_version < 1
            or not isinstance(questionnaire_sha256, str)
            or not _FINGERPRINT.fullmatch(questionnaire_sha256)
            or form_valid is not True
            or classification_result(expected_analysis, observed_analysis) != _RESULT):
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
