"""MJ-REQ-107: withdrawn explicit legal values refuse resume without echoing values.

These isolated synthetic SQLite cases parameterize all eight explicit
legal/salary profile fields. They use only synthetic rows and a mock ATS
questionnaire; no employer, provider, external legal data, or real application
submission is involved.
"""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.answer_resume import (
    AttemptConflict,
    admit_resume,
    read_review,
)
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
)


PROFILE_ID = "fixture"
APPLICATION_ID = "synthetic-legal-withdrawal-all-categories"
ROUTE_ID = "route-fixture"
QUESTION_ID = "legal-withdrawal-question"
UNSAVED_ANSWER_ID = "synthetic-withdrawn-legal-answer"
ROUTE = {
    "id": ROUTE_ID,
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "B",
    "url": "http://127.0.0.1:1/ats/apply/B",
}
BASE_PROFILE = {
    "id": PROFILE_ID,
    "name": "Alex Fixture",
    "email": "alex@example.test",
    "answers": [],
    "facts": [],
}
# field, canonical label, explicit value, withdrawal value, unsupported label
LEGAL_FIELDS = (
    (
        "work_authorization",
        "Are you legally authorized to work in the United States?",
        "SYNTHETIC_LEGAL_WITHDRAWN_WORK_AUTHORIZATION_MARKER",
        "",
        "Do you have legal eligibility for employment?",
    ),
    (
        "sponsorship_needs",
        "Will you require sponsorship?",
        "NOT_REQUIRED",
        "NOT_SPECIFIED",
        "Will the company sponsor your work visa?",
    ),
    (
        "salary_expectations",
        "What are your salary expectations?",
        "SYNTHETIC_LEGAL_WITHDRAWN_SALARY_EXPECTATIONS_MARKER",
        "",
        "What compensation range are you seeking?",
    ),
    (
        "criminal_history_attestation",
        "Have you ever been convicted of a felony?",
        "SYNTHETIC_LEGAL_WITHDRAWN_CRIMINAL_HISTORY_ATTESTATION_MARKER",
        "",
        "Have you been charged with a misdemeanor?",
    ),
    (
        "minimum_age_attestation",
        "Are you at least 18 years old?",
        "SYNTHETIC_LEGAL_WITHDRAWN_MINIMUM_AGE_ATTESTATION_MARKER",
        "",
        "Are you of legal working age?",
    ),
    (
        "conflict_of_interest_disclosure",
        "Do you have any conflicts of interest?",
        "SYNTHETIC_LEGAL_WITHDRAWN_CONFLICT_OF_INTEREST_DISCLOSURE_MARKER",
        "",
        "Do you have any outside financial interests that could compromise your objectivity?",
    ),
    (
        "legal_certifications",
        "Do you certify that the information provided is true and complete?",
        "SYNTHETIC_LEGAL_WITHDRAWN_LEGAL_CERTIFICATIONS_MARKER",
        "",
        "Do you have a legal certificate?",
    ),
    (
        "non_compete_obligations",
        "Are you currently subject to a non-compete agreement?",
        "SYNTHETIC_LEGAL_WITHDRAWN_NON_COMPETE_OBLIGATIONS_MARKER",
        "",
        "Are you subject to any employment restrictions after leaving?",
    ),
)


