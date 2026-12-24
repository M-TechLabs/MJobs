"""Value-free, exact-scope two-stage form classification receipt tests."""

import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from services.applications.attempt_history import start_attempt
from services.applications.form_classification_receipts import (
    ACTION, analyze_rendered_stages, analyze_visible_questionnaire,
    classification_result, record_form_classification_receipt,
)
from services.applications.preflight import questionnaire_fingerprint
from services.documents.generate import prepare
from tests.integration import test_live_submission_intent_admission as fixture_support


class FormClassificationReceiptTests(unittest.TestCase):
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

    def questionnaire(self):
        return {
            "provider": self.route["provider"], "tenant": self.route["tenant"],
            "requisition": self.route["requisition"], "revision": 1,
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
                {"id": "region", "required": False,
                 "condition": {"question_id": "country", "equals": "United States"},
                 "requirements": {"answer_ids": ["state"]}},
            ],
        }

    def rendered(self, *, changed=None, missing=None, extra=None):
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
        if changed is not None:
            row = next(row for row in pre_review if row["name"] == changed[0])
            row[changed[1]] = changed[2]
        if missing is not None:
            pre_review = [row for row in pre_review if row["name"] != missing]
        if extra is not None:
            pre_review.append(extra)
        return analyze_rendered_stages(pre_review, confirmation)

    def persist_preflight(self, fingerprint):
        with self.store.engine.begin() as connection:
            self.store._audit(connection, self.application["id"],
                              "APPLICATION_QUESTION_PREFLIGHT", {
                "result": "PASS", "reason": None,
                "profile_version": self.application["profile_version"],
                "document_version": self.application["document_version"],
                "route_id": self.application["route_id"], "missing": [],
                "metadata_fingerprint": fingerprint,
            })

    def reserve_attempt(self, request_id="form-classification-receipt-test"):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application["id"]).values(state="PREPARED"))
        attempt_id = start_attempt(
            self.store, self.application, self.route, self.documents,
            submit=True, request_id=request_id)["id"]
        self.store.transition(self.application["id"], ["PREPARED"], "FILLING")
        self.store.transition(self.application["id"], ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
        return attempt_id

    def record(self, attempt_id, fingerprint, *, form_valid=True,
               confirmation_form_valid=True, observed_analysis=None,
               application_id=None, route_id=None, profile_version=None,
               document_version=None):
        return record_form_classification_receipt(
            self.store, application_id=application_id or self.application["id"],
            attempt_id=attempt_id, route_id=route_id or self.application["route_id"],
            profile_version=profile_version or self.application["profile_version"],
            document_version=document_version or self.application["document_version"],
            questionnaire_sha256=fingerprint, form_valid=form_valid,
            confirmation_form_valid=confirmation_form_valid,
            expected_analysis=analyze_visible_questionnaire(self.questionnaire()),
            observed_analysis=observed_analysis or self.rendered(),
        )

    def receipts(self, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application["id"],
                m.audit.c.action == ACTION)).scalars())

    def test_two_stage_receipt_is_attempt_bound_replay_safe_and_survives_reopen(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = self.rendered()
        self.assertEqual(classification_result(expected, observed), "PASS")
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt()

        self.assertTrue(self.record(attempt_id, fingerprint))
        self.assertTrue(self.record(attempt_id, fingerprint))
        rows = self.receipts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result"], "PASS")
        self.assertEqual(rows[0]["attempt_id"], attempt_id)
        self.assertEqual(rows[0]["route_id"], self.application["route_id"])
        self.assertEqual(rows[0]["questionnaire_sha256"], fingerprint)
        self.assertEqual(set(rows[0]), {
            "schema_version", "application_id", "attempt_id", "route_id",
            "profile_version", "document_version", "input_sha256",
            "questionnaire_sha256", "result",
        })
        serialized = str(rows[0])
        for forbidden in ("name", "email", "supporting", "reviewed", "confirmed",
                          "fixture_question", "United States"):
            self.assertNotIn(forbidden, serialized)
        self.store.engine.dispose()
        reopened = type(self.store)(f"sqlite:///{(self.fixture.root / 'test.db').as_posix()}")
        try:
            self.assertEqual(self.receipts(reopened), rows)
        finally:
            reopened.engine.dispose()

    def test_changed_missing_or_unexpected_rendered_controls_never_mint_pass(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt("form-classification-mismatch")

        for changed in (
                self.rendered(changed=("cover", "input_type", "text")),
                self.rendered(missing="email"),
                self.rendered(extra={"name": "unexpected", "tag": "input",
                                     "input_type": "text", "required": False,
                                     "multiple": False})):
            self.assertEqual(classification_result(expected, changed), "REVIEW_REQUIRED")
            self.assertFalse(self.record(attempt_id, fingerprint, observed_analysis=changed))
        self.assertEqual(self.receipts(), [])

    def test_malformed_stale_unbound_and_invalid_stage_evidence_fails_closed(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt("form-classification-invalid-evidence")

        malformed = dict(questionnaire)
        malformed["questions"] = list(questionnaire["questions"][:-1])
        self.assertEqual(analyze_visible_questionnaire(malformed)["status"], "UNKNOWN")
        self.assertFalse(self.record(attempt_id, fingerprint, observed_analysis={"status": "UNKNOWN"}))
        self.assertFalse(self.record(attempt_id, "0" * 64))
        self.assertFalse(self.record(attempt_id, fingerprint, form_valid=False))
        self.assertFalse(self.record(attempt_id, fingerprint, confirmation_form_valid=False))
        self.assertFalse(self.record(attempt_id, fingerprint, route_id="wrong-route"))
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     document_version=self.application["document_version"] + 1))
        self.assertFalse(self.record(attempt_id, fingerprint, profile_version="stale-profile"))
        other_job = next(job for job in self.store.jobs("fixture")
                         if job["id"] != self.application["job_id"])
        other_application_id = prepare(self.store, other_job["id"], "fixture", self.fixture.root)
        with self.store.engine.connect() as connection:
            other_application = self.store.application(other_application_id)
            other_route_id = connection.execute(select(m.routes.c.id).where(
                m.routes.c.id == other_application["route_id"])).scalar_one()
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     application_id=other_application_id, route_id=other_route_id))
        self.assertEqual(self.receipts(), [])

    def test_unresolved_required_question_in_preflight_never_mints_pass_receipt(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        self.persist_preflight(fingerprint)
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application["id"],
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ).order_by(
                m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)
            ).mappings().one())
            payload = {
                **row["payload"],
                "result": "PASS",
                "missing": [{"question_id": "remote", "question": "Remote work"}],
                "answer_review": [{
                    "question_id": "remote", "fingerprint": "0" * 64,
                    "reason": "UNKNOWN_ANSWER", "review_required": True,
                }],
            }
            connection.execute(update(m.audit).where(
                m.audit.c.id == row["id"]).values(payload=payload))
        attempt_id = self.reserve_attempt("form-classification-unresolved")
        self.assertFalse(self.record(attempt_id, fingerprint))
        self.assertEqual(self.receipts(), [])


if __name__ == "__main__":
    unittest.main()
