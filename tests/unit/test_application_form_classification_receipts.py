"""Value-free, exact-scope form classification receipt tests."""

import unittest

from sqlalchemy import select
from sqlalchemy import update

from packages.persistence import models as m
from services.applications.attempt_history import start_attempt
from services.applications.form_analysis import analyze_controls
from services.applications.form_classification_receipts import (
    ACTION, analyze_visible_questionnaire, classification_result,
    record_form_classification_receipt,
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
                    url="https://mock-ats.example/jobs/" +
                    application["job_id"]))
        self.application = self.store.application(self.fixture.application_id)
        with self.store.engine.connect() as connection:
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == self.application["route_id"])).mappings().one())
            self.documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application["id"],
                m.documents.c.version == self.application["document_version"],
            )).mappings()]

    def reserve_attempt(self, request_id="form-classification-receipt-test"):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application["id"]).values(state="PREPARED"))
        attempt_id = start_attempt(
            self.store, self.application, self.route, self.documents,
            submit=True, request_id=request_id)["id"]
        self.store.transition(self.application["id"], ["PREPARED"], "READY_TO_SUBMIT",
                              "VALIDATE")
        return attempt_id

    def questionnaire(self, *, label="Email"):
        return {
            "provider": self.route["provider"], "tenant": self.route["tenant"],
            "requisition": self.route["requisition"], "revision": 1,
            "questions": [
                {"id": "email", "label": label,
                 "required": False},
                {"id": "hidden_scaffold", "label": "Internal field",
                 "required": False, "type": "text", "visible": False},
                {"id": "disabled_scaffold", "label": "Disabled field",
                 "required": False, "type": "text", "disabled": True},
            ],
        }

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

    def record(self, attempt_id, fingerprint, *, form_valid=True,
               application_id=None, route_id=None, profile_version=None,
               document_version=None, expected_analysis=None, observed_analysis=None):
        questionnaire = self.questionnaire()
        expected_analysis = (analyze_visible_questionnaire(questionnaire)
                             if expected_analysis is None else expected_analysis)
        observed_analysis = (analyze_controls([{
            "tag": "input", "name": "email", "input_type": "email",
        }]) if observed_analysis is None else observed_analysis)
        return record_form_classification_receipt(
            self.store, application_id=application_id or self.application["id"],
            attempt_id=attempt_id, route_id=route_id or self.application["route_id"],
            profile_version=(profile_version or self.application["profile_version"]),
            document_version=(document_version or self.application["document_version"]),
            questionnaire_sha256=fingerprint, form_valid=form_valid,
            expected_analysis=expected_analysis,
            observed_analysis=observed_analysis,
        )

    def receipts(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application["id"],
                m.audit.c.action == ACTION)).scalars())

    def test_current_deterministic_validation_creates_one_replay_safe_scoped_receipt(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = analyze_controls([{
            "tag": "input", "name": "email", "input_type": "email",
        }])
        self.assertEqual(classification_result(expected, observed), "PASS")
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt()

        self.assertTrue(self.record(attempt_id, fingerprint))
        self.assertTrue(self.record(attempt_id, fingerprint))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application["id"]).values(state="SUBMITTING"))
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
        self.store.engine.dispose()
        reopened = type(self.store)(
            f"sqlite:///{(self.fixture.root / 'test.db').as_posix()}")
        try:
            with reopened.engine.connect() as connection:
                after_reopen = list(connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application["id"],
                    m.audit.c.action == ACTION)).scalars())
        finally:
            reopened.engine.dispose()
        self.assertEqual(after_reopen, rows)

    def test_rendered_control_mismatch_never_mints_pass_receipt(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        changed_render = analyze_controls([{
            "tag": "input", "name": "other_email", "input_type": "email",
        }])
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt("form-classification-rendered-mismatch")

        self.assertEqual(classification_result(expected, changed_render), "REVIEW_REQUIRED")
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     observed_analysis=changed_render))
        self.assertEqual(self.receipts(), [])

    def test_unknown_malformed_stale_and_unbound_evidence_cannot_pass(self):
        questionnaire = self.questionnaire()
        fingerprint = questionnaire_fingerprint(questionnaire)
        expected = analyze_visible_questionnaire(questionnaire)
        observed = analyze_controls([{
            "tag": "input", "name": "email", "input_type": "email",
        }])
        self.persist_preflight(fingerprint)
        attempt_id = self.reserve_attempt()

        self.assertEqual(classification_result(
            expected, {"status": "UNKNOWN", "fields": []}),
                         "REVIEW_REQUIRED")
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     observed_analysis={"status": "UNKNOWN", "fields": []}))
        self.assertFalse(self.record(attempt_id, "0" * 64))
        self.assertFalse(self.record("f" * 32, fingerprint))
        self.assertFalse(self.record(attempt_id, fingerprint, form_valid=False))
        self.assertFalse(self.record(attempt_id, fingerprint, route_id="wrong-route"))
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     document_version=self.application["document_version"] + 1))
        self.assertFalse(self.record(attempt_id, fingerprint, profile_version="stale-profile"))
        other_job = next(job for job in self.store.jobs("fixture")
                         if job["id"] != self.application["job_id"])
        other_application_id = prepare(
            self.store, other_job["id"], "fixture", self.fixture.root)
        self.store.transition(other_application_id, ["PREPARED"], "READY_TO_SUBMIT")
        with self.store.engine.connect() as connection:
            other_application = self.store.application(other_application_id)
            other_route_id = connection.execute(select(m.routes.c.id).where(
                m.routes.c.id == other_application["route_id"])).scalar_one()
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     application_id=other_application_id,
                                     route_id=other_route_id))
        self.assertFalse(self.record(attempt_id, "not-a-fingerprint"))
        self.assertFalse(self.record(attempt_id, fingerprint,
                                     observed_analysis={
                                         "status": "PASS", "fields": [{
                                             "index": 0, "tag": "input",
                                             "id": None, "name": "email",
                                             "input_type": "email", "ambiguous": True,
                                             "semantic_classification": "standard",
                                             "semantic_field_id": "email",
                                             "sensitivity": "STANDARD",
                                         }],
                                     }))
        self.assertEqual(classification_result(expected, observed), "PASS")
        self.assertEqual(self.receipts(), [])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"]).values(
                    url="https://mock-ats.example/jobs/changed"))
        self.assertFalse(self.record(attempt_id, fingerprint))
        self.assertEqual(self.receipts(), [])


if __name__ == "__main__":
    unittest.main()
