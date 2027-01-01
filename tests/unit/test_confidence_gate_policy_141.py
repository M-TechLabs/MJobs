"""MJ-REQ-140 (#141): fail-closed confidence-gate evidence policy.

Synthetic offline SQLite inputs only. These tests prove that an unresolved
required question or an unvalidated document refuses submission authorization
at the existing admission and auto-submit fact decision points. No browser,
provider, external submission, or automatic final submission is involved.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.application_automation_modes import (
    set_application_automation_mode,
)
from packages.persistence.store import Store
from services.applications import auto_submit_facts
from services.applications.confidence_gate_policy import (
    DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE,
    document_validation_acceptable,
    field_classification_confidence_acceptable,
    preflight_questions_resolved,
    preflight_sensitive_review_required,
)
from services.applications.submission_admission import authorize_submission
from services.documents.validation import VALIDATOR
from tests.integration.mock_admission_review_fixture import (
    prepare_mock_admission_review,
)
from tests.integration.test_source_policy_gate_consumers_126 import (
    _RealAdmissionFixture,
)
from tests.integration.test_spine import PROFILE

EVALUATED_AT = "2026-12-28T12:00:00+00:00"


class ConfidenceGatePolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-confidence-policy-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'confidence.db').as_posix()}"
        )
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_id = "confidence-policy-profile"
        self.profile_version = self.store.save_profile({
            **PROFILE,
            "id": self.profile_id,
            "email": f"{self.profile_id}@example.test",
        })
        self.company_id = "confidence-policy-company"
        self.application_id = "confidence-policy-application"
        self.route_id = "confidence-policy-route"
        self._seed_application()
        self.attempt_id = prepare_mock_admission_review(
            self.store, self.application_id, request_id="confidence-policy",
        )
        self.policy = Policy(
            minimum_match=0,
            minimum_confidence=80,
            hourly_limit=100,
            daily_limit=100,
            company_limit=100,
            max_application_routes_per_canonical_job=100,
        )

    def _seed_application(self):
        job_id = "confidence-policy-job"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=self.company_id,
                name="Fictional Confidence Company",
                domain="confidence.example.test",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id,
                company_id=self.company_id,
                requisition="confidence",
                title="Fictional Confidence Role",
                description="Synthetic confidence gate fixture.",
                skills=[],
                location="Fixture",
                remote_type="REMOTE",
                attributes={"status": "OPEN"},
            ))
            connection.execute(m.routes.insert().values(
                id=self.route_id,
                job_id=job_id,
                company_id=self.company_id,
                provider="mock-ats",
                tenant="example",
                requisition="confidence",
                url="http://127.0.0.1:9/ats/apply/confidence",
            ))
            connection.execute(m.matches.insert().values(
                id="confidence-policy-match",
                job_id=job_id,
                profile_id=self.profile_id,
                profile_version=self.profile_version,
                score=100,
                missing=[],
                components={},
            ))
            connection.execute(m.applications.insert().values(
                id=self.application_id,
                job_id=job_id,
                route_id=self.route_id,
                profile_id=self.profile_id,
                profile_version=self.profile_version,
                state="READY_TO_SUBMIT",
                target="MOCK",
                fact_ids=[],
                trace=[],
                document_version=1,
                confirmation=None,
                created_at=EVALUATED_AT,
            ))
            for kind in ("resume", "cover-letter"):
                connection.execute(m.documents.insert().values(
                    id=f"confidence-policy-document-{kind}",
                    application_id=self.application_id,
                    kind=kind,
                    version=1,
                    profile_version=self.profile_version,
                    files={},
                    fact_ids=[],
                    sha256={"txt": ("a" if kind == "resume" else "b") * 64},
                    template="fixture",
                    created_at=EVALUATED_AT,
                ))
            documents = [dict(row) for row in connection.execute(
                select(m.documents).where(
                    m.documents.c.application_id == self.application_id,
                    m.documents.c.version == 1,
                ).order_by(m.documents.c.id)
            ).mappings()]
            connection.execute(m.audit.insert().values(
                id="confidence-policy-document-validation",
                entity_id=self.application_id,
                action="DOCUMENTS_VALIDATED",
                timestamp=EVALUATED_AT,
                payload={
                    "validator": VALIDATOR,
                    "profile_version": self.profile_version,
                    "documents": [{
                        "id": document["id"],
                        "fact_ids": document["fact_ids"],
                        "sha256": document["sha256"],
                        "claim_validation": (
                            document.get("generation_context") or {}
                        ).get("claim_validation"),
                    } for document in documents],
                },
            ))

    def _latest_audit(self, action):
        with self.store.engine.connect() as connection:
            row = connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == action,
                ).order_by(
                    m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
                ).limit(1)
            ).mappings().one()
        return dict(row)

    def _rewrite_audit(self, row, payload):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == row["id"],
            ).values(payload=payload))

    def _admit(self):
        return authorize_submission(
            self.store, self.application_id, 100,
            policy=self.policy, active_attempt_id=self.attempt_id,
        )

    def _assert_no_submission_claim(self, decision):
        self.assertFalse(decision.allowed)
        self.assertEqual(
            self.store.application(self.application_id)["state"],
            "READY_TO_SUBMIT",
        )
        with self.store.engine.connect() as connection:
            audit_count = connection.execute(
                select(func.count()).select_from(m.audit).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action.in_(
                        ["SUBMITTING", "APPLICATION_SUBMITTED"],
                    ),
                )
            ).scalar_one()
        self.assertEqual(audit_count, 0)

    def _canonical_mock_questionnaire(self):
        return {
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "confidence",
            "revision": 1,
            "questions": [
                {"id": "name", "label": "Name", "required": True,
                 "requirements": {"profile_paths": ["name"]}},
                {"id": "email", "label": "Email", "required": True,
                 "requirements": {"profile_paths": ["email"]}},
                {"id": "resume", "label": "Resume", "required": True,
                 "requirements": {"document_kinds": ["resume"]}},
                {"id": "cover-letter", "label": "Cover letter", "required": True,
                 "requirements": {"document_kinds": ["cover-letter"]}},
                {"id": "country", "label": "Country", "required": True,
                 "requirements": {"answer_ids": ["country"]}},
                {"id": "remote", "label": "Remote role", "required": True,
                 "requirements": {"answer_ids": ["remote"]}},
                {"id": "fixture_question", "label": "Approved fixture answer",
                 "required": True, "requirements": {"answer_ids": ["fixture_question"]}},
                {"id": "application-id", "label": "Application ID", "required": True,
                 "requirements": {"application_context": ["application_id"]}},
                {"id": "optional_note", "label": "Optional note", "required": False,
                 "requirements": {"answer_ids": ["optional_note"]}},
                {"id": "region", "label": "State or province", "required": False,
                 "requirements": {"answer_ids": ["state"]},
                 "condition": {"question_id": "country", "equals": "United States"}},
            ],
        }

    def _mock_route(self):
        return {
            "id": self.route_id,
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "confidence",
            "url": "http://127.0.0.1:9/ats/apply/confidence",
        }

    def _run_ordinary_preflight(self):
        from services.applications import mock_adapter
        from tests.answer_review_fixtures import record_mock_slot_reviews

        questionnaire = self._canonical_mock_questionnaire()
        route = self._mock_route()
        record_mock_slot_reviews(
            self.store, self.application_id, "http://127.0.0.1:9",
            route=route, questionnaire=questionnaire,
        )

        class Response:
            status_code = 200

            def json(self):
                return questionnaire

        class Client:
            origin = "http://127.0.0.1:9"

            def allowed(self, url):
                return True

            def get(self, url):
                return Response()

        application = self.store.application(self.application_id)
        profile = self.store.profile(self.profile_id)
        return mock_adapter._preflight(
            self.store, application, route, profile,
            {"resume", "cover-letter"}, Client(),
        )

    def test_current_valid_fixture_admission_remains_available(self):
        decision = self._admit()
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(
            self.store.application(self.application_id)["state"],
            "SUBMITTING",
        )

    def test_ordinary_mock_preflight_produces_per_field_confidence(self):
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
        )
        from services.applications.preflight import latest_preflight

        result = self._run_ordinary_preflight()

        self.assertEqual(result["result"], "PASS", result.get("reason"))
        scores = result.get("field_confidences")
        self.assertIsInstance(scores, dict)
        self.assertEqual(set(scores), set(_MOCK_STAGE_IDENTITIES))
        self.assertTrue(all(score >= 80 for score in scores.values()))
        self.assertEqual(
            result.get("min_field_classification_confidence"),
            min(scores.values()),
        )
        stored = latest_preflight(self.store, self.application_id)
        self.assertEqual(stored.get("field_confidences"), scores)
        self.assertEqual(
            stored.get("min_field_classification_confidence"),
            min(scores.values()),
        )
        self.assertTrue(preflight_questions_resolved(stored))
        strict_policy = Policy(
            minimum_match=0,
            minimum_confidence=96,
            hourly_limit=100,
            daily_limit=100,
            company_limit=100,
            max_application_routes_per_canonical_job=100,
        )
        decision = authorize_submission(
            self.store, self.application_id, 100,
            policy=strict_policy, active_attempt_id=self.attempt_id,
        )
        self.assertFalse(decision.allowed)
        self.assertIn(
            "FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD",
            decision.reasons,
        )
        self.assertEqual(
            self.store.application(self.application_id)["state"],
            "READY_TO_SUBMIT",
        )

    def test_low_confidence_cannot_be_persisted_with_pass(self):
        from services.applications.preflight import latest_preflight, persist_preflight

        result = self._run_ordinary_preflight()
        self.assertEqual(result["result"], "PASS", result.get("reason"))
        result["min_field_classification_confidence"] = 79.0
        result["field_confidences"] = {
            key: 79.0 for key in result["field_confidences"]
        }

        persist_preflight(self.store, self.application_id, result)

        stored = latest_preflight(self.store, self.application_id)
        self.assertEqual(stored["result"], "UNKNOWN")
        self.assertEqual(stored["reason"], "INVALID_PREFLIGHT_EVIDENCE")

    def test_ordinary_mock_field_confidences_fail_closed_on_weak_metadata(self):
        from services.applications.form_analysis import analyze_questionnaire
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
            ordinary_mock_field_confidences,
        )

        questionnaire = self._canonical_mock_questionnaire()
        analysis = analyze_questionnaire(questionnaire)
        scores = ordinary_mock_field_confidences(questionnaire, analysis)
        self.assertEqual(set(scores), set(_MOCK_STAGE_IDENTITIES))
        self.assertGreaterEqual(min(scores.values()), 80.0)
        self.assertIsNone(ordinary_mock_field_confidences(
            questionnaire, {"status": "UNKNOWN", "fields": []},
        ))
        self.assertIsNone(ordinary_mock_field_confidences(
            {**questionnaire, "template_version": "native-form-v1",
             "contract_sha256": "a" * 64, "owned_native": {}},
            analysis,
        ))

        weak = copy.deepcopy(analysis)
        for field in weak["fields"]:
            if field.get("id") == "name":
                field.update({
                    "labels": [], "name": None, "id": None, "aria_label": None,
                    "placeholder": None, "input_type": None,
                    "nearby_text": "Name", "semantic_field_id": None,
                })
        weak_scores = ordinary_mock_field_confidences(questionnaire, weak)
        self.assertIsNotNone(weak_scores)
        self.assertLess(weak_scores["name"], 80.0)

        ambiguous = copy.deepcopy(analysis)
        ambiguous["fields"][0]["ambiguous"] = True
        self.assertIsNone(ordinary_mock_field_confidences(
            questionnaire, ambiguous,
        ))

    def test_bound_reviewed_answer_ids_remain_valid_with_confidence_evidence(self):
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
        )

        payload = copy.deepcopy(
            self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")["payload"]
        )
        bound_ids = {
            "country": "ui-country-answer-1",
            "remote": "ui-remote-answer-2",
            "fixture_question": "ui-fixture-answer-3",
        }
        for row in payload["mappings"]:
            if row.get("question_id") in bound_ids:
                row["answer_ids"] = [bound_ids[row["question_id"]]]
        payload["field_confidences"] = {
            identity: 95.0 for identity in _MOCK_STAGE_IDENTITIES
        }
        payload["min_field_classification_confidence"] = 95.0
        self.assertTrue(preflight_questions_resolved(payload))

        legacy = copy.deepcopy(payload)
        legacy.pop("field_confidences")
        legacy.pop("min_field_classification_confidence")
        self.assertTrue(preflight_questions_resolved(legacy))

        redirected = copy.deepcopy(payload)
        next(
            row for row in redirected["mappings"]
            if row.get("question_id") == "country"
        )["answer_ids"] = ["remote"]
        self.assertFalse(preflight_questions_resolved(redirected))

    def test_document_validation_requires_recognized_validator(self):
        row = self._latest_audit("DOCUMENTS_VALIDATED")
        for validator in (None, "UNRECOGNIZED_VALIDATOR"):
            payload = copy.deepcopy(row["payload"])
            if validator is None:
                payload.pop("validator", None)
            else:
                payload["validator"] = validator
            with self.subTest(validator=validator):
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)

    def test_document_validation_rejects_extra_unbound_evidence_keys(self):
        row = self._latest_audit("DOCUMENTS_VALIDATED")
        payload = copy.deepcopy(row["payload"])
        payload["validator"] = VALIDATOR
        payload["unbound"] = True
        self._rewrite_audit(row, payload)
        decision = self._admit()
        self._assert_no_submission_claim(decision)
        self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)

    def test_pass_preflight_with_unresolved_reason_refuses_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        self.assertEqual(payload["result"], "PASS")
        payload["reason"] = "UNMAPPED_REQUIRED_QUESTION"
        self._rewrite_audit(row, payload)
        decision = self._admit()
        self._assert_no_submission_claim(decision)
        self.assertEqual(
            decision.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
        )

    def test_pass_preflight_answer_review_unresolved_reason_refuses_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        self.assertEqual(payload["result"], "PASS")
        payload["answer_review"] = [{
            "question_id": "sensitive",
            "fingerprint": "a" * 64,
            "reason": "SENSITIVE_QUESTION",
            "review_required": False,
        }]
        self._rewrite_audit(row, payload)
        decision = self._admit()
        self._assert_no_submission_claim(decision)
        self.assertEqual(
            decision.reasons, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
        )

    def test_pass_preflight_malformed_answer_review_refuses_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        for answer_review in (
            [{
                "question_id": "name",
                "fingerprint": "b" * 64,
                "reason": None,
                "review_required": False,
                "unexpected": True,
            }],
            "not-a-list",
        ):
            payload = copy.deepcopy(row["payload"])
            self.assertEqual(payload["result"], "PASS")
            payload["answer_review"] = answer_review
            with self.subTest(answer_review=answer_review):
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)

    def test_stale_attempt_changed_confidence_threshold_refuses_admission(self):
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
        )

        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        initial = copy.deepcopy(row["payload"])
        initial["min_field_classification_confidence"] = 95.0
        initial["field_confidences"] = {
            identity: 95.0 for identity in _MOCK_STAGE_IDENTITIES
        }
        first_policy = Policy(
            minimum_match=0, minimum_confidence=96, hourly_limit=100,
            daily_limit=100, company_limit=100,
            max_application_routes_per_canonical_job=100,
        )
        for changed_minimum in (85.0, 100.0):
            with self.subTest(changed_minimum=changed_minimum):
                self._rewrite_audit(row, copy.deepcopy(initial))
                first = authorize_submission(
                    self.store, self.application_id, 100,
                    policy=first_policy, active_attempt_id=self.attempt_id,
                )
                self._assert_no_submission_claim(first)
                self.assertIn(
                    "FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD",
                    first.reasons,
                )

                changed = copy.deepcopy(initial)
                changed["min_field_classification_confidence"] = changed_minimum
                self._rewrite_audit(row, changed)
                retry = authorize_submission(
                    self.store, self.application_id, 100,
                    policy=self.policy, active_attempt_id=self.attempt_id,
                )
                self._assert_no_submission_claim(retry)
                self.assertIn(
                    "APPLICATION_FORM_CLASSIFICATION_REQUIRED", retry.reasons,
                )

    def test_stale_attempt_changed_or_removed_admitted_field_refuses_admission(self):
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
        )

        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        initial = copy.deepcopy(row["payload"])
        initial["min_field_classification_confidence"] = 95.0
        initial["field_confidences"] = {
            identity: 95.0 for identity in _MOCK_STAGE_IDENTITIES
        }
        original_mappings = copy.deepcopy(initial["mappings"])
        first_policy = Policy(
            minimum_match=0, minimum_confidence=96, hourly_limit=100,
            daily_limit=100, company_limit=100,
            max_application_routes_per_canonical_job=100,
        )

        def remove_question(payload, question_id):
            payload["mappings"] = [
                mapping for mapping in payload["mappings"]
                if mapping.get("question_id") != question_id
            ]

        def rename_field(confidences, old, new):
            confidences[new] = confidences.pop(old)

        def change_requirements(payload, question_id, **changes):
            for mapping in payload["mappings"]:
                if mapping.get("question_id") == question_id:
                    mapping.update(copy.deepcopy(changes))

        def relabel(payload, question_id, label):
            for mapping in payload["mappings"]:
                if mapping.get("question_id") == question_id:
                    mapping["question"] = label

        def add_metadata(payload, **values):
            for mapping in payload["mappings"]:
                mapping.update(copy.deepcopy(values))

        cases = (
            ("remove-mapping-email",
             lambda payload: remove_question(payload, "email")),
            ("remove-mapping-optional-note",
             lambda payload: remove_question(payload, "optional_note")),
            ("remove-all-mappings",
             lambda payload: payload.update({"mappings": []})),
            ("rename-mapping-email",
             lambda payload: payload.update({"mappings": [{
                 **mapping,
                 "question_id": (
                     "renamed_email_field"
                     if mapping.get("question_id") == "email"
                     else mapping["question_id"]
                 ),
             } for mapping in payload["mappings"]]})),
            ("add-unknown-mapping",
             lambda payload: payload.update({"mappings": [
                 *payload["mappings"],
                 {**original_mappings[0], "question_id": "extra_field"},
             ]})),
            ("remove-field-confidence-email",
             lambda payload: payload["field_confidences"].pop("email")),
            ("rename-field-confidence-email",
             lambda payload: rename_field(
                 payload["field_confidences"], "email", "email_old",
             )),
            ("optional-note-target-changed",
             lambda payload: change_requirements(
                 payload, "optional_note", answer_ids=["remote"],
             )),
            ("optional-note-extra-target",
             lambda payload: change_requirements(
                 payload, "optional_note",
                 answer_ids=["optional_note", "remote"],
             )),
            ("region-target-changed",
             lambda payload: change_requirements(
                 payload, "region", answer_ids=["country"],
             )),
            ("region-extra-target",
             lambda payload: change_requirements(
                 payload, "region", profile_paths=["name"],
             )),
            ("required-email-target-changed",
             lambda payload: change_requirements(
                 payload, "email", profile_paths=["name"],
             )),
            ("required-application-id-target-removed",
             lambda payload: change_requirements(
                 payload, "application-id", application_context=[],
             )),
            ("optional-note-unknown-target-key",
             lambda payload: change_requirements(
                 payload, "optional_note", target_identity="remote",
             )),
            ("relabel-email-old-revision",
             lambda payload: relabel(payload, "email", "Email address")),
            ("relabel-optional-note-old-revision",
             lambda payload: relabel(payload, "optional_note", "Old note label")),
            ("swap-mapping-labels",
             lambda payload: (
                 relabel(payload, "name", "Email"),
                 relabel(payload, "email", "Name"),
             )),
            ("reverse-mapping-order",
             lambda payload: payload.update({
                 "mappings": list(reversed(payload["mappings"])),
             })),
            ("swap-two-mapping-rows",
             lambda payload: payload.update({
                 "mappings": [
                     payload["mappings"][1],
                     payload["mappings"][0],
                     *payload["mappings"][2:],
                 ],
             })),
            ("partial-metadata-revision-key",
             lambda payload: payload["mappings"][0].update({
                 "metadata_revision": 2,
             })),
            ("metadata-revision-newer",
             lambda payload: add_metadata(
                 payload, metadata_provider="mock-ats",
                 metadata_tenant="example", metadata_requisition="confidence",
                 metadata_revision=2,
             )),
            ("metadata-revision-older-zero",
             lambda payload: add_metadata(
                 payload, metadata_provider="mock-ats",
                 metadata_tenant="example", metadata_requisition="confidence",
                 metadata_revision=0,
             )),
            ("wrong-metadata-tenant",
             lambda payload: add_metadata(
                 payload, metadata_provider="mock-ats",
                 metadata_tenant="other", metadata_requisition="confidence",
                 metadata_revision=1,
             )),
            ("wrong-field-id",
             lambda payload: payload["mappings"][0].update({
                 "field_id": "other_field",
             })),
        )
        for label, mutate in cases:
            with self.subTest(case=label):
                self._rewrite_audit(row, copy.deepcopy(initial))
                first = authorize_submission(
                    self.store, self.application_id, 100,
                    policy=first_policy, active_attempt_id=self.attempt_id,
                )
                self._assert_no_submission_claim(first)

                changed = copy.deepcopy(initial)
                mutate(changed)
                self._rewrite_audit(row, changed)
                retry = authorize_submission(
                    self.store, self.application_id, 100,
                    policy=self.policy, active_attempt_id=self.attempt_id,
                )
                self._assert_no_submission_claim(retry)

    def test_valid_mapping_revision_metadata_remains_admitted(self):
        from services.applications.form_classification_receipts import (
            _MOCK_STAGE_IDENTITIES,
        )

        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        payload["min_field_classification_confidence"] = 95.0
        payload["field_confidences"] = {
            identity: 95.0 for identity in _MOCK_STAGE_IDENTITIES
        }
        for mapping in payload["mappings"]:
            mapping.update({
                "metadata_provider": "mock-ats",
                "metadata_tenant": "example",
                "metadata_requisition": "confidence",
                "metadata_revision": 1,
            })
        self._rewrite_audit(row, payload)

        decision = self._admit()

        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(
            self.store.application(self.application_id)["state"], "SUBMITTING",
        )

    def test_malformed_persisted_preflight_mappings_refuse_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        original = copy.deepcopy(row["payload"])
        self.assertEqual(original["result"], "PASS")
        valid_mapping = original["mappings"][0]
        for mappings in (
            "not-a-list",
            [{"question": "Missing identity"}],
            [{**valid_mapping, "question_id": "bad identity"}],
            [{"question_id": "name", "question": ""}],
            [valid_mapping, valid_mapping],
        ):
            payload = copy.deepcopy(original)
            payload["mappings"] = mappings
            with self.subTest(mappings=mappings):
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertEqual(
                    decision.reasons,
                    ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
                )

    def test_malformed_persisted_preflight_mappings_refuse_real_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        payload["mappings"] = "not-a-list"
        self._rewrite_audit(row, payload)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        decision = authorize_submission(
            self.store, self.application_id, 100, policy=self.policy,
        )
        self._assert_no_submission_claim(decision)
        self.assertIn("SENSITIVE_REVIEW_REQUIRED", decision.reasons)

    def test_changed_required_document_selection_refuses_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        original = copy.deepcopy(row["payload"])

        def mapping(payload, question_id):
            return next(
                item for item in payload["mappings"]
                if item.get("question_id") == question_id
            )

        def set_document_kinds(payload, question_id, kinds):
            mapping(payload, question_id)["document_kinds"] = copy.deepcopy(kinds)

        def remove_document_kinds(payload, question_id):
            mapping(payload, question_id).pop("document_kinds")

        def remove_mapping(payload, question_id):
            payload["mappings"] = [
                item for item in payload["mappings"]
                if item.get("question_id") != question_id
            ]

        cases = (
            ("resume-empty", lambda payload: set_document_kinds(
                payload, "resume", [])),
            ("resume-wrong", lambda payload: set_document_kinds(
                payload, "resume", ["cover-letter"])),
            ("cover-empty", lambda payload: set_document_kinds(
                payload, "cover-letter", [])),
            ("cover-wrong", lambda payload: set_document_kinds(
                payload, "cover-letter", ["resume"])),
            ("cover-both", lambda payload: set_document_kinds(
                payload, "cover-letter", ["resume", "cover-letter"])),
            ("cover-key-removed", lambda payload: remove_document_kinds(
                payload, "cover-letter")),
            ("resume-key-removed", lambda payload: remove_document_kinds(
                payload, "resume")),
            ("swapped-kinds", lambda payload: (
                set_document_kinds(payload, "resume", ["cover-letter"]),
                set_document_kinds(payload, "cover-letter", ["resume"]),
            )),
            ("cover-row-removed", lambda payload: remove_mapping(
                payload, "cover-letter")),
            ("both-document-rows-removed", lambda payload: payload.update({
                "mappings": [
                    item for item in payload["mappings"]
                    if item.get("question_id") not in {
                        "resume", "cover-letter",
                    }
                ],
            })),
            ("other-row-gains-document-kind", lambda payload: set_document_kinds(
                payload, "optional_note", ["resume"])),
            ("extra-row-gains-document-kind", lambda payload: payload[
                "mappings"
            ].append({
                "question_id": "extra_document",
                "question": "Extra document",
                "fact_ids": [],
                "answer_ids": [],
                "profile_paths": [],
                "document_kinds": ["cover-letter"],
                "application_context": [],
            })),
            ("malformed-document-kinds", lambda payload: mapping(
                payload, "cover-letter").update({
                    "document_kinds": "cover-letter",
                })),
            ("duplicate-document-kinds", lambda payload: mapping(
                payload, "cover-letter").update({
                    "document_kinds": ["cover-letter", "cover-letter"],
                })),
            ("unknown-document-kind", lambda payload: mapping(
                payload, "resume").update({
                    "document_kinds": ["other"],
                })),
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                payload = copy.deepcopy(original)
                mutate(payload)
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertEqual(
                    decision.reasons,
                    ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
                )
        self._rewrite_audit(row, original)

    def test_changed_required_document_selection_refuses_real_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        for item in payload["mappings"]:
            if item.get("question_id") == "cover-letter":
                item["document_kinds"] = ["resume"]
        self._rewrite_audit(row, payload)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        decision = authorize_submission(
            self.store, self.application_id, 100, policy=self.policy,
        )
        self._assert_no_submission_claim(decision)
        self.assertIn("SENSITIVE_REVIEW_REQUIRED", decision.reasons)

    def test_changed_individual_mapping_rows_refuse_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        original = copy.deepcopy(row["payload"])

        def mapping(payload, question_id):
            return next(
                item for item in payload["mappings"]
                if item.get("question_id") == question_id
            )

        def add_complete_metadata(payload):
            for item in payload["mappings"]:
                item.update({
                    "metadata_provider": payload.get("provider"),
                    "metadata_tenant": payload.get("tenant"),
                    "metadata_requisition": payload.get("requisition"),
                    "metadata_revision": 1,
                })

        def remove_row(payload, question_id):
            payload["mappings"] = [
                item for item in payload["mappings"]
                if item.get("question_id") != question_id
            ]

        cases = (
            ("email-target", lambda payload: mapping(
                payload, "email").update(profile_paths=["name"])),
            ("optional-note-target", lambda payload: mapping(
                payload, "optional_note").update(answer_ids=["remote"])),
            ("application-context-removed", lambda payload: mapping(
                payload, "application-id").update(application_context=[])),
            ("email-relabelled", lambda payload: mapping(
                payload, "email").update(question="Email address")),
            ("optional-row-removed", lambda payload: remove_row(
                payload, "optional_note")),
            ("mapping-order-reversed", lambda payload: payload.update({
                "mappings": list(reversed(payload["mappings"])),
            })),
            ("email-requirement-key-removed", lambda payload: mapping(
                payload, "email").pop("profile_paths")),
            ("email-unknown-key", lambda payload: mapping(
                payload, "email").update({"unexpected": True})),
            ("email-field-id-mismatch", lambda payload: mapping(
                payload, "email").update({"field_id": "other-email"})),
            ("mapping-identity-renamed", lambda payload: mapping(
                payload, "email").update({"question_id": "email-old"})),
            ("metadata-revision-changed", lambda payload: (
                add_complete_metadata(payload),
                mapping(payload, "email").update({"metadata_revision": 2}),
            )),
            ("metadata-partial", lambda payload: (
                add_complete_metadata(payload),
                mapping(payload, "email").pop("metadata_tenant"),
            )),
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                payload = copy.deepcopy(original)
                mutate(payload)
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertEqual(
                    decision.reasons,
                    ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
                )
        self._rewrite_audit(row, original)

    def test_superseded_extra_mapping_row_refuses_admission(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        original = copy.deepcopy(row["payload"])

        def with_extra(**overrides):
            payload = copy.deepcopy(original)
            for item in payload["mappings"]:
                item.update({
                    "metadata_provider": payload.get("provider"),
                    "metadata_tenant": payload.get("tenant"),
                    "metadata_requisition": payload.get("requisition"),
                    "metadata_revision": 1,
                })
            extra = {
                "question_id": "optional-details",
                "question": "Optional details",
                "fact_ids": [],
                "answer_ids": [],
                "profile_paths": [],
                "document_kinds": [],
                "application_context": [],
                "metadata_provider": payload.get("provider"),
                "metadata_tenant": payload.get("tenant"),
                "metadata_requisition": payload.get("requisition"),
                "metadata_revision": 1,
            }
            extra.update(overrides)
            payload["mappings"].append(extra)
            return payload

        cases = (
            ("unknown-key", with_extra(unexpected=True)),
            ("malformed-answer-ids", with_extra(answer_ids="fixture_question")),
            ("metadata-revision", with_extra(metadata_revision=2)),
            ("partial-metadata", {k: v for k, v in with_extra().items()}),
            ("field-id-mismatch", with_extra(field_id="other-detail")),
            ("canonical-label-wrong-target", with_extra(
                question="Email", profile_paths=["name"],
            )),
            ("canonical-label-without-metadata", {
                **copy.deepcopy(original),
                "mappings": [
                    *copy.deepcopy(original["mappings"]),
                    {
                        "question_id": "duplicate-name",
                        "question": "Name",
                        "fact_ids": [],
                        "answer_ids": [],
                        "profile_paths": [],
                        "document_kinds": [],
                        "application_context": [],
                    },
                ],
            }),
            ("duplicate-canonical-id", {
                **copy.deepcopy(original),
                "mappings": [
                    *copy.deepcopy(original["mappings"]),
                    {
                        **copy.deepcopy(original["mappings"][2]),
                        "question": "Duplicate attachment",
                    },
                ],
            }),
            ("extra-document-requirement", with_extra(
                document_kinds=["resume"],
            )),
            ("malformed-profile-path", with_extra(profile_paths=["bad path!"])),
            ("malformed-application-context", with_extra(
                application_context=["other"],
            )),
        )
        partial = with_extra()
        partial["mappings"][-1].pop("metadata_tenant")
        cases = tuple(
            (label, partial if label == "partial-metadata" else payload)
            for label, payload in cases
        )
        for label, payload in cases:
            with self.subTest(label=label):
                self._rewrite_audit(row, payload)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertEqual(
                    decision.reasons,
                    ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
                )
        self._rewrite_audit(row, original)

    def test_eligible_extra_mapping_rows_remain_admitted(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        for item in payload["mappings"]:
            item.update({
                "metadata_provider": payload.get("provider"),
                "metadata_tenant": payload.get("tenant"),
                "metadata_requisition": payload.get("requisition"),
                "metadata_revision": 1,
            })
        payload["mappings"].extend([{
            "question_id": "optional-details",
            "question": "Optional details",
            "fact_ids": [],
            "answer_ids": [],
            "profile_paths": ["name"],
            "document_kinds": [],
            "application_context": [],
            "metadata_provider": payload.get("provider"),
            "metadata_tenant": payload.get("tenant"),
            "metadata_requisition": payload.get("requisition"),
            "metadata_revision": 1,
        }, {
            "question_id": "supporting-documents",
            "question": "Supporting documents",
            "fact_ids": [],
            "answer_ids": [],
            "profile_paths": [],
            "document_kinds": [],
            "application_context": [],
            "metadata_provider": payload.get("provider"),
            "metadata_tenant": payload.get("tenant"),
            "metadata_requisition": payload.get("requisition"),
            "metadata_revision": 1,
        }])
        self._rewrite_audit(row, payload)
        decision = self._admit()
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(
            self.store.application(self.application_id)["state"], "SUBMITTING",
        )

    def test_refreshed_dynamic_metadata_with_old_approval_refuses_admission(self):
        import hashlib
        import json as json_module

        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        original = copy.deepcopy(row["payload"])
        payload = copy.deepcopy(original)
        for item in payload["mappings"]:
            item.update({
                "metadata_provider": payload.get("provider"),
                "metadata_tenant": payload.get("tenant"),
                "metadata_requisition": payload.get("requisition"),
                "metadata_revision": 1,
            })
        payload["mappings"].append({
            "question_id": "optional-details",
            "question": "Optional details",
            "fact_ids": [],
            "answer_ids": [],
            "profile_paths": [],
            "document_kinds": [],
            "application_context": [],
            "metadata_provider": payload.get("provider"),
            "metadata_tenant": payload.get("tenant"),
            "metadata_requisition": payload.get("requisition"),
            "metadata_revision": 1,
        })
        optional_ids = {"optional_note", "region", "optional-details"}
        dynamic_fields = []
        for item in payload["mappings"]:
            required = item["question_id"] not in optional_ids
            sections = (
                ["details"] if item["question_id"] == "optional-details" else []
            )
            dynamic_fields.append({
                "field_id": item["question_id"],
                "question_id": item["question_id"],
                "label": item["question"],
                "required": required,
                "optional": not required,
                "type": "text",
                "type_explicit": True,
                "visible": True,
                "conditional": False,
                "depends_on": None,
                "options": [],
                "repeatable": False,
                "optional_sections": sections,
                "supported": True,
                "sensitivity": "STANDARD",
                "ambiguous": False,
                "manual_review_required": False,
            })
        payload["dynamic_fields"] = copy.deepcopy(dynamic_fields)
        payload["dynamic_fields_fingerprint"] = payload.get("metadata_fingerprint")
        payload["optional_sections"] = [{
            "id": "details", "field_ids": ["optional-details"],
        }]
        payload["dynamic_form_metadata"] = {
            "schema_version": 1,
            "fingerprint": payload.get("metadata_fingerprint"),
            "scope": {
                "provider": payload.get("provider"),
                "tenant": payload.get("tenant"),
                "requisition": payload.get("requisition"),
                "revision": 1,
            },
            "fields": copy.deepcopy(dynamic_fields),
            "optional_sections": [{
                "section_id": "details", "field_ids": ["optional-details"],
            }],
            "repeatable_groups": [],
            "dependent_choices": [],
        }
        payload["answer_review"] = [{
            "question_id": "optional-details",
            "fingerprint": "a" * 64,
            "reason": None,
            "review_required": False,
        }]

        def sign(candidate):
            snapshot = candidate["dynamic_form_metadata"]
            snapshot.pop("snapshot_fingerprint", None)
            snapshot["snapshot_fingerprint"] = hashlib.sha256(
                json_module.dumps(
                    snapshot, sort_keys=True, ensure_ascii=False,
                    separators=(",", ":"), allow_nan=False,
                ).encode("utf-8"),
            ).hexdigest()

        sign(payload)
        candidates = []

        required_refresh = copy.deepcopy(payload)
        for fields in (
            required_refresh["dynamic_fields"],
            required_refresh["dynamic_form_metadata"]["fields"],
        ):
            fields[-1].update({"required": True, "optional": False})
        sign(required_refresh)
        candidates.append(("required-boundary-refresh", required_refresh))

        fingerprint_refresh = copy.deepcopy(payload)
        fingerprint_refresh["dynamic_fields_fingerprint"] = "f" * 64
        fingerprint_refresh["dynamic_form_metadata"]["fingerprint"] = "f" * 64
        sign(fingerprint_refresh)
        candidates.append(("metadata-fingerprint-refresh", fingerprint_refresh))

        stale_sections = copy.deepcopy(payload)
        stale_sections["optional_sections"] = []
        candidates.append(("withdrawn-preflight-projection", stale_sections))

        withdrawn_fields = copy.deepcopy(payload)
        for fields in (
            withdrawn_fields["dynamic_fields"],
            withdrawn_fields["dynamic_form_metadata"]["fields"],
        ):
            fields[-1]["optional_sections"] = []
        sign(withdrawn_fields)
        candidates.append(("withdrawn-field-sections", withdrawn_fields))

        withdrawn_metadata_projection = copy.deepcopy(payload)
        withdrawn_metadata_projection["dynamic_form_metadata"][
            "optional_sections"
        ] = []
        sign(withdrawn_metadata_projection)
        candidates.append((
            "withdrawn-metadata-projection",
            withdrawn_metadata_projection,
        ))

        withdrawn_current_metadata = copy.deepcopy(payload)
        for fields in (
            withdrawn_current_metadata["dynamic_fields"],
            withdrawn_current_metadata["dynamic_form_metadata"]["fields"],
        ):
            fields[-1]["optional_sections"] = []
        withdrawn_current_metadata["dynamic_form_metadata"][
            "optional_sections"
        ] = []
        sign(withdrawn_current_metadata)
        candidates.append((
            "withdrawn-metadata-against-old-projection",
            withdrawn_current_metadata,
        ))

        missing_projection = copy.deepcopy(payload)
        missing_projection.pop("optional_sections")
        candidates.append(("missing-projection", missing_projection))

        withdrawn_old_approval_reference = copy.deepcopy(payload)
        withdrawn_old_approval_reference["mappings"].pop()
        for fields in (
            withdrawn_old_approval_reference["dynamic_fields"],
            withdrawn_old_approval_reference["dynamic_form_metadata"]["fields"],
        ):
            fields.pop()
        withdrawn_old_approval_reference["optional_sections"] = []
        withdrawn_old_approval_reference["dynamic_form_metadata"][
            "optional_sections"
        ] = []
        sign(withdrawn_old_approval_reference)
        candidates.append((
            "old-approval-reference-after-withdrawal",
            withdrawn_old_approval_reference,
        ))

        redacted_current_label = copy.deepcopy(payload)
        for fields in (
            redacted_current_label["dynamic_fields"],
            redacted_current_label["dynamic_form_metadata"]["fields"],
        ):
            fields[-1]["label"] = (
                "Sensitive or ambiguous question requires manual review"
            )
        sign(redacted_current_label)
        candidates.append(("redacted-current-label", redacted_current_label))

        unsiged_refresh = copy.deepcopy(payload)
        for fields in (
            unsiged_refresh["dynamic_fields"],
            unsiged_refresh["dynamic_form_metadata"]["fields"],
        ):
            fields[-1]["label"] = "Refreshed label"
        candidates.append(("refreshed-with-stale-digest", unsiged_refresh))

        approval_fingerprint_changed = copy.deepcopy(payload)
        approval_fingerprint_changed["metadata_fingerprint"] = "f" * 64
        candidates.append((
            "changed-preflight-approval-fingerprint",
            approval_fingerprint_changed,
        ))

        missing_companion = copy.deepcopy(payload)
        missing_companion.pop("dynamic_fields_fingerprint")
        candidates.append(("missing-companion", missing_companion))

        for label, candidate in candidates:
            with self.subTest(label=label):
                self._rewrite_audit(row, candidate)
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertEqual(
                    decision.reasons,
                    ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",),
                )

        self._rewrite_audit(row, payload)
        decision = self._admit()
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(
            self.store.application(self.application_id)["state"], "SUBMITTING",
        )

    def test_malformed_document_generation_context_refuses_admission(self):
        for context in ("not-a-dict", ["x"], []):
            with self.subTest(context=context):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == "confidence-policy-document-resume",
                    ).values(generation_context=context))
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)
                self.assertIn("UNVERIFIED_FACTS", decision.reasons)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == "confidence-policy-document-resume",
                    ).values(generation_context=None))

    def test_stale_document_quality_audit_binding_refuses_admission(self):
        document_id = "confidence-policy-document-resume"
        validation_row = self._latest_audit("DOCUMENTS_VALIDATED")
        original_validation = copy.deepcopy(validation_row["payload"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == document_id,
            ).values(generation_context={
                "claim_validation": None,
                "jd_quality_audit": {"job_id": "changed-after-validation"},
            }))
        decision = self._admit()
        self._assert_no_submission_claim(decision)
        self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)
        self.assertIn("UNVERIFIED_FACTS", decision.reasons)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.documents).where(
                m.documents.c.id == document_id,
            ).values(generation_context=None))
        payload = copy.deepcopy(original_validation)
        for evidence in payload["documents"]:
            if evidence["id"] == document_id:
                evidence["jd_quality_audit"] = {"job_id": "unbound-after-validation"}
        self._rewrite_audit(validation_row, payload)
        decision = self._admit()
        self._assert_no_submission_claim(decision)
        self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)
        self.assertIn("UNVERIFIED_FACTS", decision.reasons)

    def test_stale_document_metadata_and_context_refuse_admission(self):
        document_id = "confidence-policy-document-resume"
        with self.store.engine.connect() as connection:
            original = dict(connection.execute(select(m.documents).where(
                m.documents.c.id == document_id,
            )).mappings().one())
        mutations = (
            ("unknown-template", {"template": "legacy-template"}),
            ("valid-contract-template", {"template": "verified-facts-v1"}),
            ("generation-model", {"generation_model": "old-model"}),
            ("unsupported-kind", {"kind": "other"}),
            ("duplicate-kind", {"kind": "cover-letter"}),
            ("changed-files", {"files": {"txt": "other.txt"}}),
            ("old-profile-version", {"profile_version": "old-profile-version"}),
            (
                "changed-generation-context",
                {
                    "generation_context": {
                        "claim_validation": None,
                        "unexpected": True,
                    },
                },
            ),
        )
        for label, changes in mutations:
            with self.subTest(label=label):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == document_id,
                    ).values(**changes))
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)
                self.assertIn("UNVERIFIED_FACTS", decision.reasons)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == document_id,
                    ).values(
                        template=original["template"],
                        generation_model=original["generation_model"],
                        kind=original["kind"],
                        files=original["files"],
                        profile_version=original["profile_version"],
                        generation_context=original["generation_context"],
                    ))

        cover_id = "confidence-policy-document-cover-letter"
        for template in (
            "legacy-template", "job-specific-approved-facts-v1",
        ):
            with self.subTest(cover_template=template):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == cover_id,
                    ).values(template=template))
                decision = self._admit()
                self._assert_no_submission_claim(decision)
                self.assertIn("QUALITY_REVIEW_REQUIRED", decision.reasons)
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == cover_id,
                    ).values(template="fixture"))

    def test_auto_submit_facts_do_not_certify_inconsistent_preflight(self):
        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        payload["reason"] = "UNMAPPED_REQUIRED_QUESTION"
        self._rewrite_audit(row, payload)
        with self.store.engine.connect() as connection:
            application = self.store.application(self.application_id)
            facts, basis = auto_submit_facts.build_auto_submit_facts(
                connection, application,
            )
        self.assertIs(facts["required_questions_resolved"], False)
        self.assertEqual(
            basis["required_questions_resolved"], "CURRENT_PREFLIGHT",
        )
        self.assertIsNot(facts["sensitive_review_required"], False)

    def test_persist_preflight_downgrades_contradictory_pass_evidence(self):
        from services.applications.preflight import (
            latest_preflight,
            persist_preflight,
        )

        base = dict(latest_preflight(self.store, self.application_id))
        base.pop("event_id", None)
        base.pop("is_current", None)
        for overrides in (
            {"missing": [{"question_id": "unresolved"}]},
            {"missing": "not-a-list"},
            {"reason": "UNMAPPED_REQUIRED_QUESTION"},
            {"mappings": "not-a-list"},
            {"mappings": [*base["mappings"], base["mappings"][0]]},
            {
                "answer_review": [{
                    "question_id": "name",
                    "fingerprint": "a" * 64,
                    "reason": "SENSITIVE_QUESTION",
                    "review_required": False,
                }],
            },
        ):
            with self.subTest(overrides=overrides):
                persist_preflight(
                    self.store, self.application_id,
                    {**base, **overrides, "result": "PASS", "reason": overrides.get("reason")},
                )
                stored = latest_preflight(self.store, self.application_id)
                self.assertNotEqual(stored["result"], "PASS")
                decision = self._admit()
                self._assert_no_submission_claim(decision)

    def test_preflight_policy_rejects_malformed_or_contradictory_evidence(self):
        valid = {
            "result": "PASS", "reason": None, "missing": [],
            "answer_review": [{
                "question_id": "name",
                "fingerprint": "a" * 64,
                "reason": None,
                "review_required": False,
            }],
        }
        self.assertTrue(preflight_questions_resolved(valid))
        self.assertIs(preflight_sensitive_review_required(valid), False)
        for malformed in (
            None,
            {**valid, "result": "FAIL"},
            {**valid, "reason": "UNMAPPED_REQUIRED_QUESTION"},
            {**valid, "missing": None},
            {**valid, "missing": [{"question_id": "name"}]},
            {**valid, "answer_review": "not-a-list"},
            {**valid, "answer_review": [{**valid["answer_review"][0], "reason": "SENSITIVE_QUESTION"}]},
            {**valid, "answer_review": [{**valid["answer_review"][0], "review_required": True}]},
            {**valid, "answer_review": [{**valid["answer_review"][0], "unbound": True}]},
            {**valid, "answer_review": [valid["answer_review"][0], valid["answer_review"][0]]},
            {**valid, "mappings": "not-a-list"},
            {**valid, "mappings": [{"question_id": "name"}]},
            {
                **valid,
                "mappings": [
                    {"question_id": "name", "question": "Name"},
                    {"question_id": "name", "question": "Name"},
                ],
            },
            {**valid, "min_field_classification_confidence": 65.0},
            {**valid, "min_field_classification_confidence": None},
            {**valid, "min_field_classification_confidence": True},
            {**valid, "min_field_classification_confidence": "88"},
            {**valid, "min_field_classification_confidence": float("nan")},
            {**valid, "min_field_classification_confidence": float("inf")},
            {**valid, "min_field_classification_confidence": 10**400},
            {**valid, "field_confidences": {}},
            {**valid, "field_confidences": "not-a-map"},
            {**valid, "field_confidences": {"email": 65.0}},
            {**valid, "field_confidences": {"email": True}},
            {
                **valid,
                "field_confidences": {"email": 95.0},
                "min_field_classification_confidence": 90.0,
            },
            {
                **valid,
                "field_confidences": {"email": 90.0},
                "min_field_classification_confidence": 95.0,
            },
        ):
            with self.subTest(malformed=malformed):
                self.assertFalse(preflight_questions_resolved(malformed))
        self.assertIs(
            preflight_sensitive_review_required({
                **valid,
                "answer_review": [{
                    **valid["answer_review"][0],
                    "reason": "SENSITIVE_QUESTION",
                }],
            }),
            True,
        )
        self.assertIsNone(preflight_sensitive_review_required({
            **valid, "answer_review": "not-a-list",
        }))
        self.assertIsNone(preflight_sensitive_review_required({
            **valid, "min_field_classification_confidence": 65.0,
        }))

    def test_preflight_required_document_selection_preserves_legacy_controls(self):
        legacy = {"result": "PASS", "reason": None, "missing": []}
        self.assertTrue(preflight_questions_resolved(legacy))
        self.assertTrue(preflight_questions_resolved({
            **legacy, "mappings": [],
        }))
        document_rows = [{
            "question_id": "resume",
            "question": "Resume",
            "document_kinds": ["resume"],
        }, {
            "question_id": "cover-letter",
            "question": "Cover letter",
            "document_kinds": ["cover-letter"],
        }]
        current = {**legacy, "mappings": copy.deepcopy(document_rows)}
        self.assertTrue(preflight_questions_resolved(current))
        with_extra = {
            **current,
            "mappings": [
                *copy.deepcopy(document_rows),
                {
                    "question_id": "extra-field",
                    "question": "New optional field",
                    "fact_ids": [],
                    "answer_ids": [],
                    "profile_paths": [],
                    "document_kinds": [],
                    "application_context": [],
                },
            ],
        }
        self.assertTrue(preflight_questions_resolved(with_extra))
        mutations = (
            lambda rows: rows[0].update({"document_kinds": []}),
            lambda rows: rows[1].update({"document_kinds": ["resume"]}),
            lambda rows: rows[0].update({"document_kinds": ["cover-letter"]}),
            lambda rows: rows[1].pop("document_kinds"),
            lambda rows: rows[1].update({
                "document_kinds": ["cover-letter", "cover-letter"],
            }),
            lambda rows: rows[1].update({"document_kinds": ["other"]}),
            lambda rows: rows[1].update({"document_kinds": "cover-letter"}),
            lambda rows: rows[0].update({"document_kinds": "resume"}),
            lambda rows: rows.append({
                **rows[0], "question_id": "extra", "document_kinds": ["resume"],
            }),
            lambda rows: rows.pop(1),
        )
        for mutate in mutations:
            rows = copy.deepcopy(document_rows)
            mutate(rows)
            with self.subTest(rows=rows):
                self.assertFalse(preflight_questions_resolved({
                    **legacy, "mappings": rows,
                }))

    def test_custom_questionnaire_mapping_without_canonical_rows_remains_valid(self):
        legacy = {"result": "PASS", "reason": None, "missing": []}
        legal = {
            "question_id": "legal-withdrawal-question",
            "question": "Are you legally authorized to work in the United States?",
            "fact_ids": [],
            "answer_ids": [],
            "profile_paths": ["preferences.work_authorization"],
            "document_kinds": [],
            "application_context": [],
        }
        self.assertTrue(preflight_questions_resolved({
            **legacy, "mappings": [legal],
        }))
        self.assertTrue(preflight_questions_resolved({
            **legacy,
            "mappings": [{**legal, "profile_paths": []}],
        }))
        self.assertFalse(preflight_questions_resolved({
            **legacy,
            "mappings": [{**legal, "document_kinds": ["resume"]}],
        }))
        self.assertFalse(preflight_questions_resolved({
            **legacy,
            "mappings": [{
                "question_id": "resume",
                "question": "Resume",
                "document_kinds": ["resume"],
            }],
        }))

    def test_preflight_dynamic_rows_bind_current_metadata_without_rejecting_extras(self):
        import hashlib
        import json as json_module

        row = self._latest_audit("APPLICATION_QUESTION_PREFLIGHT")
        payload = copy.deepcopy(row["payload"])
        self.assertTrue(preflight_questions_resolved(payload))
        for item in payload["mappings"]:
            item.update({
                "metadata_provider": payload.get("provider"),
                "metadata_tenant": payload.get("tenant"),
                "metadata_requisition": payload.get("requisition"),
                "metadata_revision": 1,
            })
        payload["mappings"].append({
            "question_id": "optional-details",
            "question": "Optional details",
            "fact_ids": [],
            "answer_ids": [],
            "profile_paths": [],
            "document_kinds": [],
            "application_context": [],
            "metadata_provider": payload.get("provider"),
            "metadata_tenant": payload.get("tenant"),
            "metadata_requisition": payload.get("requisition"),
            "metadata_revision": 1,
        })
        self.assertTrue(preflight_questions_resolved(payload))
        optional_ids = {"optional_note", "region", "optional-details"}
        dynamic_fields = []
        for item in payload["mappings"]:
            required = item["question_id"] not in optional_ids
            sections = (
                ["details"] if item["question_id"] == "optional-details" else []
            )
            dynamic_fields.append({
                "field_id": item["question_id"],
                "question_id": item["question_id"],
                "label": item["question"],
                "required": required,
                "optional": not required,
                "type": "text",
                "type_explicit": True,
                "visible": True,
                "conditional": False,
                "depends_on": None,
                "options": [],
                "repeatable": False,
                "optional_sections": sections,
                "supported": True,
                "sensitivity": "STANDARD",
                "ambiguous": False,
                "manual_review_required": False,
            })
        payload["dynamic_fields"] = copy.deepcopy(dynamic_fields)
        payload["dynamic_fields_fingerprint"] = payload.get("metadata_fingerprint")
        payload["optional_sections"] = [{
            "id": "details", "field_ids": ["optional-details"],
        }]
        payload["dynamic_form_metadata"] = {
            "schema_version": 1,
            "fingerprint": payload.get("metadata_fingerprint"),
            "scope": {
                "provider": payload.get("provider"),
                "tenant": payload.get("tenant"),
                "requisition": payload.get("requisition"),
                "revision": 1,
            },
            "fields": copy.deepcopy(dynamic_fields),
            "optional_sections": [{
                "section_id": "details", "field_ids": ["optional-details"],
            }],
            "repeatable_groups": [],
            "dependent_choices": [],
        }

        def sign(candidate):
            snapshot = candidate["dynamic_form_metadata"]
            snapshot.pop("snapshot_fingerprint", None)
            snapshot["snapshot_fingerprint"] = hashlib.sha256(
                json_module.dumps(
                    snapshot, sort_keys=True, ensure_ascii=False,
                    separators=(",", ":"), allow_nan=False,
                ).encode("utf-8"),
            ).hexdigest()

        sign(payload)
        self.assertTrue(preflight_questions_resolved(payload))

        def refresh_required(candidate):
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                fields[-1].update({"required": True, "optional": False})
            sign(candidate)

        def change_scope(candidate):
            candidate["dynamic_form_metadata"]["scope"]["tenant"] = "other"
            sign(candidate)

        def refresh_fingerprint(candidate):
            new_fingerprint = "f" * 64
            candidate["dynamic_fields_fingerprint"] = new_fingerprint
            candidate["dynamic_form_metadata"]["fingerprint"] = new_fingerprint
            sign(candidate)

        def drop_metadata_field(candidate):
            candidate["dynamic_form_metadata"]["fields"] = (
                candidate["dynamic_form_metadata"]["fields"][:-1]
            )
            sign(candidate)

        def stale_sections(candidate):
            candidate["optional_sections"] = []

        def flip_canonical_required(candidate):
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                target = next(
                    field for field in fields
                    if field["field_id"] == "optional_note"
                )
                target.update({"required": True, "optional": False})
            sign(candidate)

        def withdraw_field_sections(candidate):
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                fields[-1]["optional_sections"] = []
            sign(candidate)

        def withdraw_projection(candidate):
            candidate["dynamic_form_metadata"]["optional_sections"] = []
            sign(candidate)

        def withdraw_current_projection(candidate):
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                fields[-1]["optional_sections"] = []
            candidate["dynamic_form_metadata"]["optional_sections"] = []
            sign(candidate)

        def redact_extra_label(candidate):
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                fields[-1]["label"] = (
                    "Sensitive or ambiguous question requires manual review"
                )
            sign(candidate)

        malformed = (
            lambda candidate: candidate["mappings"][-1].update(
                {"question": "Changed dynamic label"}),
            lambda candidate: candidate["mappings"].pop(),
            lambda candidate: candidate["dynamic_fields"][-1].update(
                {"label": "Changed dynamic label"}),
            lambda candidate: candidate["dynamic_fields"].pop(),
            change_scope,
            drop_metadata_field,
            lambda candidate: candidate["mappings"][-1].update(
                {"metadata_revision": 2}),
            lambda candidate: (
                candidate["mappings"][-1].pop("question_id"),
                candidate["mappings"][-1].update({"field_id": "other-detail"}),
            ),
            refresh_required,
            flip_canonical_required,
            withdraw_field_sections,
            withdraw_projection,
            withdraw_current_projection,
            lambda candidate: candidate["optional_sections"].clear(),
            lambda candidate: candidate.pop("optional_sections"),
            redact_extra_label,
            refresh_fingerprint,
            lambda candidate: candidate.update({
                "metadata_fingerprint": "f" * 64,
            }),
            lambda candidate: candidate.update({
                "dynamic_fields_fingerprint": "e" * 64,
            }),
            lambda candidate: candidate.pop("dynamic_fields_fingerprint"),
            lambda candidate: candidate.pop("dynamic_fields"),
            stale_sections,
            lambda candidate: (
                candidate["dynamic_form_metadata"]["fields"][-1].update({
                    "type": "number",
                }),
                candidate["dynamic_fields"][-1].update({"type": "number"}),
            ),
            lambda candidate: (
                candidate["dynamic_form_metadata"].update({
                    "schema_version": 2,
                }),
                sign(candidate),
            ),
        )
        for mutate in malformed:
            candidate = copy.deepcopy(payload)
            mutate(candidate)
            with self.subTest(candidate=candidate["mappings"][-1]):
                self.assertFalse(preflight_questions_resolved(candidate))

        def refreshed_required(required):
            candidate = copy.deepcopy(payload)
            candidate["mappings"][-1]["answer_ids"] = ["fixture_question"]
            for fields in (
                candidate["dynamic_fields"],
                candidate["dynamic_form_metadata"]["fields"],
            ):
                fields[-1].update({
                    "required": required, "optional": not required,
                })
            sign(candidate)
            return candidate

        self.assertTrue(preflight_questions_resolved(refreshed_required(True)))
        self.assertTrue(preflight_questions_resolved(refreshed_required(False)))

    def test_field_classification_confidence_policy_is_fail_closed_and_consistent(self):
        self.assertEqual(
            DEFAULT_MIN_FIELD_CLASSIFICATION_CONFIDENCE, 80.0,
        )
        self.assertTrue(field_classification_confidence_acceptable({}))
        self.assertTrue(field_classification_confidence_acceptable({
            "min_field_classification_confidence": 80.0,
        }))
        self.assertTrue(field_classification_confidence_acceptable({
            "min_field_classification_confidence": 95.0,
            "field_confidences": {"name": 95.0, "email": 100.0},
        }))
        self.assertTrue(field_classification_confidence_acceptable({
            "min_field_classification_confidence": 90.0,
        }, minimum_confidence=90.0))
        for malformed in (
            None,
            {"min_field_classification_confidence": 79.99},
            {"min_field_classification_confidence": None},
            {"min_field_classification_confidence": True},
            {"min_field_classification_confidence": float("nan")},
            {"min_field_classification_confidence": 10**400},
            {"field_confidences": {}},
            {"field_confidences": {"email": 79.99}},
            {"field_confidences": {"": 95.0}},
            {"field_confidences": {"email": "95"}},
            {
                "min_field_classification_confidence": 90.0,
                "field_confidences": {"name": 95.0, "email": 100.0},
            },
            {
                "min_field_classification_confidence": 100.0,
                "field_confidences": {"name": 95.0, "email": 95.0},
            },
        ):
            with self.subTest(malformed=malformed):
                self.assertFalse(
                    field_classification_confidence_acceptable(malformed),
                )
        self.assertFalse(field_classification_confidence_acceptable(
            {"min_field_classification_confidence": 90.0},
            minimum_confidence=90.01,
        ))
        self.assertFalse(field_classification_confidence_acceptable(
            {"min_field_classification_confidence": 90.0},
            minimum_confidence=float("nan"),
        ))
        mapped = {"field_confidences": {"name": 95.0, "email": 95.0}}
        self.assertTrue(field_classification_confidence_acceptable(
            mapped, expected_identities={"name", "email"},
        ))
        for expected_identities in (
            {"name"},
            {"name", "email", "remote"},
            "name",
            set(),
        ):
            with self.subTest(expected_identities=expected_identities):
                self.assertFalse(field_classification_confidence_acceptable(
                    mapped, expected_identities=expected_identities,
                ))

    def test_document_policy_rejects_unbound_or_malformed_evidence(self):
        documents = [{
            "id": "document-a",
            "fact_ids": ["fact-a"],
            "sha256": {"pdf": "c" * 64},
            "generation_context": {"claim_validation": {"claims": []}},
        }]
        valid = {
            "validator": VALIDATOR,
            "profile_version": "v1",
            "documents": [{
                "id": "document-a",
                "fact_ids": ["fact-a"],
                "sha256": {"pdf": "c" * 64},
                "claim_validation": {"claims": []},
            }],
        }
        self.assertTrue(document_validation_acceptable(
            valid, profile_version="v1", documents=documents,
        ))
        quality_audit = {"job_id": "job-a", "version": 1}
        with_quality_audit = {
            **valid,
            "documents": [{
                **valid["documents"][0],
                "jd_quality_audit": quality_audit,
            }],
        }
        quality_documents = [{
            **documents[0],
            "generation_context": {
                "claim_validation": {"claims": []},
                "jd_quality_audit": quality_audit,
            },
        }]
        self.assertTrue(document_validation_acceptable(
            with_quality_audit, profile_version="v1",
            documents=quality_documents,
        ))
        for malformed, bound_documents in (
            (None, documents),
            ({**valid, "validator": "fixture"}, documents),
            ({**valid, "validator": None}, documents),
            ({**valid, "unbound": True}, documents),
            ({**valid, "profile_version": "v2"}, documents),
            ({**valid, "documents": []}, documents),
            ({**valid, "documents": [{**valid["documents"][0], "unbound": True}]}, documents),
            ({**valid, "documents": [valid["documents"][0], valid["documents"][0]]}, documents),
            (valid, []),
            (valid, ["not-a-document"]),
            (valid, [{**documents[0], "generation_context": "not-a-dict"}]),
            (valid, [{**documents[0], "generation_context": ["x"]}]),
            (valid, [{**documents[0], "generation_context": []}]),
            (with_quality_audit, documents),
            (valid, quality_documents),
            (
                with_quality_audit,
                [{
                    **documents[0],
                    "generation_context": {
                        "claim_validation": {"claims": []},
                        "jd_quality_audit": {"job_id": "other"},
                    },
                }],
            ),
        ):
            with self.subTest(malformed=malformed, documents=bound_documents):
                self.assertFalse(document_validation_acceptable(
                    malformed,
                    profile_version="v1",
                    documents=bound_documents,
                ))

    def test_document_policy_binds_current_metadata_and_context_contract(self):
        from services.ai.prompt_provenance import capture_document

        document_id = "resume-document"
        application_id = "application-a"
        job_id = "job-a"
        job_fingerprint = "e" * 64
        facts = ["fact-a"]
        sha256 = {"docx": "a" * 64, "pdf": "b" * 64}
        claim_validation = {
            "claims": [],
            "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
            "keep_drop_authority": "TEMPLATE_AND_USER_SELECTION",
        }
        quality_audit = {
            "schema_version": 1,
            "application_id": application_id,
            "document_id": document_id,
            "document_version": 1,
            "profile_version": "v1",
            "artifact_sha256": sha256,
            "job_id": job_id,
            "job_fingerprint": job_fingerprint,
        }
        context = {
            "claim_validation": claim_validation,
            "jd_quality_audit": quality_audit,
            "job_id": job_id,
            "target_fingerprint": job_fingerprint,
            "ordered_fact_ids": facts,
            "emphasized_fact_ids": facts,
            "selected_fact_ids": facts,
            "source_language": "en",
            "document_language": "en",
            "prompt_provenance": capture_document(
                "resume", "verified-headings-v1",
                "deterministic-fact-copy-v2",
            ),
        }
        document = {
            "id": document_id,
            "application_id": application_id,
            "kind": "resume",
            "version": 1,
            "profile_version": "v1",
            "files": {
                "docx": "v1/1/resume.docx",
                "pdf": "v1/1/resume.pdf",
            },
            "fact_ids": facts,
            "sha256": sha256,
            "template": "verified-headings-v1",
            "generation_model": "deterministic-fact-copy-v2",
            "generation_context": context,
        }
        evidence = {
            "validator": VALIDATOR,
            "profile_version": "v1",
            "documents": [{
                "id": document_id,
                "fact_ids": facts,
                "sha256": sha256,
                "claim_validation": claim_validation,
                "jd_quality_audit": quality_audit,
            }],
        }
        self.assertTrue(document_validation_acceptable(
            evidence, profile_version="v1", documents=[document],
        ))

        def changed_document(mutator, mutator_evidence=None):
            changed = copy.deepcopy(document)
            changed_evidence = copy.deepcopy(evidence)
            mutator(changed)
            if mutator_evidence is not None:
                mutator_evidence(changed, changed_evidence)
            return changed_evidence, [changed]

        malformed_cases = (
            changed_document(
                lambda row: row.update(profile_version="v2"),
            ),
            changed_document(
                lambda row: row.update(template="legacy-template"),
            ),
            changed_document(
                lambda row: row.update(template="approved-skill-order-v1"),
            ),
            changed_document(
                lambda row: row.update(
                    template="approved-skill-order-v1",
                    generation_model="deterministic-skill-order-v1",
                ),
            ),
            changed_document(
                lambda row: row.update(generation_model="old-model"),
            ),
            changed_document(
                lambda row: row.update(kind="cover-letter"),
            ),
            changed_document(
                lambda row: row.update(kind="other"),
            ),
            changed_document(
                lambda row: row.update(files={
                    "docx": "../escape.docx", "pdf": "v1/1/resume.pdf",
                }),
            ),
            changed_document(
                lambda row: row.update(files={
                    "docx": "v1/1/other.docx",
                    "pdf": "v1/1/resume.pdf",
                }),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    job_id="other-job",
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    target_fingerprint="f" * 64,
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    ordered_fact_ids=["fact-b"],
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    emphasized_fact_ids=["fact-b"],
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    selected_fact_ids=[],
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].pop("claim_validation"),
            ),
            changed_document(
                lambda row: row["generation_context"].pop("jd_quality_audit"),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    jd_quality_audit={
                        **row["generation_context"]["jd_quality_audit"],
                        "document_id": "other-document",
                    },
                ),
                lambda row, payload: payload["documents"][0].update(
                    jd_quality_audit=row["generation_context"]["jd_quality_audit"],
                ),
            ),
            changed_document(
                lambda row: row["generation_context"].update(
                    jd_quality_audit={
                        **row["generation_context"]["jd_quality_audit"],
                        "profile_version": "v2",
                    },
                ),
                lambda row, payload: payload["documents"][0].update(
                    jd_quality_audit=row["generation_context"]["jd_quality_audit"],
                ),
            ),
            changed_document(
                lambda row: row.update(fact_ids=["fact-a", "fact-a"]),
                lambda row, payload: payload["documents"][0].update(
                    fact_ids=row["fact_ids"],
                ),
            ),
            changed_document(
                lambda row: row.update(sha256={"pdf": "not-a-digest"}),
                lambda row, payload: payload["documents"][0].update(
                    sha256=row["sha256"],
                ),
            ),
            changed_document(
                lambda row: row.update(generation_context={
                    **row["generation_context"],
                    "jd_quality_audit": "not-an-audit",
                }),
                lambda row, payload: payload["documents"][0].update(
                    jd_quality_audit=row["generation_context"]["jd_quality_audit"],
                ),
            ),
            changed_document(
                lambda row: row["generation_context"]["prompt_provenance"][
                    "definition"].update(description="tampered"),
            ),
        )
        for malformed_evidence, malformed_documents in malformed_cases:
            with self.subTest(
                    malformed=malformed_evidence, documents=malformed_documents):
                self.assertFalse(document_validation_acceptable(
                    malformed_evidence,
                    profile_version="v1",
                    documents=malformed_documents,
                ))

        cover_claim = copy.deepcopy(claim_validation)
        cover_context = {
            "mode": "JOB_SPECIFIC_APPROVED_FACTS",
            "style": "professional",
            "length": "normal",
            "fact_ids": facts,
            "job_id": job_id,
            "skills": ["Python"],
            "responsibilities": ["Build supported systems."],
            "matched_terms": {"fact-a": ["Python"]},
            "job_snapshot": {
                "title": "Engineer", "company": "Example Systems",
                "skills": ["Python"], "company_context": None,
                "attributes": {},
            },
            "claim_validation": cover_claim,
            "prompt_provenance": capture_document(
                "cover_letter", "job-specific-approved-facts-v1",
                "deterministic-job-evidence-v1",
            ),
        }
        cover_document = {
            "id": "cover-document",
            "application_id": application_id,
            "kind": "cover-letter",
            "version": 1,
            "profile_version": "v1",
            "files": {"txt": "v1/1/cover-letter.txt"},
            "fact_ids": facts,
            "sha256": {"txt": "c" * 64},
            "template": "job-specific-approved-facts-v1",
            "generation_model": "deterministic-job-evidence-v1",
            "generation_context": cover_context,
        }
        cover_evidence = {
            "validator": VALIDATOR,
            "profile_version": "v1",
            "documents": [{
                "id": "cover-document",
                "fact_ids": facts,
                "sha256": {"txt": "c" * 64},
                "claim_validation": cover_claim,
            }],
        }
        self.assertTrue(document_validation_acceptable(
            cover_evidence, profile_version="v1", documents=[cover_document],
        ))
        cover_mutations = (
            ("bad-style", lambda row: row["generation_context"].update(
                style="tampered")),
            ("bad-length", lambda row: row["generation_context"].update(
                length="tampered")),
            ("bad-mode", lambda row: row["generation_context"].update(
                mode="UNREVIEWED")),
            ("empty-title", lambda row: row["generation_context"][
                "job_snapshot"].update(title="")),
            ("missing-snapshot", lambda row: row["generation_context"].pop(
                "job_snapshot")),
            ("changed-context-facts", lambda row: row["generation_context"].update(
                fact_ids=["fact-b"])),
            ("missing-job-id", lambda row: row["generation_context"].update(
                job_id="")),
            ("wrong-template-model", lambda row: row.update(
                template="approved-skill-order-v1")),
            ("coherent-template-model-switch", lambda row: row.update(
                template="verified-facts-v1",
                generation_model="deterministic-fact-copy-v1",
            )),
        )
        for label, mutator in cover_mutations:
            with self.subTest(cover_label=label):
                changed = copy.deepcopy(cover_document)
                mutator(changed)
                self.assertFalse(document_validation_acceptable(
                    cover_evidence, profile_version="v1", documents=[changed],
                ))

        with_audit_context = {
            **cover_context,
            "jd_quality_audit": quality_audit,
        }
        with_audit_document = {
            **cover_document, "generation_context": with_audit_context,
        }
        with_audit_evidence = {
            **cover_evidence,
            "documents": [{
                **cover_evidence["documents"][0],
                "jd_quality_audit": quality_audit,
            }],
        }
        self.assertFalse(document_validation_acceptable(
            with_audit_evidence,
            profile_version="v1",
            documents=[with_audit_document],
        ))


_SOURCE_POLICY_ALLOWED = {
    "automation_switches": {"auto_submit_enabled": True},
    "source_submission_policy": {
        "sources": {"greenhouse": {"autofill": True, "autosubmit": True}},
        "unknown": {"autofill": True, "autosubmit": False},
    },
}
_SOURCE_POLICY_REVOKED = {
    "automation_switches": {"auto_submit_enabled": True},
    "source_submission_policy": {
        "sources": {"greenhouse": {"autofill": True, "autosubmit": False}},
        "unknown": {"autofill": True, "autosubmit": False},
    },
}


class SavedSourcePolicyAndUserRuleAdmissionTests(unittest.TestCase):
    """Fail-closed synthetic admission after preflight and saved preference changes."""

    def _submitting_count(self, store, application_id):
        with store.engine.connect() as connection:
            return connection.execute(
                select(func.count()).select_from(m.audit).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == "SUBMITTING",
                )
            ).scalar_one()

    def _real_fixture(self, preferences):
        return _RealAdmissionFixture(
            self, copy.deepcopy(preferences), provider="greenhouse",
        )

    def _save_preferences(self, fixture, preferences):
        return fixture.store.save_profile({
            **PROFILE,
            "preferences": copy.deepcopy(preferences),
        })

    def test_saved_source_policy_revocation_after_preflight_refuses_admission(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        with fixture.store.engine.connect() as connection:
            preflight = connection.execute(
                select(m.audit.c.payload).where(
                    m.audit.c.entity_id == fixture.application_id,
                    m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                )
            ).scalar_one()
        self.assertEqual(preflight["result"], "PASS")
        version = self._save_preferences(fixture, _SOURCE_POLICY_REVOKED)
        self.assertNotEqual(version, fixture.application["profile_version"])

        decision = fixture.authorize()

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ("SOURCE_AUTOSUBMIT_DISABLED",))
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        self.assertEqual(
            self._submitting_count(fixture.store, fixture.application_id), 0,
        )
        fixture.route_probe.assert_not_called()

    def test_saved_in_place_switch_revocation_after_preflight_refuses_admission(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        version = self._save_preferences(fixture, {
            **_SOURCE_POLICY_ALLOWED,
            "automation_switches": {"auto_submit_enabled": False},
        })
        self.assertEqual(version, fixture.application["profile_version"])

        decision = fixture.authorize()

        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, ("AUTOMATION_AUTO_SUBMIT_DISABLED",))
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        self.assertEqual(
            self._submitting_count(fixture.store, fixture.application_id), 0,
        )
        fixture.route_probe.assert_not_called()

    def test_stale_preflight_confidence_threshold_refuses_real_admission(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        with fixture.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == fixture.application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ).order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc(),
            ).limit(1)).mappings().one())
            payload = copy.deepcopy(row["payload"])
            payload["min_field_classification_confidence"] = 65.0
            connection.execute(update(m.audit).where(
                m.audit.c.id == row["id"],
            ).values(payload=payload))

        decision = fixture.authorize()

        self.assertFalse(decision.allowed)
        self.assertIn("SENSITIVE_REVIEW_REQUIRED", decision.reasons)
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        self.assertEqual(
            self._submitting_count(fixture.store, fixture.application_id), 0,
        )
        fixture.route_probe.assert_not_called()

        with fixture.store.engine.connect() as connection:
            facts, basis = auto_submit_facts.build_auto_submit_facts(
                connection, fixture.application,
                external_submissions_enabled=True,
            )
        self.assertIs(facts["required_questions_resolved"], False)
        self.assertEqual(
            basis["required_questions_resolved"], "CURRENT_PREFLIGHT",
        )
        self.assertIsNone(facts["sensitive_review_required"])

    def test_saved_user_rule_denial_after_preflight_refuses_admission(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        version = self._save_preferences(fixture, {
            **_SOURCE_POLICY_ALLOWED,
            "application_rules": {
                "enabled": True,
                "rules": [{
                    "id": "never", "field": "match_score", "op": "gte",
                    "value": 101,
                }],
            },
        })
        self.assertNotEqual(version, fixture.application["profile_version"])

        decision = fixture.authorize()

        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reasons[0], "APPLICATION_RULES_DENIED",
        )
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        self.assertEqual(
            self._submitting_count(fixture.store, fixture.application_id), 0,
        )
        fixture.route_probe.assert_not_called()

    def test_saved_user_rule_denial_refuses_saved_auto_submit_mode(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        self._save_preferences(fixture, {
            **_SOURCE_POLICY_ALLOWED,
            "application_rules": {
                "enabled": True,
                "rules": [{
                    "id": "never", "field": "match_score", "op": "gte",
                    "value": 101,
                }],
            },
        })
        with patch(
            "packages.persistence.application_automation_modes."
            "configured_submission_policy",
            return_value=fixture.policy,
        ):
            set_application_automation_mode(
                fixture.store, "fixture", fixture.application_id,
                mode="AUTO_SUBMIT", expected_revision=0,
                request_id="confidence-auto-submit-rule",
            )
        good_facts = {
            "match_score": 92.0,
            "application_adapter_confidence": 96,
            "required_questions_resolved": True,
            "sensitive_review_required": False,
            "captcha": False,
            "duplicate_application": False,
            "source_autosubmit_enabled": True,
        }
        with patch.object(
            auto_submit_facts, "build_auto_submit_facts",
            return_value=(good_facts, {
                name: "SYNTHETIC_TEST_EVIDENCE" for name in good_facts
            }),
        ):
            decision = fixture.authorize()

        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reasons[0], "APPLICATION_RULES_DENIED",
        )
        self.assertEqual(fixture.application_state(), "READY_TO_SUBMIT")
        self.assertEqual(fixture.consumption_count(), 0)
        self.assertEqual(
            self._submitting_count(fixture.store, fixture.application_id), 0,
        )
        fixture.route_probe.assert_not_called()

    def test_saved_source_policy_and_user_rule_permit_after_preflight(self):
        for label, initial, changed in (
            (
                "source-policy",
                _SOURCE_POLICY_REVOKED,
                _SOURCE_POLICY_ALLOWED,
            ),
            (
                "user-rule",
                {
                    **_SOURCE_POLICY_ALLOWED,
                    "application_rules": {
                        "enabled": True,
                        "rules": [{
                            "id": "never", "field": "match_score",
                            "op": "gte", "value": 101,
                        }],
                    },
                },
                {
                    **_SOURCE_POLICY_ALLOWED,
                    "application_rules": {
                        "enabled": True,
                        "rules": [{
                            "id": "ok", "field": "match_score",
                            "op": "gte", "value": 0,
                        }],
                    },
                },
            ),
        ):
            with self.subTest(case=label):
                fixture = self._real_fixture(initial)
                self._save_preferences(fixture, changed)
                decision = fixture.authorize()
                self.assertTrue(decision.allowed, decision.reasons)
                self.assertEqual(fixture.application_state(), "SUBMITTING")
                self.assertEqual(fixture.consumption_count(), 1)
                fixture.route_probe.assert_not_called()

    def test_auto_submit_facts_reflect_saved_source_policy_change_after_preflight(self):
        fixture = self._real_fixture(_SOURCE_POLICY_ALLOWED)
        with fixture.store.engine.connect() as connection:
            facts, basis = auto_submit_facts.build_auto_submit_facts(
                connection, fixture.application,
                external_submissions_enabled=True,
            )
        self.assertIs(facts["source_autosubmit_enabled"], True)
        self.assertEqual(
            basis["source_autosubmit_enabled"], "SOURCE_AUTOSUBMIT_AUTHORIZED",
        )

        version = self._save_preferences(fixture, _SOURCE_POLICY_REVOKED)
        with fixture.store.engine.connect() as connection:
            stale_facts, stale_basis = auto_submit_facts.build_auto_submit_facts(
                connection, fixture.application,
                external_submissions_enabled=True,
            )
        self.assertIsNone(stale_facts["source_autosubmit_enabled"])
        self.assertEqual(
            stale_basis["source_autosubmit_enabled"], "STALE_PROFILE_VERSION",
        )
        self.assertIsNone(stale_facts["match_score"])
        self.assertIsNone(stale_facts["required_questions_resolved"])

        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == fixture.application_id,
            ).values(profile_version=version))
        updated = fixture.store.application(fixture.application_id)
        with fixture.store.engine.connect() as connection:
            current_facts, current_basis = auto_submit_facts.build_auto_submit_facts(
                connection, updated,
                external_submissions_enabled=True,
            )
        self.assertIs(current_facts["source_autosubmit_enabled"], False)
        self.assertEqual(
            current_basis["source_autosubmit_enabled"],
            "SOURCE_AUTOSUBMIT_DISABLED",
        )
        self.assertIsNone(current_facts["required_questions_resolved"])

        switch_version = self._save_preferences(fixture, {
            **_SOURCE_POLICY_ALLOWED,
            "automation_switches": {"auto_submit_enabled": False},
        })
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == fixture.application_id,
            ).values(profile_version=switch_version))
        switch_updated = fixture.store.application(fixture.application_id)
        with fixture.store.engine.connect() as connection:
            switch_facts, switch_basis = auto_submit_facts.build_auto_submit_facts(
                connection, switch_updated,
                external_submissions_enabled=True,
            )
        self.assertIs(switch_facts["source_autosubmit_enabled"], False)
        self.assertEqual(
            switch_basis["source_autosubmit_enabled"],
            "SOURCE_AUTOSUBMIT_NOT_AUTHORIZED",
        )


if __name__ == "__main__":
    unittest.main()
