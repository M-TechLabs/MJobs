"""Bounded refusal checks for stale or malformed MOCK classification evidence."""

import unittest

from sqlalchemy import select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from services.applications.form_classification_receipts import ACTION
from services.applications.preflight import build_preflight_result, persist_preflight
from services.applications.submission_admission import authorize_submission
from tests.integration.mock_admission_review_fixture import _QUESTIONS


class FormClassificationAdmission141Tests(unittest.TestCase):
    def setUp(self):
        # Import the existing fixture class only at setup time. Keeping a
        # TestCase subclass out of this module namespace prevents pytest from
        # collecting the entire cap suite a second time under this module.
        from tests.integration.test_configured_submission_limits import (
            ConfiguredSubmissionLimitTests,
        )
        self.support = ConfiguredSubmissionLimitTests()
        self.support.setUp()
        self.addCleanup(self.support.doCleanups)

    def _state_snapshot(self, application_id):
        """Capture durable admission effects for this synthetic application."""
        with self.support.store.engine.connect() as connection:
            application = dict(connection.execute(select(m.applications).where(
                m.applications.c.id == application_id)).mappings().one())
            attempts = [dict(row) for row in connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == application_id).order_by(
                    m.attempts.c.id)).mappings()]
            operations = [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.entity_id == application_id).order_by(
                    m.operations.c.id)).mappings()]
            audit = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id).order_by(
                    m.audit.c.id)).mappings()]
        return application, attempts, operations, audit

    def _assert_classification_refusal_has_no_effects(self, application_id, attempt_id):
        before = self._state_snapshot(application_id)
        receipts_before = [row for row in before[3]
                           if row["action"] == "SUBMITTING"]
        self.assertEqual(receipts_before, [])
        decision = authorize_submission(
            self.support.store, application_id, 100,
            policy=Policy(minimum_match=0, minimum_confidence=0,
                          hourly_limit=100, daily_limit=100, company_limit=100,
                          max_application_routes_per_canonical_job=100),
            active_attempt_id=attempt_id,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons,
                         ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
        after = self._state_snapshot(application_id)
        self.assertEqual(after, before)
        self.assertEqual(after[0]["state"], "READY_TO_SUBMIT")

    def test_superseded_questionnaire_receipt_cannot_authorize_mock_admission(self):
        application_id = self.support.applications[0]
        self.support._set_match_score(application_id, 100)
        attempt_id = self.support._prepare_mock_admission(
            application_id, request_suffix="classification-superseded")
        application = self.support.store.application(application_id)
        with self.support.store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
                m.routes.c.job_id == application["job_id"],
            )).mappings().one())
            document_kinds = {row[0] for row in connection.execute(select(
                m.documents.c.kind).where(
                    m.documents.c.application_id == application_id,
                    m.documents.c.version == application["document_version"],
                )).all()}
            receipt = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION,
                m.audit.c.payload["attempt_id"].as_string() == attempt_id,
            )).scalar_one()

        questionnaire = {
            "provider": route["provider"], "tenant": route["tenant"],
            "requisition": route["requisition"], "revision": 2,
            "questions": [
                {"id": question_id, "label": label, "required": required,
                 "requirements": requirements,
                 **({"condition": {"question_id": "country",
                                   "equals": "United States"}}
                    if question_id == "region" else {})}
                for question_id, label, required, requirements in _QUESTIONS
            ],
        }
        profile = self.support.store.profile(
            application["profile_id"], application["profile_version"])
        current_preflight = build_preflight_result(
            profile, route, questionnaire, document_kinds,
            application_id=application_id,
        )
        self.assertEqual(current_preflight["result"], "PASS")
        current_preflight["document_version"] = application["document_version"]
        persist_preflight(self.support.store, application_id, current_preflight)

        with self.support.store.engine.connect() as connection:
            latest_preflight = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)
            ).scalar_one()
        self.assertEqual(latest_preflight["result"], "PASS")
        self.assertNotEqual(latest_preflight["metadata_fingerprint"],
                            receipt["questionnaire_sha256"])

        self._assert_classification_refusal_has_no_effects(application_id, attempt_id)

    def test_malformed_stored_classification_category_cannot_authorize_mock_admission(self):
        application_id = self.support.applications[0]
        self.support._set_match_score(application_id, 100)
        attempt_id = self.support._prepare_mock_admission(
            application_id, request_suffix="classification-malformed")
        with self.support.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION,
                m.audit.c.payload["attempt_id"].as_string() == attempt_id,
            )).mappings().one())
            malformed_payload = dict(row["payload"])
            malformed_payload["result"] = "FORGED_OR_UNKNOWN_CATEGORY"
            connection.execute(update(m.audit).where(
                m.audit.c.id == row["id"],
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION,
            ).values(payload=malformed_payload))

        self._assert_classification_refusal_has_no_effects(application_id, attempt_id)


if __name__ == "__main__":
    unittest.main()
