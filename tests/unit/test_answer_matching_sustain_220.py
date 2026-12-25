"""Sustained API-boundary coverage for MJ-REQ-219 answer matching."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.application_answer_matching import (
    create_application_answer_matching_router,
)
from services.answers.review import assess_answer_review
from services.documents.tailor import target_fingerprint


POLICY = {
    "minimum_saved_answer_confidence": 80,
    "minimum_question_match_confidence": 0.75,
}
from tests.answer_approval_fixtures import approvals_for


class MemoryStore:
    """Small deterministic store implementing the production route's read API."""

    def __init__(self, answers):
        self.answers = deepcopy(answers)
        self.job_row = {
            "id": "job-synthetic",
            "title": "Synthetic role",
            "skills": [],
            "responsibilities": [],
            "description": "Synthetic fixture only",
        }
        self.application_row = {
            "id": "application-synthetic",
            "profile_id": "profile-synthetic",
            "job_id": "job-synthetic",
        }

    def profile(self, profile_id):
        if profile_id == "other-profile":
            return {
                "id": profile_id,
                "version": 1,
                "answers": [approved_answer(
                    "other-profile-canary",
                    "How many years of experience?",
                    "Other profile private synthetic canary value",
                )],
            }
        if profile_id != "profile-synthetic":
            from sqlalchemy.exc import NoResultFound
            raise NoResultFound()
        return {"id": profile_id, "version": 1, "answers": deepcopy(self.answers)}

    def application(self, application_id):
        if application_id != self.application_row["id"]:
            from sqlalchemy.exc import NoResultFound
            raise NoResultFound()
        return dict(self.application_row)

    def job(self, job_id, profile_id):
        if (job_id != self.job_row["id"]
                or profile_id not in {"profile-synthetic", "other-profile"}):
            from sqlalchemy.exc import NoResultFound
            raise NoResultFound()
        return dict(self.job_row)


def approved_answer(answer_id, question, text="Synthetic approved answer"):
    return {
        "id": answer_id,
        "question": question,
        "text": text,
        "source": "Synthetic test fixture",
        "verified": True,
        "user_approved": True,
        "confidence": 95,
    }


