"""Fresh independent MJ-REQ-140 denial evidence through existing product flows.

This file intentionally derives each expected refusal from current-main inputs
and contracts instead of copying fixed thresholds. It runs the owned ATS
loopback fixture through the public API and worker execution path, and every
denial asserts that no submission POST was sent, no SUBMITTING reservation was
persisted, no APPLICATION_SUBMITTED audit exists, and no SUBMIT attempt step ran.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import os
from unittest.mock import patch

import httpx
from fastapi.responses import Response
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.adapter_confidence import (
    CAPABILITY_WEIGHTS,
    FIXTURE_CAPABILITY_RECORDS,
    STATUS_VERIFIED,
    derive_adapter_confidence,
)
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_analysis import (
    analyze_controls,
    evaluate_field_classification_confidence,
)
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.source_policy_gate import evaluate_source_autofill
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.tracking.applications import set_application_pipeline_status
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


@contextmanager
def bounded_case(tmp_path, *, preferences=None, provider="greenhouse"):
    """Own one SQLite store, loopback fixture server and public API client."""
    store = None
    try:
        store = Store(f"sqlite:///{(tmp_path / 'evidence.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        if preferences is not None:
            profile["preferences"] = deepcopy(preferences)
        for row in profile["answers"]:
            row["question"] = MOCK_ANSWER_SLOTS[row["id"]]
        store.save_profile(profile)
        faults = {"posts": 0}
        server_app = create_mock_app(
            tmp_path / "receipts.json", scenario="native-" + provider,
        )

        @server_app.middleware("http")
        async def count_unsafe_methods(request, call_next):
            response = await call_next(request)
            content = b"".join(
                [chunk async for chunk in response.body_iterator]
            )
            if request.method == "POST":
                faults["posts"] += 1
            return Response(
                content, status_code=response.status_code,
                headers={
                    key: value for key, value in response.headers.items()
                    if key != "content-length"
                },
            )

        with patch(
            "fixtures.mock_server.create_mock_app", return_value=server_app,
        ), fixture_server(
            receipt_file=tmp_path / "receipts.json",
            scenario="native-" + provider,
        ) as origin:
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            )
            app_id = prepare(store, job["id"], "fixture", tmp_path)
            record_mock_slot_reviews(store, app_id, origin)
            with TestClient(
                create_app(store, origin, tmp_path, operation_mode="FIXTURE"),
            ) as client:
                yield {
                    "store": store,
                    "origin": origin,
                    "root": tmp_path,
                    "app_id": app_id,
                    "client": client,
                    "job_id": job["id"],
                    "provider": provider,
                    "faults": faults,
                }
    finally:
        if store is not None:
            store.engine.dispose()


def run_case(case, request_id, *, submit=True):
    """Run the public mock-run API and worker while observing admission only."""
    response = case["client"].post(
        f'/profiles/fixture/applications/{case["app_id"]}/mock-run',
        json={"submit": submit, "request_id": request_id},
    )
    assert response.status_code == 202, response.text
    operation_id = response.json()["operation_id"]
    decisions = []
    original = mock_adapter._authorize

    def observe(store, application_id, confidence, *args, **kwargs):
        decision = original(
            store, application_id, confidence, *args, **kwargs,
        )
        decisions.append((confidence, decision))
        return decision

    with patch.object(mock_adapter, "_authorize", observe), patch.dict(
        os.environ,
        {
            "MJOBS_DATABASE_URL": case["store"].url,
            "MJOBS_OUTPUT_DIR": str(case["root"]),
            "MJOBS_MOCK_ORIGIN": case["origin"],
            "MJOBS_OPERATION_MODE": "FIXTURE",
        },
    ):
        execute_operation(operation_id)
    return (
        case["store"].application(case["app_id"]),
        operation_id,
        decisions,
    )


def assert_no_submission_effect(case, result, operation_id):
    assert result["state"] == "REVIEW_REQUIRED", result["trace"]
    assert result.get("confirmation") is None
    assert case["faults"]["posts"] == 0
    assert httpx.get(
        case["origin"] + "/ats/receipts/" + case["app_id"],
    ).json() == {"status": "not_found"}
    with case["store"].engine.connect() as connection:
        operation_state, operation_error = connection.execute(
            select(m.operations.c.state, m.operations.c.error).where(
                m.operations.c.id == operation_id,
            )
        ).one()
        forbidden_actions = list(connection.execute(
            select(m.audit.c.action).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action.in_(
                    ["SUBMITTING", "APPLICATION_SUBMITTED"],
                ),
            )
        ).scalars())
        attempt_steps = [
            list(steps) for steps in connection.execute(
                select(m.attempts.c.steps).where(
                    m.attempts.c.application_id == case["app_id"],
                )
            ).scalars()
            if steps
        ]
    assert operation_state == "BLOCKED", (operation_state, operation_error)
    assert forbidden_actions == []
    assert not any(
        str(step).split(":", 1)[0] in {"SUBMIT", "VERIFY_CONFIRMATION"}
        for steps in attempt_steps
        for step in steps
    )


def latest_audit_payload(store, application_id, action):
    with store.engine.connect() as connection:
        return connection.execute(
            select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == action,
            ).order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
            ).limit(1)
        ).scalar_one_or_none()


def test_bounded_fixture_dry_run_control_reaches_review_without_submission(
        tmp_path):
    with bounded_case(tmp_path) as case:
        result, operation_id, decisions = run_case(
            case, "independent-dry-run-control", submit=False,
        )
        assert result["state"] == "DRY_RUN_COMPLETE", result["trace"]
        assert decisions == []
        assert case["faults"]["posts"] == 0
        assert httpx.get(
            case["origin"] + "/ats/receipts/" + case["app_id"],
        ).json() == {"status": "not_found"}
        with case["store"].engine.connect() as connection:
            operation_state = connection.execute(
                select(m.operations.c.state).where(
                    m.operations.c.id == operation_id,
                )
            ).scalar_one()
            forbidden_actions = list(connection.execute(
                select(m.audit.c.action).where(
                    m.audit.c.entity_id == case["app_id"],
                    m.audit.c.action.in_(
                        ["SUBMITTING", "APPLICATION_SUBMITTED"],
                    ),
                )
            ).scalars())
        assert operation_state == "COMPLETED"
        assert forbidden_actions == []


def test_adapter_score_below_independently_derived_threshold_denies(tmp_path):
    adapter = GreenhouseApplicationAdapter()
    declared = adapter.capabilities()
    assert set(declared) == set(CAPABILITY_WEIGHTS)
    record = FIXTURE_CAPABILITY_RECORDS["greenhouse"]
    assert record.declared_capabilities == declared
    # Independently derive the score from the declared capabilities and their
    # fixture evidence rather than assuming the fixed 80 result.
    expected_score = sum(
        CAPABILITY_WEIGHTS[capability]
        for capability, supported in declared.items()
        if supported and record.fixture_tests.get(capability)
    )
    derived = derive_adapter_confidence(adapter)
    assert derived.status == STATUS_VERIFIED
    assert derived.score == expected_score
    threshold = derived.score + 1
    assert derived.score < threshold <= 100

    with bounded_case(tmp_path) as case:
        with patch(
            "services.applications.configuration.configured_submission_policy",
            return_value=Policy(
                external_submissions_enabled=False,
                minimum_confidence=threshold,
            ),
        ):
            result, operation_id, decisions = run_case(
                case, "independent-score-below",
            )
        assert_no_submission_effect(case, result, operation_id)
        assert "POLICY_GATE" in result["trace"]
        assert len(decisions) == 1
        confidence, decision = decisions[0]
        assert confidence == derived.score
        assert decision.allowed is False
        assert "CONFIDENCE_BELOW_THRESHOLD" in decision.reasons


def test_unresolved_required_field_denied_before_browser(tmp_path):
    with bounded_case(tmp_path) as case:
        questionnaire = httpx.get(
            case["origin"] + f'/ats/native/{case["provider"]}/B/questions',
        ).json()
        answers = deepcopy(case["store"].profile("fixture")["answers"])
        answer_ids = {row["id"] for row in answers}
        required_answer_ids = sorted({
            answer_id
            for question in questionnaire["questions"]
            if question.get("required") is True
            for answer_id in (question.get("requirements") or {}).get(
                "answer_ids", [],
            )
            if answer_id in answer_ids
        })
        assert required_answer_ids
        removed_answer_id = required_answer_ids[0]
        current_profile = case["store"].profile("fixture")
        payload = deepcopy(PROFILE)
        payload.update(
            name=current_profile["name"],
            email=current_profile["email"],
            answers=[
                row for row in answers if row["id"] != removed_answer_id
            ],
            expected_version=current_profile["version"],
        )
        saved = case["client"].put("/profiles", json=payload)
        assert saved.status_code == 200, saved.text
        application = case["store"].application(case["app_id"])
        reprepare = case["client"].post(
            f'/profiles/fixture/applications/{case["app_id"]}/reprepare',
            json={
                "expected_profile_version": saved.json()["version"],
                "expected_application_profile_version":
                    application["profile_version"],
                "expected_document_version":
                    application["document_version"],
                "expected_state": application["state"],
            },
        )
        assert reprepare.status_code == 200, reprepare.text

        result, operation_id, decisions = run_case(
            case, "independent-unresolved-field",
        )
        assert_no_submission_effect(case, result, operation_id)
        assert decisions == []
        assert any(
            step.startswith("QUESTION_PREFLIGHT_")
            for step in result["trace"]
        )
        preflight = latest_audit_payload(
            case["store"], case["app_id"],
            "APPLICATION_QUESTION_PREFLIGHT",
        )
        assert preflight["result"] != "PASS"
        assert preflight["missing"]


def test_low_field_classification_confidence_denies(tmp_path):
    threshold = Policy().minimum_confidence
    direct = analyze_controls([
        {
            "tag": "input",
            "id": "email",
            "name": "email",
            "label": "Email",
            "input_type": "email",
        },
    ])
    context_only = analyze_controls([
        {
            "tag": "input",
            "nearby_text": "Email address",
            "input_type": "email",
        },
    ])
    assert evaluate_field_classification_confidence(
        direct, minimum_confidence=threshold,
    )["passed"] is True
    report = evaluate_field_classification_confidence(
        context_only, minimum_confidence=threshold,
    )
    assert report["passed"] is False
    assert report["reason"] == "FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD"
    low_minimum = report["min_observed_confidence"]
    assert isinstance(low_minimum, (int, float))
    assert low_minimum < threshold
    expected_adapter_score = derive_adapter_confidence(
        GreenhouseApplicationAdapter(),
    ).score

    with bounded_case(tmp_path) as case:
        original_persist = mock_adapter.persist_preflight

        def persist_with_derived_confidence(store, application_id, result):
            # No production producer emits this key on current main; this
            # fixture supplies analyzer-derived evidence at the existing
            # preflight writer boundary without changing any product code.
            enriched = result
            if result.get("result") == "PASS":
                enriched = {
                    **result,
                    "min_field_classification_confidence": low_minimum,
                }
            return original_persist(store, application_id, enriched)

        with patch.object(
            mock_adapter, "persist_preflight",
            persist_with_derived_confidence,
        ):
            result, operation_id, decisions = run_case(
                case, "independent-field-confidence",
            )
        assert_no_submission_effect(case, result, operation_id)
        assert "POLICY_GATE" in result["trace"]
        assert len(decisions) == 1
        confidence, decision = decisions[0]
        assert confidence == expected_adapter_score
        assert decision.allowed is False
        assert "APPLICATION_FORM_CLASSIFICATION_REQUIRED" in decision.reasons
        preflight = latest_audit_payload(
            case["store"], case["app_id"],
            "APPLICATION_QUESTION_PREFLIGHT",
        )
        assert preflight["min_field_classification_confidence"] == float(
            low_minimum,
        )


def test_invalid_document_binding_denied_at_admission(tmp_path):
    with bounded_case(tmp_path) as case:
        with case["store"].engine.begin() as connection:
            row = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == case["app_id"],
                    m.audit.c.action == "DOCUMENTS_VALIDATED",
                ).order_by(
                    m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
                ).limit(1)
            ).mappings().one()
            payload = deepcopy(row["payload"])
            assert payload["documents"]
            original_digest = payload["documents"][0]["sha256"]["pdf"]
            replacement = (
                ("0" if original_digest[0] != "0" else "1")
                + original_digest[1:]
            )
            assert replacement != original_digest
            payload["documents"][0]["sha256"]["pdf"] = replacement
            connection.execute(
                update(m.audit).where(
                    m.audit.c.id == row["id"],
                ).values(payload=payload)
            )

        result, operation_id, decisions = run_case(
            case, "independent-invalid-docs",
        )
        assert_no_submission_effect(case, result, operation_id)
        assert len(decisions) == 1
        _, decision = decisions[0]
        assert decision.allowed is False
        assert "QUALITY_REVIEW_REQUIRED" in decision.reasons
        assert "UNVERIFIED_FACTS" in decision.reasons


def test_duplicate_application_denied_before_submission(tmp_path):
    with bounded_case(tmp_path) as case:
        set_application_pipeline_status(
            case["store"], "fixture", case["app_id"],
            "APPLIED", "earlier-application",
        )
        result, operation_id, decisions = run_case(
            case, "independent-duplicate",
        )
        assert_no_submission_effect(case, result, operation_id)
        assert len(decisions) == 1
        _, decision = decisions[0]
        assert decision.allowed is False
        assert "DUPLICATE_APPLICATION" in decision.reasons


def test_source_policy_autofill_toggle_denied_before_browser(tmp_path):
    provider = GreenhouseApplicationAdapter.provider
    preferences = {
        "source_submission_policy": {
            "sources": {
                provider: {"autofill": False, "autosubmit": False},
            },
            "unknown": {"autofill": False, "autosubmit": False},
        },
    }
    with bounded_case(tmp_path, preferences=preferences) as case:
        expected = evaluate_source_autofill(
            case["store"].profile("fixture"), provider,
        )
        assert expected.allowed is False
        assert "SOURCE_AUTOFILL_DISABLED" in expected.reasons
        result, operation_id, decisions = run_case(
            case, "independent-source-policy",
        )
        assert_no_submission_effect(case, result, operation_id)
        assert decisions == []
        assert any(
            step.startswith("SOURCE_AUTOFILL_DISABLED")
            for step in result["trace"]
        )


def test_saved_profile_rule_toggle_denied_at_admission(tmp_path):
    # Policy scores are bounded to 0..100 by packages/domain/safety.py.
    max_score = 100
    rule_value = max_score + 1
    preferences = {
        "application_rules": {
            "enabled": True,
            "rules": [{
                "id": "deny-at-score-ceiling",
                "field": "match_score",
                "op": "gte",
                "value": rule_value,
            }],
        },
    }
    with bounded_case(tmp_path, preferences=preferences) as case:
        with case["store"].engine.connect() as connection:
            match_score = connection.execute(
                select(m.matches.c.score).where(
                    m.matches.c.job_id == case["job_id"],
                    m.matches.c.profile_id == "fixture",
                    m.matches.c.profile_version ==
                        case["store"].profile("fixture")["version"],
                )
            ).scalar_one()
        assert match_score is not None
        assert 0 <= match_score <= max_score < rule_value
        result, operation_id, decisions = run_case(
            case, "independent-user-rule",
        )
        assert_no_submission_effect(case, result, operation_id)
        assert "POLICY_GATE" in result["trace"]
        assert len(decisions) == 1
        _, decision = decisions[0]
        assert decision.allowed is False
        assert decision.reasons[0] == "APPLICATION_RULES_DENIED"
        rule_payload = latest_audit_payload(
            case["store"], case["app_id"],
            "APPLICATION_RULES_EVALUATED",
        )
        assert rule_payload["decision"] == "DENIED"
        assert rule_payload["source"] == "PROFILE"
