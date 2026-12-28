"""MJ-REQ-107: a withdrawn legal answer stays contained when an attempt resumes.

The save/reload/withdraw browser fixture covers the profile controls themselves.
These isolated SQLite unit cases cover the remaining application-attempt path:
after a synthetic legally significant answer is withdrawn into a new profile
version, stale resume readback and admission refuse it, and a refreshed
application attempt cannot pass legal preflight from the withdrawn value.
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
from tests.integration.test_spine import PROFILE


PROFILE_ID = "fixture"
APPLICATION_ID = "synthetic-legal-withdrawal-application"
ROUTE_ID = "route-fixture"
QUESTION_ID = "legal-withdrawal-question"
QUESTION = "Have you ever been convicted of a felony?"
ANSWER_ID = "synthetic-withdrawn-legal-answer"
MARKER = "SYNTHETIC_WITHDRAWN_LEGAL_ANSWER_DO_NOT_ECHO"
FORM_FINGERPRINT = "a" * 64
ROUTE = {
    "id": ROUTE_ID,
    "provider": "mock-ats",
    "tenant": "example",
    "requisition": "B",
    "url": "http://127.0.0.1:1/ats/apply/B",
}


def legal_form(answer_id=None):
    if answer_id is None:
        requirements = {"profile_paths": ["preferences.criminal_history_attestation"]}
    else:
        requirements = {"answer_ids": [answer_id]}
    return {
        "provider": "mock-ats",
        "tenant": "example",
        "requisition": "B",
        "revision": 1,
        "questions": [{
            "id": QUESTION_ID,
            "label": QUESTION,
            "required": True,
            "requirements": requirements,
        }],
    }


class LegalWithdrawnAnswerResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-legal-withdrawal-resume-",
        )
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(root / 'withdrawal.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")

    def seed_application(self, profile_version, *, document_version=1):
        with self.store.engine.begin() as connection:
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
                "document_version": document_version,
                "confirmation": None,
                "created_at": "2026-12-27T00:00:00+00:00",
                "submitted_at": None,
            })

    def resume_to_profile_version(self, profile):
        """Model the explicit reprepare pin move to the current profile revision."""
        application = self.store.application(APPLICATION_ID)
        self.assertNotEqual(application["profile_version"], profile["version"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == APPLICATION_ID,
            ).values(
                profile_version=profile["version"],
                document_version=application["document_version"] + 1,
            ))
        return self.store.application(APPLICATION_ID)

    def assert_no_marker(self, *values):
        for value in values:
            self.assertNotIn(MARKER, json.dumps(value, default=str))

    def persist_current_preflight(self, result):
        application = self.store.application(APPLICATION_ID)
        result = dict(result)
        result["document_version"] = application["document_version"]
        persist_preflight(self.store, APPLICATION_ID, result)
        stored = latest_preflight(self.store, APPLICATION_ID)
        self.assertTrue(stored["is_current"])
        return stored

    def application_audit_payloads(self):
        with self.store.engine.connect() as connection:
            return [row["payload"] for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == APPLICATION_ID,
            )).mappings()]

    def test_withdrawn_saved_legal_answer_is_not_reused_by_resumed_attempt(self):
        profile = deepcopy(PROFILE)
        profile["answers"] = [{
            "id": ANSWER_ID,
            "question": QUESTION,
            "text": MARKER,
            "source": "Synthetic unit fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        }]
        self.store.save_profile(profile)
        before = self.store.profile(PROFILE_ID)
        self.seed_application(before["version"])
        stored = self.persist_current_preflight({
            "result": "UNKNOWN",
            "reason": "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            "observed_at": "2026-12-27T00:01:00Z",
            "profile_version": before["version"],
            "route_id": ROUTE_ID,
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "B",
            "metadata_fingerprint": FORM_FINGERPRINT,
            "mappings": [],
            "missing": [{"question_id": QUESTION_ID, "question": QUESTION}],
        })
        self.assert_no_marker(stored)
        review = read_review(self.store, PROFILE_ID, APPLICATION_ID, QUESTION_ID)
        self.assertEqual(review["profile_version"], before["version"])
        self.assertIn(ANSWER_ID, {row["id"] for row in review["answer_bank"]})
        resume = {
            "request_id": "resume-withdrawn-legal-answer",
            "question_id": QUESTION_ID,
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            "answer_id": ANSWER_ID,
            "expected_profile_version": review["profile_version"],
        }

        withdrawn = self.store.profile(PROFILE_ID)
        withdrawn["answers"] = []
        self.store.save_profile(withdrawn)
        after = self.store.profile(PROFILE_ID)
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual(after["answers"], [])
        self.assertNotIn(MARKER, json.dumps(after))

        with self.assertRaises(AttemptConflict) as read_error:
            read_review(self.store, PROFILE_ID, APPLICATION_ID, QUESTION_ID)
        self.assertEqual(read_error.exception.code, "APPLICATION_ANSWER_REVIEW_STALE")
        with self.assertRaises(AttemptConflict) as admit_error:
            admit_resume(self.store, PROFILE_ID, APPLICATION_ID, resume)
        self.assertEqual(admit_error.exception.code, "APPLICATION_ANSWER_REVIEW_STALE")
        self.assertEqual(self.store.count("worker_operations"), 0)
        stale = latest_preflight(self.store, APPLICATION_ID)
        self.assertFalse(stale["is_current"])
        self.assertEqual(stale["result"], "UNKNOWN")
        self.assert_no_marker(stale)

        current_application = self.resume_to_profile_version(after)
        refreshed = build_preflight_result(
            after,
            ROUTE,
            legal_form(ANSWER_ID),
            {"resume", "cover-letter"},
            application_id=APPLICATION_ID,
        )
        self.assertEqual(refreshed["result"], "UNKNOWN")
        self.assertEqual(refreshed["reason"], "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
        self.assertEqual(refreshed["mappings"], [])
        self.assert_no_marker(refreshed)
        self.assertEqual(
            [row["question_id"] for row in refreshed["missing"]],
            [QUESTION_ID],
        )
        resumed_preflight = self.persist_current_preflight(refreshed)
        self.assertEqual(resumed_preflight["profile_version"], after["version"])
        self.assertEqual(resumed_preflight["document_version"],
                         current_application["document_version"])
        self.assert_no_marker(resumed_preflight)

        resumed_review = read_review(self.store, PROFILE_ID, APPLICATION_ID, QUESTION_ID)
        self.assertEqual(resumed_review["profile_version"], after["version"])
        self.assertEqual(resumed_review["answer_bank"], [])
        self.assert_no_marker(resumed_review, self.application_audit_payloads())
        with self.assertRaises(AttemptConflict) as withdrawn_error:
            admit_resume(self.store, PROFILE_ID, APPLICATION_ID, {
                **resume,
                "question_fingerprint": resumed_review["question"]["fingerprint"],
                "form_fingerprint": resumed_review["form_fingerprint"],
                "expected_profile_version": after["version"],
            })
        self.assertEqual(withdrawn_error.exception.code, "APPLICATION_ANSWER_NOT_APPROVED")
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assert_no_marker(self.application_audit_payloads())

    def test_withdrawn_explicit_legal_value_cannot_pass_resumed_preflight(self):
        profile = deepcopy(PROFILE)
        profile["preferences"] = {
            **profile.get("preferences", {}),
            "criminal_history_attestation": MARKER,
        }
        self.store.save_profile(profile)
        before = self.store.profile(PROFILE_ID)
        self.assertEqual(before["preferences"]["criminal_history_attestation"], MARKER)
        self.seed_application(before["version"])
        initial = build_preflight_result(
            before,
            ROUTE,
            legal_form(),
            {"resume", "cover-letter"},
            application_id=APPLICATION_ID,
        )
        self.assertEqual(initial["result"], "PASS")
        self.assertEqual(initial["profile_version"], before["version"])
        self.assertEqual(
            initial["mappings"][0]["profile_paths"],
            ["preferences.criminal_history_attestation"],
        )
        self.assert_no_marker(initial)
        initial_stored = self.persist_current_preflight(initial)
        self.assertEqual(initial_stored["result"], "PASS")
        self.assert_no_marker(initial_stored)

        withdrawn = self.store.profile(PROFILE_ID)
        withdrawn["preferences"]["criminal_history_attestation"] = "   "
        self.store.save_profile(withdrawn)
        after = self.store.profile(PROFILE_ID)
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual(after["preferences"]["criminal_history_attestation"], "")
        self.assertNotIn(MARKER, json.dumps(after))
        stale = latest_preflight(self.store, APPLICATION_ID)
        self.assertFalse(stale["is_current"])
        self.assertEqual(stale["result"], "PASS")
        self.assert_no_marker(stale)

        self.resume_to_profile_version(after)
        refreshed = build_preflight_result(
            after,
            ROUTE,
            legal_form(),
            {"resume", "cover-letter"},
            application_id=APPLICATION_ID,
        )
        self.assertEqual(refreshed["result"], "UNKNOWN")
        self.assertEqual(refreshed["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
        self.assertEqual(refreshed["mappings"], [])
        self.assertEqual(
            [row["question_id"] for row in refreshed["missing"]],
            [QUESTION_ID],
        )
        self.assert_no_marker(refreshed)
        resumed_preflight = self.persist_current_preflight(refreshed)
        self.assertEqual(resumed_preflight["profile_version"], after["version"])
        self.assertEqual(resumed_preflight["result"], "UNKNOWN")
        self.assertEqual(resumed_preflight["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
        self.assert_no_marker(resumed_preflight, self.application_audit_payloads())

        review = read_review(self.store, PROFILE_ID, APPLICATION_ID, QUESTION_ID)
        self.assertEqual(review["profile_version"], after["version"])
        self.assert_no_marker(review)
        self.assertEqual(self.store.count("worker_operations"), 0)


if __name__ == "__main__":
    unittest.main()