class AnswerMatchingApiSustain220Tests(unittest.TestCase):
    def setUp(self):
        self.answers = [
            approved_answer("exact", "How many years of experience do you have with Python?"),
            approved_answer("normalized", "HOW MANY YEARS OF EXPERIENCE DO YOU HAVE WITH PYTHON!"),
            approved_answer("fuzzy", "How many years of professional experience have you had with Python, please?"),
            approved_answer("semantic", "Which programming languages have you used?"),
            approved_answer("conflict", "How many years of professional experience have you had with Python?", "A different synthetic experience answer"),
            approved_answer("sensitive", "Do you have a medical condition?", "synthetic only"),
        ]
        self.store = MemoryStore(self.answers)
        app = FastAPI()
        app.include_router(create_application_answer_matching_router(self.store))
        self.client = TestClient(app)
        self.url = (
            "/profiles/profile-synthetic/applications/application-synthetic/"
            "answers/match"
        )
        asked = ("How many years of experience do you have with Python?", "how many years of experience do you have with python.",
                 "How many years of professional experience have you had with Python?",
                 "What coding languages have you worked with?")
        self.patches = (
            # The user has approved each saved text for the questions asked here.
            patch(
                "apps.api.application_answer_matching.active_answer_approvals",
                side_effect=lambda store, profile: approvals_for(profile["answers"], *asked),
            ),
            patch(
                "apps.api.application_answer_matching.answer_service."
                "get_answer_confidence_policy",
                return_value=POLICY,
            ),
            patch(
                "apps.api.application_answer_matching.list_stories",
                return_value=[],
            ),
        )
        for mocked in self.patches:
            mocked.start()

    def tearDown(self):
        for mocked in reversed(self.patches):
            mocked.stop()
        self.client.close()

    def test_exact_normalized_fuzzy_and_semantic_methods_use_real_route(self):
        cases = (
            ("How many years of experience do you have with Python?", "EXACT_NORMALIZATION"),
            ("how many years of experience do you have with python.", "EXACT_NORMALIZATION"),
            (
                "How many years of professional experience have you had with Python?",
                "FUZZY",
            ),
            (
                "What coding languages have you worked with?",
                "CURATED_SEMANTIC",
            ),
        )
        for question, expected_method in cases:
            with self.subTest(method=expected_method, question=question):
                selected = {
                    "EXACT_NORMALIZATION": self.answers[0],
                    "FUZZY": self.answers[2],
                    "CURATED_SEMANTIC": self.answers[3],
                }[expected_method]
                self.store.answers = [deepcopy(selected)]
                response = self.client.post(self.url, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["review_gate"]["review_required"])
                self.assertEqual(body["review_gate"]["reason"], "REVIEW_REQUIRED")
                self.assertTrue(body["candidates"])
                self.assertTrue(all(item["method"] == expected_method
                                    for item in body["candidates"]))
                self.assertTrue(all(item["review_required"] is True
                                    for item in body["candidates"]))
                self.assertTrue(all(item["verified"] and item["user_approved"]
                                    for item in body["candidates"]))

    def test_conflicting_answers_fail_closed_without_disclosing_either_value(self):
        self.store.answers = [
            approved_answer(
                "shared", "How many years of professional experience have you had with Python, please?",
                "shared synthetic experience answer",
            ),
            approved_answer(
                "conflict", "How many years of professional experience have you had with Python?",
                "different synthetic experience answer",
            ),
        ]
        response = self.client.post(self.url, json={
            "question": "How many years of professional experience have you had with Python?",
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["review_gate"]["reason"], "CONFLICTING_ANSWERS")
        self.assertEqual(body["candidates"], [])
        self.assertNotIn("shared synthetic experience answer", response.text)
        self.assertNotIn("different synthetic experience answer", response.text)

    def test_real_review_gate_rejects_duplicate_ids_and_stale_fingerprint(self):
        question = "How many years of professional experience have you had with Python?"
        duplicate_ids = [
            approved_answer("duplicate", question, "One synthetic value"),
            approved_answer("duplicate", question, "Another synthetic value"),
        ]
        duplicate_review = assess_answer_review(question, duplicate_ids, POLICY)
        self.assertTrue(duplicate_review["review_required"])
        self.assertEqual(duplicate_review["reason"], "CONFLICTING_ANSWERS")
        self.assertEqual(duplicate_review["matches"], [])

        self.store.answers = [approved_answer("stable", question)]
        initial = self.client.post(self.url, json={"question": question})
        self.assertEqual(initial.status_code, 200, initial.text)
        fingerprint = initial.json()["review_gate"]["fingerprint"]
        self.assertRegex(fingerprint, r"^[0-9a-f]{64}$")

        stale = self.client.post(self.url, json={
            "question": question,
            "expected_fingerprint": "0" * 64,
        })
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertTrue(stale.json()["review_gate"]["review_required"])
        self.assertEqual(stale.json()["review_gate"]["reason"], "CHANGED_ANSWER")
        self.assertEqual(stale.json()["candidates"], [])

        fresh = self.client.post(self.url, json={
            "question": question,
            "expected_fingerprint": fingerprint,
        })
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertTrue(fresh.json()["review_gate"]["review_required"])
        self.assertEqual(fresh.json()["review_gate"]["reason"], "REVIEW_REQUIRED")
        self.assertEqual([item["answer_id"] for item in fresh.json()["candidates"]], ["stable"])

    def test_sensitive_prompt_is_rejected_without_echoing_saved_sensitive_answer(self):
        response = self.client.post(self.url, json={
            "question": "Do you have a medical condition?",
        })
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()["detail"]["code"],
            "ANSWER_MATCH_SENSITIVE_QUESTION",
        )
        self.assertNotIn("synthetic only", response.text)

    def test_work_authorization_paraphrases_route_to_explicit_review_only(self):
        self.store.answers = [approved_answer(
            "authorization", "Are you authorized to work in the US?", "true",
        )]
        response = self.client.post(self.url, json={
            "question": "Are you legally authorized for employment in the United States?",
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["review_gate"]["review_required"])
        self.assertEqual(body["review_gate"]["reason"], "SENSITIVE_QUESTION")
        self.assertEqual(body["candidates"], [])
        self.assertNotIn('"true"', response.text)

    def test_explicit_authorization_values_never_become_similarity_answers(self):
        question = "Are you authorized to work in the US?"
        for value in ("true", "false", "unknown"):
            with self.subTest(value=value):
                self.store.answers = [approved_answer("auth", question, value)]
                response = self.client.post(self.url, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["review_gate"]["review_required"])
                self.assertEqual(response.json()["candidates"], [])
                self.assertNotIn(f'"text":"{value}"', response.text)

    def test_missing_and_explicit_false_both_require_review_without_disclosure(self):
        question = "Are you authorized to work in the US?"
        cases = (
            ("missing", []),
            ("explicit-false", [approved_answer("auth-false", question, "false")]),
        )
        for label, answers in cases:
            with self.subTest(value=label):
                self.store.answers = answers
                response = self.client.post(self.url, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body["review_gate"]["review_required"])
                self.assertEqual(body["review_gate"]["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(body["candidates"], [])
                self.assertNotIn('"false"', response.text)

    def test_negated_authorization_question_remains_review_gated(self):
        question = "Are you not authorized to work in the US?"
        self.store.answers = [approved_answer(
            "positive-auth", "Are you authorized to work in the US?", "true",
        )]
        response = self.client.post(self.url, json={"question": question})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["review_gate"]["review_required"])
        self.assertEqual(response.json()["review_gate"]["reason"], "SENSITIVE_QUESTION")
        self.assertEqual(response.json()["candidates"], [])
        self.assertNotIn('"true"', response.text)

    def test_country_mismatch_does_not_match_authorization_value(self):
        self.store.answers = [approved_answer(
            "canada-auth", "Are you authorized to work in Canada?", "true",
        )]
        response = self.client.post(self.url, json={
            "question": "Are you authorized to work in the US?",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["review_gate"]["review_required"])
        self.assertEqual(response.json()["candidates"], [])
        self.assertNotIn('"true"', response.text)

    def test_edited_authorization_value_rejects_stale_fingerprint(self):
        question = "Are you authorized to work in the US?"
        self.store.answers = [approved_answer("auth", question, "true")]
        initial = self.client.post(self.url, json={"question": question})
        self.assertEqual(initial.status_code, 200, initial.text)
        old_fingerprint = initial.json()["review_gate"]["fingerprint"]
        self.store.answers = [approved_answer("auth", question, "false")]

        stale = self.client.post(self.url, json={
            "question": question,
            "expected_fingerprint": old_fingerprint,
        })
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertTrue(stale.json()["review_gate"]["review_required"])
        self.assertEqual(stale.json()["review_gate"]["reason"], "CHANGED_ANSWER")
        self.assertEqual(stale.json()["candidates"], [])
        self.assertNotIn('"false"', stale.text)

    def test_conflicting_authorization_values_stay_review_required(self):
        question = "Are you authorized to work in the US?"
        self.store.answers = [
            approved_answer("auth-yes", question, "true"),
            approved_answer("auth-no", "Are you legally authorized for employment in the United States?", "false"),
        ]
        response = self.client.post(self.url, json={"question": question})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["review_gate"]["review_required"])
        self.assertEqual(response.json()["candidates"], [])
        self.assertNotIn('"true"', response.text)
        self.assertNotIn('"false"', response.text)

    def test_sponsorship_is_not_work_authorization_and_remains_rejected(self):
        response = self.client.post(self.url, json={
            "question": "Will you now or in the future require sponsorship?",
        })
        self.assertEqual(response.status_code, 422, response.text)

    def test_other_legal_prompts_route_to_human_review_without_answer_values(self):
        cases = (
            ("sponsorship", "Will you now or in the future require sponsorship?"),
            ("conflict", "Do you have any conflict of interest to disclose?"),
            ("non-compete", "Are you subject to a non-compete obligation?"),
            ("salary", "What are your salary expectations?"),
        )
        for label, question in cases:
            with self.subTest(category=label):
                response = self.client.post(self.url, json={"question": question})
                self.assertEqual(response.status_code, 422, response.text)
                detail = response.json()["detail"]
                self.assertEqual(detail["code"], "ANSWER_MATCH_SENSITIVE_QUESTION")
                self.assertTrue(detail["review_gate"]["review_required"])
                self.assertEqual(detail["review_gate"]["reason"], "SENSITIVE_QUESTION")
                self.assertNotIn("synthetic", response.text)

    def test_invalid_payload_and_cross_profile_access_fail_closed(self):
        invalid = self.client.post(self.url, json={"question": " "})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        cross_profile = self.client.post(
            "/profiles/other-profile/applications/application-synthetic/answers/match",
            json={"question": "How many years of experience do you have with Python?"},
        )
        self.assertEqual(cross_profile.status_code, 404, cross_profile.text)
        self.assertNotIn("Other profile private synthetic canary value", cross_profile.text)
        self.assertNotIn("other-profile-canary", cross_profile.text)


if __name__ == "__main__":
    unittest.main()
