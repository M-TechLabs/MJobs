"""Unit tests for MJ-REQ-140 / MJ-REQ-150 numeric field classification confidence gate."""

from __future__ import annotations

import math
import unittest

from sqlalchemy import select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from services.applications.attempt_history import start_attempt
from services.applications.form_analysis import (
    DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
    analyze_controls,
    analyze_field_confidences,
    evaluate_field_classification_confidence,
    field_classification_confidence,
    is_valid_confidence_score,
)
from services.applications.form_classification_receipts import (
    ACTION,
    analyze_rendered_stages,
    analyze_visible_questionnaire,
    classification_result,
    has_acceptable_field_classification_confidence,
    has_current_mock_pass,
    has_current_native_review,
    record_form_classification_receipt,
)
from services.applications.preflight import latest_preflight, persist_preflight, questionnaire_fingerprint
from services.applications.submission_admission import authorize_submission
from tests.integration import test_live_submission_intent_admission as fixture_support


def _all_stage_identities(observed: dict) -> set[str]:
    return {
        row["identity"]
        for stage in ("pre_review", "confirmation")
        for row in observed["stages"][stage]
    }


def _mock_questionnaire(route: dict) -> dict:
    return {
        "provider": route["provider"],
        "tenant": route["tenant"],
        "requisition": route["requisition"],
        "revision": 1,
        "questions": [
            {"id": "name", "required": True, "requirements": {"profile_paths": ["name"]}},
            {"id": "email", "required": True, "requirements": {"profile_paths": ["email"]}},
            {"id": "resume", "required": True, "requirements": {"document_kinds": ["resume"]}},
            {"id": "cover-letter", "required": True, "requirements": {"document_kinds": ["cover-letter"]}},
            {"id": "country", "required": True, "requirements": {"answer_ids": ["country"]}},
            {"id": "remote", "required": True, "requirements": {"answer_ids": ["remote"]}},
            {"id": "fixture_question", "required": True, "requirements": {"answer_ids": ["fixture_question"]}},
            {"id": "application-id", "required": True, "requirements": {"application_context": ["application_id"]}},
            {"id": "optional_note", "required": False, "requirements": {"answer_ids": ["optional_note"]}},
            {
                "id": "region",
                "required": False,
                "condition": {"question_id": "country", "equals": "United States"},
                "requirements": {"answer_ids": ["state"]},
            },
        ],
    }


def _rendered_stages() -> dict:
    pre_review = [
        {"name": "name", "tag": "input", "input_type": "text", "required": True, "multiple": False},
        {"name": "email", "tag": "input", "input_type": "email", "required": True, "multiple": False},
        {"name": "resume", "tag": "input", "input_type": "file", "required": True, "multiple": False},
        {"name": "cover", "tag": "input", "input_type": "file", "required": True, "multiple": False},
        {"name": "supporting", "tag": "input", "input_type": "file", "required": False, "multiple": True},
        {"name": "country", "id": "country", "tag": "select", "input_type": "select-one", "required": True, "multiple": False},
        {"name": "remote", "tag": "input", "input_type": "radio", "required": True, "multiple": False},
        {"name": "reviewed", "tag": "input", "input_type": "checkbox", "required": True, "multiple": False},
    ]
    confirmation = [
        {"name": "application_id", "tag": "input", "input_type": "text", "required": True, "multiple": False},
        {"name": "answer", "tag": "textarea", "input_type": "textarea", "required": True, "multiple": False},
        {"name": "confirmed", "tag": "input", "input_type": "checkbox", "required": True, "multiple": False},
    ]
    return analyze_rendered_stages(pre_review, confirmation)


