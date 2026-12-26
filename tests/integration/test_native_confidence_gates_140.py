"""MJ-REQ-140: owned ATS submission with the actual adapter and durable gates."""
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from services.applications import mock_adapter
from services.applications.adapter_confidence import derive_adapter_confidence
from services.applications.adapter_evidence_receipts import ACTION, read_current_adapter_evidence
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.attempt_history import attempt_id_for_request
from services.applications.form_analysis import analyze_controls, evaluate_field_classification_confidence
from services.applications.owned_ats_execution import _hash
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_owned_ats_execution import (
    _native_application, run_native, save_answers_and_reprepare,
)


@pytest.fixture
def gated_application(tmp_path, gate):
    preferences = {
        "source_submission_policy": {
            "sources": {"greenhouse": {"autofill": gate != "source", "autosubmit": False}},
            "unknown": {"autofill": False, "autosubmit": False},
        },
        "application_rules": {"enabled": True, "rules": [
            {"id": "minimum", "field": "match_score", "op": "gte",
             "value": 101 if gate == "user" else 0},
        ]},
    }
    yield from _native_application(tmp_path, "greenhouse", preferences)


@pytest.mark.parametrize("gate,threshold,reason", [
    ("equal", 80, None),
    ("above", 79, None),
    ("below", 81, "CONFIDENCE_BELOW_THRESHOLD"),
    ("field_equal", 80, None),
    ("field_low", 80, "APPLICATION_FORM_CLASSIFICATION_REQUIRED"),
    ("question", 80, "QUESTION_PREFLIGHT"),
    ("documents", 80, "QUALITY_REVIEW_REQUIRED"),
    ("duplicate", 80, "DUPLICATE_APPLICATION"),
    ("source", 80, "SOURCE_AUTOFILL_DISABLED"),
    ("user", 80, "APPLICATION_RULES_DENIED"),
])
def test_native_gate_conjunction(gated_application, gate, threshold, reason):
    case = gated_application
    store, app_id = case["store"], case["app_id"]
    adapter = derive_adapter_confidence(GreenhouseApplicationAdapter())
    assert (adapter.status, adapter.score) == ("VERIFIED", 80)

    def audits(action):
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == app_id, m.audit.c.action == action,
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).scalars())

    if gate == "question":
        answers = store.profile("fixture")["answers"]
        save_answers_and_reprepare(case, [row for row in answers if row["id"] != "fixture_question"])
    if gate == "duplicate":
        set_application_pipeline_status(store, "fixture", app_id, "APPLIED", "earlier-application")

    persist = mock_adapter.persist_preflight
    authorize = mock_adapter.authorize_submission
    decisions = []

    def observe_preflight(db, application_id, result):
        # A supplemental classifier report must survive the audit allowlist.
        # Derive it from a direct identity or a context-only email control.
        if gate in {"field_equal", "field_low"}:
            control = ({"tag": "input", "id": "email"} if gate == "field_equal" else
                       {"tag": "input", "nearby_text": "Email address", "input_type": "email"})
            report = evaluate_field_classification_confidence(analyze_controls([control]))
            result = {**result, "min_field_classification_confidence": report["min_observed_confidence"]}
        persist(db, application_id, result)

    def observe_admission(db, application_id, confidence, policy, **kwargs):
        assert confidence == adapter.score
        assert not policy.external_submissions_enabled
        if gate == "documents":
            # Simulate loss of a material binding after upload and before reservation.
            with db.engine.begin() as connection:
                row = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "DOCUMENTS_VALIDATED",
                )).mappings().one()
                payload = row["payload"]
                payload["documents"][0]["sha256"]["pdf"] = "0" * 64
                connection.execute(update(m.audit).where(m.audit.c.id == row["id"]).values(payload=payload))
        decision = authorize(db, application_id, confidence, policy, **kwargs)
        decisions.append(decision)
        return decision

    with patch("services.applications.configuration.configured_submission_policy",
               return_value=Policy(minimum_confidence=threshold)), \
            patch.object(mock_adapter, "persist_preflight", observe_preflight), \
            patch.object(mock_adapter, "authorize_submission", observe_admission):
        result, request_id = run_native(case, "confidence-" + gate, submit=True)

    receipt = httpx.get(case["origin"] + "/ats/receipts/" + app_id).json()
    with store.engine.connect() as connection:
        operation_state = connection.execute(select(m.operations.c.state).where(
            m.operations.c.id == request_id)).scalar_one()
    if reason:
        assert operation_state == "BLOCKED"
        assert case["faults"]["posts"] == 0
        assert receipt == {"status": "not_found"}
        assert not audits("SUBMITTING") and not audits("APPLICATION_SUBMITTED")
        assert result["state"] == "REVIEW_REQUIRED", result["trace"]
    else:
        assert operation_state == "COMPLETED"
        assert result["state"] == "CONFIRMED", result["trace"]
        assert case["faults"]["posts"] == receipt["submission_count"] == 1
        assert receipt["request_id"] == request_id

    if gate in {"source", "question"}:
        assert not decisions
        assert any(step.startswith(reason) for step in result["trace"])
        if gate == "question":
            assert audits("APPLICATION_QUESTION_PREFLIGHT")[-1]["result"] != "PASS"
        return

    decision, = decisions
    assert decision.allowed == (reason is None)
    if reason:
        assert reason in decision.reasons
    attempt_id = attempt_id_for_request(app_id, request_id)
    review, = audits("OWNED_ATS_EXECUTION_REVIEWED")
    evidence, = audits(ACTION)
    assert evidence["receipt_sha256"] == _hash({
        key: value for key, value in evidence.items() if key != "receipt_sha256"})
    assert evidence["request_id"] == request_id and evidence["attempt_id"] == attempt_id
    assert evidence["application_id"] == app_id
    for key in ("profile_version", "document_version", "route_id"):
        assert evidence[key] == result[key]
    # A blocked operation retains the observation for diagnosis, but the
    # completed-operation reader must not promote it to current evidence.
    assert read_current_adapter_evidence(store, app_id, attempt_id) == (
        None if reason else evidence)
    assert review["attempt_id"] == attempt_id
    assert review["contract"]["analysis_sha256"] == evidence["analysis_sha256"]
    preflight = audits("APPLICATION_QUESTION_PREFLIGHT")[-1]
    assert preflight["result"] == "PASS" and preflight["missing"] == []
    assert review["metadata_fingerprint"] == preflight["metadata_fingerprint"]
    assert evidence["preflight_fingerprint"] == preflight["metadata_fingerprint"]
    if gate in {"field_equal", "field_low"}:
        assert preflight["min_field_classification_confidence"] == (80 if gate == "field_equal" else 65)
    if gate not in {"below", "duplicate"}:
        rule, = audits("APPLICATION_RULES_EVALUATED")
        assert rule["source"] == "PROFILE"
        assert rule["decision"] == ("DENIED" if gate == "user" else "ALLOWED")
    if not reason:
        reservation, = audits("SUBMITTING")
        assert reservation["attempt_id"] == attempt_id
        assert receipt["review_sha256"] == review["review_sha256"]
        assert {doc["sha256"] for doc in review["contract"]["documents"]} == {
            receipt["resume_sha256"], receipt["cover_letter_sha256"]}