class LegalWithdrawalAllCategoriesTests(unittest.TestCase):
    def make_store(self, field):
        temporary = tempfile.TemporaryDirectory(
            prefix=f"mjobs-legal-withdrawal-{field}-",
        )
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        store = Store(f"sqlite:///{(root / 'withdrawal.db').as_posix()}")
        store.migrate()
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("FIXTURE")
        return store

    def save_profile(self, store, preferences):
        profile = deepcopy(BASE_PROFILE)
        profile["preferences"] = preferences
        store.save_profile(profile)
        return store.profile(PROFILE_ID)

    def seed_application(self, store, profile_version):
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-fixture",
                "name": "Fictional employer",
                "domain": "fictional.example",
            })
            upsert(connection, m.jobs, {
                "id": "job-fixture",
                "company_id": "company-fixture",
                "requisition": "job-fixture",
                "title": "Systems Administrator",
                "description": "Synthetic unit-test fixture.",
                "skills": [],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": "job-fixture",
                "company_id": "company-fixture",
                "provider": "mock-ats",
                "tenant": "example",
                "requisition": "B",
                "url": ROUTE["url"],
            })
            upsert(connection, m.applications, {
                "id": APPLICATION_ID,
                "job_id": "job-fixture",
                "route_id": ROUTE_ID,
                "profile_id": PROFILE_ID,
                "profile_version": profile_version,
                "state": "PREPARED",
                "target": "MOCK",
                "fact_ids": [],
                "trace": {},
                "document_version": 1,
                "confirmation": None,
                "created_at": "2026-12-27T00:00:00+00:00",
                "submitted_at": None,
            })

    @staticmethod
    def question(label, path):
        return {
            "id": QUESTION_ID,
            "label": label,
            "required": True,
            "requirements": {"profile_paths": [path]},
        }

    @classmethod
    def questionnaire(cls, label, path):
        return {
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "B",
            "revision": 1,
            "questions": [cls.question(label, path)],
        }

    def persist_current_preflight(self, store, result):
        application = store.application(APPLICATION_ID)
        result = dict(result)
        result["document_version"] = application["document_version"]
        persist_preflight(store, APPLICATION_ID, result)
        stored = latest_preflight(store, APPLICATION_ID)
        self.assertTrue(stored["is_current"])
        return stored

    def resume_to_profile_version(self, store, profile):
        """Model the explicit reprepare pin move to the current profile revision."""
        application = store.application(APPLICATION_ID)
        self.assertNotEqual(application["profile_version"], profile["version"])
        with store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == APPLICATION_ID,
            ).values(
                profile_version=profile["version"],
                document_version=application["document_version"] + 1,
            ))
        return store.application(APPLICATION_ID)

    def application_audit_payloads(self, store):
        with store.engine.connect() as connection:
            return [row["payload"] for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == APPLICATION_ID,
            )).mappings()]

    @staticmethod
    def assert_no_echo(test, values, *documents):
        serialized = json.dumps(documents, default=str)
        for value in values:
            if not value:
                continue
            test.assertNotIn(value, serialized)

    def test_each_explicit_field_withdrawal_refuses_stale_resume_without_echo(self):
        for field, label, value, withdrawn_value, _unsupported in LEGAL_FIELDS:
            path = f"preferences.{field}"
            with self.subTest(field=field):
                store = self.make_store(field)
                before = self.save_profile(store, {field: value})
                self.assertEqual(before["preferences"][field], value)
                self.seed_application(store, before["version"])

                initial = build_preflight_result(
                    before,
                    ROUTE,
                    self.questionnaire(label, path),
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(initial["result"], "PASS")
                self.assertEqual(initial["profile_version"], before["version"])
                self.assertEqual(
                    initial["mappings"][0]["profile_paths"],
                    [path],
                )
                self.assert_no_echo(self, [value], initial)
                initial_stored = self.persist_current_preflight(store, initial)
                self.assertEqual(initial_stored["result"], "PASS")
                self.assert_no_echo(self, [value], initial_stored)

                initial_review = read_review(
                    store, PROFILE_ID, APPLICATION_ID, QUESTION_ID,
                )
                self.assertEqual(initial_review["profile_version"], before["version"])
                self.assertEqual(initial_review["answer_bank"], [])
                self.assert_no_echo(self, [value], initial_review)
                resume = {
                    "request_id": "resume-withdrawn-legal-profile-value",
                    "question_id": QUESTION_ID,
                    "question_fingerprint": initial_review["question"]["fingerprint"],
                    "form_fingerprint": initial_review["form_fingerprint"],
                    "answer_id": UNSAVED_ANSWER_ID,
                    "expected_profile_version": initial_review["profile_version"],
                }

                withdrawn = store.profile(PROFILE_ID)
                withdrawn["preferences"][field] = withdrawn_value
                store.save_profile(withdrawn)
                after = store.profile(PROFILE_ID)
                self.assertNotEqual(after["version"], before["version"])
                self.assertEqual(after["preferences"][field], withdrawn_value)
                self.assert_no_echo(self, [value], after)

                stale = latest_preflight(store, APPLICATION_ID)
                self.assertFalse(stale["is_current"])
                self.assertEqual(stale["result"], "PASS")
                self.assert_no_echo(self, [value], stale)

                with self.assertRaises(AttemptConflict) as read_error:
                    read_review(store, PROFILE_ID, APPLICATION_ID, QUESTION_ID)
                self.assertEqual(
                    read_error.exception.code,
                    "APPLICATION_ANSWER_REVIEW_STALE",
                )
                with self.assertRaises(AttemptConflict) as admit_error:
                    admit_resume(store, PROFILE_ID, APPLICATION_ID, resume)
                self.assertEqual(
                    admit_error.exception.code,
                    "APPLICATION_ANSWER_REVIEW_STALE",
                )
                self.assertEqual(store.count("worker_operations"), 0)

                current_application = self.resume_to_profile_version(store, after)
                refreshed = build_preflight_result(
                    after,
                    ROUTE,
                    self.questionnaire(label, path),
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(refreshed["result"], "UNKNOWN")
                self.assertEqual(
                    refreshed["reason"],
                    "LEGAL_PROFILE_VALUE_UNAVAILABLE",
                )
                self.assertEqual(refreshed["mappings"], [])
                self.assertEqual(
                    [row["question_id"] for row in refreshed["missing"]],
                    [QUESTION_ID],
                )
                self.assertEqual(refreshed["profile_version"], after["version"])
                self.assert_no_echo(self, [value], refreshed)

                resumed_preflight = self.persist_current_preflight(store, refreshed)
                self.assertEqual(resumed_preflight["result"], "UNKNOWN")
                self.assertEqual(
                    resumed_preflight["reason"],
                    "LEGAL_PROFILE_VALUE_UNAVAILABLE",
                )
                self.assertEqual(
                    resumed_preflight["profile_version"],
                    after["version"],
                )
                self.assertEqual(
                    resumed_preflight["document_version"],
                    current_application["document_version"],
                )
                self.assert_no_echo(self, [value], resumed_preflight)

                resumed_review = read_review(
                    store, PROFILE_ID, APPLICATION_ID, QUESTION_ID,
                )
                self.assertEqual(resumed_review["profile_version"], after["version"])
                self.assertEqual(resumed_review["answer_bank"], [])
                self.assertEqual(
                    resumed_review["question"]["reason"],
                    "LEGAL_PROFILE_VALUE_UNAVAILABLE",
                )
                self.assert_no_echo(self, [value], resumed_review)
                with self.assertRaises(AttemptConflict) as withdrawn_error:
                    admit_resume(store, PROFILE_ID, APPLICATION_ID, {
                        **resume,
                        "question_fingerprint": resumed_review["question"]["fingerprint"],
                        "form_fingerprint": resumed_review["form_fingerprint"],
                        "expected_profile_version": after["version"],
                    })
                self.assertEqual(
                    withdrawn_error.exception.code,
                    "APPLICATION_ANSWER_NOT_APPROVED",
                )
                self.assertEqual(store.count("worker_operations"), 0)
                self.assert_no_echo(
                    self,
                    [value],
                    self.application_audit_payloads(store),
                )

    def test_missing_unsupported_or_mismapped_legal_values_never_pass_or_echo(self):
        for field, label, value, withdrawn_value, unsupported in LEGAL_FIELDS:
            path = f"preferences.{field}"
            other_field = next(
                other for other, *_rest in LEGAL_FIELDS if other != field
            )
            other_path = f"preferences.{other_field}"
            with self.subTest(field=field):
                store = self.make_store(field)

                missing = self.save_profile(store, {field: withdrawn_value})
                missing_result = build_preflight_result(
                    missing,
                    ROUTE,
                    self.questionnaire(label, path),
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(missing_result["result"], "UNKNOWN")
                self.assertEqual(
                    missing_result["reason"],
                    "LEGAL_PROFILE_VALUE_UNAVAILABLE",
                )
                self.assertEqual(missing_result["mappings"], [])
                self.assertEqual(
                    [row["question_id"] for row in missing_result["missing"]],
                    [QUESTION_ID],
                )
                self.assert_no_echo(
                    self,
                    [value, withdrawn_value],
                    missing_result,
                )

                explicit = self.save_profile(store, {field: value})
                unsupported_result = build_preflight_result(
                    explicit,
                    ROUTE,
                    self.questionnaire(unsupported, path),
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(unsupported_result["result"], "UNKNOWN")
                self.assertIn(unsupported_result["reason"], {
                    "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                    "UNMAPPED_REQUIRED_QUESTION",
                })
                self.assertEqual(unsupported_result["mappings"], [])
                self.assert_no_echo(self, [value], unsupported_result)

                preferences = {
                    legal_field: explicit_value
                    for legal_field, _label, explicit_value, _withdraw, _bad
                    in LEGAL_FIELDS
                }
                configured = self.save_profile(store, preferences)
                mismapped_result = build_preflight_result(
                    configured,
                    ROUTE,
                    self.questionnaire(label, other_path),
                    {"resume", "cover-letter"},
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(mismapped_result["result"], "UNKNOWN")
                self.assertIn(mismapped_result["reason"], {
                    "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                    "UNMAPPED_REQUIRED_QUESTION",
                })
                self.assertEqual(mismapped_result["mappings"], [])
                self.assert_no_echo(
                    self,
                    list(preferences.values()),
                    mismapped_result,
                )


if __name__ == "__main__":
    unittest.main()