class FormAnalysisFieldConfidenceTests(unittest.TestCase):
    def test_score_validator_rejects_non_numeric_bool_nan_inf_huge_int_and_out_of_range(self):
        for valid in (0, 0.0, 79.9, 80, 96.5, 100.0):
            self.assertTrue(is_valid_confidence_score(valid), valid)
        for invalid in (
            True, False, None, "80", -0.1, 100.1,
            math.nan, math.inf, -math.inf, 10**400, -(10**400),
        ):
            self.assertFalse(is_valid_confidence_score(invalid), invalid)

    def test_analyze_controls_preserves_schema_and_scores_deterministically(self):
        analysis = analyze_controls([
            {
                "tag": "input",
                "name": "email",
                "id": "email",
                "label": "Email address",
                "input_type": "email",
            },
            {
                "tag": "input",
                "name": "phone",
                "input_type": "tel",
            },
            {
                "tag": "input",
                "id": "full_name",
                "input_type": "text",
            },
            {
                "tag": "input",
                "input_type": "text",
                "nearby_text": "Email address",
            },
            {
                "tag": "input",
                "name": "mystery_xyz_123",
                "input_type": "text",
            },
        ])
        self.assertEqual(analysis["status"], "PASS")
        for field in analysis["fields"]:
            self.assertNotIn("classification_confidence", field)

        direct, name_only, id_only, context_only, unmapped = (
            field_classification_confidence(field) for field in analysis["fields"]
        )
        self.assertGreaterEqual(direct, DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE)
        self.assertLessEqual(direct, 100.0)
        self.assertGreaterEqual(name_only, DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE)
        self.assertGreaterEqual(id_only, DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE)
        self.assertGreater(context_only, 0.0)
        self.assertLess(context_only, DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE)
        self.assertEqual(unmapped, 0.0)

        gate = evaluate_field_classification_confidence(analysis)
        self.assertFalse(gate["passed"])
        self.assertEqual(gate["reason"], "FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD")
        self.assertEqual(gate["min_observed_confidence"], 0.0)
        failing_indices = [row["index"] for row in gate["failing_fields"]]
        self.assertEqual(failing_indices, [3, 4])

    def test_ambiguous_controls_receive_zero_confidence(self):
        analysis = analyze_controls([
            {"tag": "input", "id": "email", "name": "email", "label": "Email", "input_type": "email"},
            {"tag": "input", "id": "email", "name": "email_2", "label": "Confirm Email", "input_type": "email"},
        ])
        self.assertEqual(analysis["status"], "UNKNOWN")
        self.assertIsNone(analyze_field_confidences(analysis))
        for field in analysis["fields"]:
            self.assertTrue(field["ambiguous"])
            self.assertNotIn("classification_confidence", field)
            self.assertEqual(field_classification_confidence(field), 0.0)
        gate = evaluate_field_classification_confidence(analysis)
        self.assertFalse(gate["passed"])
        self.assertEqual(gate["reason"], "INVALID_FORM_ANALYSIS")

    def test_evaluator_passes_when_all_fields_meet_threshold_and_fails_closed(self):
        analysis = analyze_controls([
            {"tag": "input", "id": "email", "name": "email", "label": "Email", "input_type": "email"},
            {"tag": "input", "id": "name", "name": "name", "label": "Full Name", "input_type": "text"},
        ])
        projected = analyze_field_confidences(analysis)
        self.assertEqual(set(projected), {"email", "name"})
        self.assertTrue(all(score >= DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE for score in projected.values()))
        self.assertTrue(evaluate_field_classification_confidence(analysis)["passed"])
        self.assertFalse(evaluate_field_classification_confidence(analysis, minimum_confidence=True)["passed"])
        self.assertEqual(
            evaluate_field_classification_confidence(analysis, minimum_confidence=math.nan)["reason"],
            "INVALID_MINIMUM_CONFIDENCE",
        )
        self.assertEqual(
            evaluate_field_classification_confidence(analysis, minimum_confidence=10**400)["reason"],
            "INVALID_MINIMUM_CONFIDENCE",
        )
        tampered = {
            "status": "PASS",
            "fields": [{"index": 0, "id": "email", "classification_confidence": "99"}],
        }
        res = evaluate_field_classification_confidence(tampered)
        self.assertFalse(res["passed"])
        self.assertEqual(res["failing_fields"][0]["reason"], "MISSING_OR_INVALID_CONFIDENCE")


class FieldConfidenceReceiptAndAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_support.LiveSubmissionIntentAdmissionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.store = self.fixture.store
        application = self.store.application(self.fixture.application_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.fixture.application_id).values(target="MOCK"))
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"]).values(
                    provider="mock-ats", tenant="example",
                    url="https://mock-ats.example/jobs/" + application["job_id"]))
        self.application = self.store.application(self.fixture.application_id)
        with self.store.engine.connect() as connection:
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == self.application["route_id"])).mappings().one())
            self.documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application["id"],
                m.documents.c.version == self.application["document_version"],
            )).mappings()]

    def _persist_preflight(self, fingerprint: str, **extra):
        payload = {
            "result": "PASS",
            "reason": None,
            "profile_version": self.application["profile_version"],
            "document_version": self.application["document_version"],
            "route_id": self.application["route_id"],
            "provider": self.route["provider"],
            "tenant": self.route["tenant"],
            "requisition": self.route["requisition"],
            "missing": [],
            "metadata_fingerprint": fingerprint,
            **extra,
        }
        with self.store.engine.begin() as connection:
            self.store._audit(
                connection,
                self.application["id"],
                "APPLICATION_QUESTION_PREFLIGHT",
                payload,
            )

    def _reserve_attempt(self, request_id: str) -> str:
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application["id"]).values(state="PREPARED"))
        attempt_id = start_attempt(
            self.store, self.application, self.route, self.documents,
            submit=True, request_id=request_id)["id"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == attempt_id).values(steps=["VALIDATE:COMPLETED"]))
        self.store.transition(self.application["id"], ["PREPARED"], "FILLING")
        self.store.transition(self.application["id"], ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
        return attempt_id

    def test_persisted_preflight_keeps_refusals_without_untrusted_control_metadata(self):
        identities = _all_stage_identities(_rendered_stages())
        scores = dict.fromkeys(identities, 100)
        scores["email"] = 79
        app_id = self.application["id"]
        base = {
            "result": "PASS", "observed_at": "2026-10-29T05:59:00+00:00",
            **{key: self.application[key] for key in (
                "profile_version", "document_version", "route_id")},
        }
        for evidence, expected in (
            ({}, {}),
            ({"field_confidences": scores}, {"field_confidences": scores}),
            ({"field_confidences": {"unexpected-control": 99}}, {"field_confidences": {}}),
            ({"field_confidences": {**scores, "email": True}}, {"field_confidences": {}}),
            ({"min_field_classification_confidence": float("nan")},
             {"min_field_classification_confidence": None}),
            ({"min_field_classification_confidence": "private-value"},
             {"min_field_classification_confidence": None}),
        ):
            with self.subTest(evidence=evidence):
                persist_preflight(self.store, app_id, {**base, **evidence})
                saved = latest_preflight(self.store, app_id)
                self.assertTrue(saved["is_current"])
                self.assertEqual({key: saved[key] for key in (
                    "field_confidences", "min_field_classification_confidence",
                ) if key in saved}, expected)
                if evidence:
                    from services.applications.form_classification_receipts import (
                        _preflight_field_confidence_acceptable,
                    )
                    self.assertFalse(_preflight_field_confidence_acceptable(
                        saved, expected_identities=identities))

    def test_classification_result_and_receipt_enforce_per_field_confidence(self):
        questionnaire = _mock_questionnaire(self.route)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = _rendered_stages()
        identities = _all_stage_identities(observed)
        high_scores = {key: 95.0 for key in identities}
        low_scores = {**high_scores, "email": 79.9}
        missing_score = {key: 95.0 for key in identities if key != "email"}
        extra_score = {**high_scores, "unexpected": 99.0}

        self.assertTrue(has_acceptable_field_classification_confidence(
            high_scores, expected_identities=identities))
        self.assertFalse(has_acceptable_field_classification_confidence(
            low_scores, expected_identities=identities))
        self.assertFalse(has_acceptable_field_classification_confidence(
            missing_score, expected_identities=identities))
        self.assertFalse(has_acceptable_field_classification_confidence(
            extra_score, expected_identities=identities))

        self.assertEqual(
            classification_result(expected, observed, field_confidences=high_scores),
            "PASS",
        )
        self.assertEqual(
            classification_result(expected, observed, field_confidences=low_scores),
            "REVIEW_REQUIRED",
        )
        self.assertEqual(
            classification_result(
                expected, observed, field_confidences=high_scores,
                minimum_field_confidence=96.0,
            ),
            "REVIEW_REQUIRED",
        )

        # Inline classification_confidence on observed stage rows is also enforced.
        inline_low = {
            "status": "PASS",
            "stages": {
                "pre_review": [
                    {**row, "classification_confidence": 50.0 if row["identity"] == "email" else 95.0}
                    for row in observed["stages"]["pre_review"]
                ],
                "confirmation": [
                    {**row, "classification_confidence": 95.0}
                    for row in observed["stages"]["confirmation"]
                ],
            },
        }
        self.assertEqual(classification_result(expected, inline_low), "REVIEW_REQUIRED")
        inline_pass = {
            "status": "PASS",
            "stages": {
                stage: [{**row, "classification_confidence": 95.0} for row in rows]
                for stage, rows in observed["stages"].items()
            },
        }
        self.assertEqual(classification_result(expected, inline_pass), "PASS")

        fingerprint = questionnaire_fingerprint(questionnaire)
        self._persist_preflight(fingerprint, field_confidences=high_scores)
        attempt_id = self._reserve_attempt("s-141b-receipt-gate")

        # Low per-field confidence refuses to mint receipt.
        self.assertFalse(record_form_classification_receipt(
            self.store, application_id=self.application["id"], attempt_id=attempt_id,
            route_id=self.application["route_id"],
            profile_version=self.application["profile_version"],
            document_version=self.application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=True,
            confirmation_form_valid=True,
            expected_analysis=expected, observed_analysis=observed,
            field_confidences=low_scores,
        ))
        with self.store.engine.connect() as connection:
            self.assertEqual(
                list(connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == self.application["id"],
                    m.audit.c.action == ACTION,
                )).scalars()),
                [],
            )

        # Valid per-field confidence mints exact 9-key value-free receipt.
        self.assertTrue(record_form_classification_receipt(
            self.store, application_id=self.application["id"], attempt_id=attempt_id,
            route_id=self.application["route_id"],
            profile_version=self.application["profile_version"],
            document_version=self.application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=True,
            confirmation_form_valid=True,
            expected_analysis=expected, observed_analysis=observed,
            field_confidences=high_scores,
        ))
        with self.store.engine.connect() as connection:
            self.assertTrue(has_current_mock_pass(
                connection, self.store.application(self.application["id"]),
                self.route, attempt_id, minimum_field_confidence=90.0,
            ))
            self.assertFalse(has_current_mock_pass(
                connection, self.store.application(self.application["id"]),
                self.route, attempt_id, minimum_field_confidence=96.0,
            ))

    def test_submission_admission_rejects_low_field_classification_confidence(self):
        questionnaire = _mock_questionnaire(self.route)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = _rendered_stages()
        identities = _all_stage_identities(observed)
        fingerprint = questionnaire_fingerprint(questionnaire)

        self._persist_preflight(
            fingerprint,
            field_confidences={key: 88.0 for key in identities},
            min_field_classification_confidence=88.0,
        )
        attempt_id = self._reserve_attempt("s-141b-admission-gate")
        self.assertTrue(record_form_classification_receipt(
            self.store, application_id=self.application["id"], attempt_id=attempt_id,
            route_id=self.application["route_id"],
            profile_version=self.application["profile_version"],
            document_version=self.application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=True,
            confirmation_form_valid=True,
            expected_analysis=expected, observed_analysis=observed,
            field_confidences={key: 88.0 for key in identities},
        ))

        # Explicit low field_confidences argument is denied.
        decision_explicit = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=80.0),
            active_attempt_id=attempt_id,
            field_confidences={"name": 95.0, "email": 72.0},
        )
        self.assertFalse(decision_explicit.allowed)
        self.assertIn("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD", decision_explicit.reasons)

        # Preflight field confidence below stricter policy threshold is denied.
        decision_stricter = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=92.0),
            active_attempt_id=attempt_id,
        )
        self.assertFalse(decision_stricter.allowed)
        self.assertIn("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD", decision_stricter.reasons)

        # Meeting threshold admits submission.
        decision_ok = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=85.0),
            active_attempt_id=attempt_id,
            field_confidences={key: 88.0 for key in identities},
        )
        self.assertTrue(decision_ok.allowed)

    def test_native_review_accepts_minimum_field_confidence_and_missing_preflight_fails_closed(self):
        with self.store.engine.connect() as connection:
            self.assertFalse(has_current_native_review(
                connection, self.application, self.route, {}, "missing-attempt",
                {"provider": "greenhouse"}, minimum_field_confidence=90.0,
            ))

        attempt_id = self._reserve_attempt("s-141b-missing-preflight")
        # No APPLICATION_QUESTION_PREFLIGHT row persisted -> fails closed.
        decision = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=80.0),
            active_attempt_id=attempt_id,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))

        # Huge int in field_confidences fails closed without OverflowError.
        self.assertFalse(has_acceptable_field_classification_confidence({"email": 10**400}))

    def test_partial_or_unbounded_field_confidence_maps_fail_closed(self):
        # Without expected identities, even a high-scoring map must fail closed.
        self.assertFalse(has_acceptable_field_classification_confidence({"email": 95.0}))
        self.assertFalse(has_acceptable_field_classification_confidence(
            {"email": 95.0}, expected_identities=set(),
        ))
        self.assertFalse(has_acceptable_field_classification_confidence(
            {"email": 95.0}, expected_identities={"email", "name"},
        ))
        self.assertTrue(has_acceptable_field_classification_confidence(
            {"email": 95.0}, expected_identities={"email"},
        ))

        questionnaire = _mock_questionnaire(self.route)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = _rendered_stages()
        identities = _all_stage_identities(observed)
        fingerprint = questionnaire_fingerprint(questionnaire)

        # Preflight carrying a partial high-score map fails closed in receipt and admission.
        self._persist_preflight(fingerprint, field_confidences={"email": 95.0})
        attempt_id = self._reserve_attempt("s-141b-partial-map")
        self.assertTrue(record_form_classification_receipt(
            self.store, application_id=self.application["id"], attempt_id=attempt_id,
            route_id=self.application["route_id"],
            profile_version=self.application["profile_version"],
            document_version=self.application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=True,
            confirmation_form_valid=True,
            expected_analysis=expected, observed_analysis=observed,
            field_confidences={key: 95.0 for key in identities},
        ))
        with self.store.engine.connect() as connection:
            self.assertFalse(has_current_mock_pass(
                connection, self.store.application(self.application["id"]),
                self.route, attempt_id, minimum_field_confidence=80.0,
            ))
        decision_preflight = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=80.0),
            active_attempt_id=attempt_id,
        )
        self.assertFalse(decision_preflight.allowed)
        self.assertIn("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD", decision_preflight.reasons)

        # Complete preflight + partial direct field_confidences map is also rejected.
        self._persist_preflight(
            fingerprint,
            field_confidences={key: 95.0 for key in identities},
            min_field_classification_confidence=95.0,
        )
        decision_direct = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=80.0),
            active_attempt_id=attempt_id,
            field_confidences={"email": 95.0},
        )
        self.assertFalse(decision_direct.allowed)
        self.assertIn("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD", decision_direct.reasons)

        # Complete direct map on the same mock route is admitted.
        decision_ok = authorize_submission(
            self.store, self.application["id"], 95.0,
            policy=Policy(minimum_confidence=80.0),
            active_attempt_id=attempt_id,
            field_confidences={key: 95.0 for key in identities},
        )
        self.assertTrue(decision_ok.allowed)


if __name__ == "__main__":
    unittest.main()
