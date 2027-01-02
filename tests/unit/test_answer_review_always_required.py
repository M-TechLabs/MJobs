"""MJ-REQ-105 decision: always ask for review; no automatic reuse on any path."""
import unittest

from services.answers.review import (
    assess_answer_review,
    is_review_sensitive_question,
)
from services.applications.mock_answer_bindings import bind_mock_answer_slots
from services.documents.answer_auto_reuse import (
    classify_auto_reuse_question,
    is_auto_reuse_question,
    is_automatic_fact_allowed,
    is_automatic_question_allowed,
    is_safe_auto_reuse_answer,
)
from services.documents.answer_approvals import question_key
from services.documents.answer_confidence import (
    DEFAULT_TIER_THRESHOLDS,
    generated_factual_confidence,
    saved_match_confidence,
)
from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    match_answer_question,
)
from services.documents.generated_answers import propose_generated_factual_answer
from tests.answer_approval_fixtures import approvals_for


def answer(answer_id, question, text="Synthetic safe answer"):
    return {
        "id": answer_id,
        "question": question,
        "text": text,
        "source": "Synthetic review",
        "verified": True,
        "user_approved": True,
        "confidence": 100,
    }


FACT = {
    "id": "deploy",
    "text": "I use Terraform for deployments",
    "source": "Synthetic profile",
    "verified": True,
    "user_approved": True,
    "confidence": 95,
}
QUESTION = "Which tools do you use?"


class AlwaysReviewTests(unittest.TestCase):
    def test_allowlisted_question_still_requires_review_with_matching_approval(self):
        for question in (
            "How did you hear about this job?",
            "Preferred name",
            "Which tools do you use?",
            "Can you work weekends?",
            "How many years of experience do you have with Python?",
            "Country",
            "Approved fixture answer",
            "What is your greatest weakness?",
        ):
            with self.subTest(question=question):
                row = answer("saved", question)
                approvals = approvals_for([row], question)
                result = assess_answer_review(question, [row], approvals=approvals)
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "REVIEW_REQUIRED")
                # Matches remain value-free suggestion evidence, never permission.
                self.assertEqual([item["answer_id"] for item in result["matches"]],
                                 ["saved"])
                self.assertNotIn(row["text"], str(result))

    def test_sensitive_classification_still_withholds_matches(self):
        for question in (
            "What is your race?",
            "What is your expected salary?",
            "Are you legally authorized to work in the United States?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                result = assess_answer_review(
                    question, [answer("saved", question)],
                    approvals=approvals_for([answer("saved", question)], question),
                )
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])

    def test_retired_allowlist_helpers_never_authorize_anything(self):
        for question in (
            "How did you hear about this job?",
            "Which tools do you use?",
            "Can you work weekends?",
            "Country",
            "Approved fixture answer",
        ):
            with self.subTest(question=question):
                for field_type in (None, "country", "remote", "fixture_question",
                                   "weekend_availability"):
                    self.assertIsNone(classify_auto_reuse_question(question, field_type))
                    self.assertFalse(is_auto_reuse_question(question, field_type))
                    self.assertFalse(is_automatic_question_allowed(question, field_type))
                self.assertFalse(is_safe_auto_reuse_answer(question, "LinkedIn"))
                self.assertFalse(is_automatic_fact_allowed("LinkedIn"))

    def test_generated_factual_is_suggestion_only_with_confidence_tier(self):
        approval = {"question_key": question_key(QUESTION), "question": QUESTION,
                    "text": "I use Terraform for deployments",
                    "fact_ids": ["deploy"]}
        proposal = propose_generated_factual_answer(
            QUESTION, [FACT], approvals=[approval])
        self.assertTrue(proposal["generated"])
        self.assertTrue(proposal["review_required"])
        self.assertFalse(proposal["approved"])
        self.assertEqual(proposal["text"], "I use Terraform for deployments")
        self.assertEqual(proposal["answer_confidence"], {
            "tier": "GENERATED_FACTUAL",
            "score": 0.85,
            "reason": "VERBATIM_APPROVED_FACTS",
        })
        self.assertEqual(
            generated_factual_confidence(
                QUESTION, proposal["text"], ["deploy"], [FACT])["score"],
            0.85,
        )

    def test_matching_confidence_tiers_and_thresholds_are_kept(self):
        self.assertEqual(
            saved_match_confidence(match_answer_question(QUESTION, QUESTION)),
            {"tier": "EXACT_APPROVED", "score": 1.0,
             "reason": "IDENTICAL_QUESTION"},
        )
        self.assertEqual(
            saved_match_confidence(match_answer_question(QUESTION, "which tools do you use?")),
            {"tier": "NORMALIZED_APPROVED", "score": 0.99,
             "reason": "CASE_SPACING_OR_PUNCTUATION_VARIANT"},
        )
        self.assertEqual(
            saved_match_confidence(
                match_answer_question("What coding languages have you worked with?",
                                      "Which programming languages have you used?")),
            {"tier": "STRONG_SEMANTIC", "score": 0.95,
             "reason": "CURATED_PARAPHRASE"},
        )
        self.assertEqual(DEFAULT_ANSWER_CONFIDENCE_POLICY["tier_thresholds"],
                         DEFAULT_TIER_THRESHOLDS)
        self.assertEqual(DEFAULT_TIER_THRESHOLDS["UNKNOWN"], 0.30)

    def test_mock_bindings_never_auto_fill_from_approved_answers(self):
        rows = [
            answer("country", "Country", "United States"),
            answer("remote", "Remote role", "yes"),
            answer("fixture_question", "Approved fixture answer",
                   "Controlled fictional test application."),
            answer("heard", "How did you hear about this job?", "LinkedIn"),
        ]
        self.assertEqual(bind_mock_answer_slots(rows), {})
        self.assertEqual(bind_mock_answer_slots(rows, approvals_for(rows)), {})


if __name__ == "__main__":
    unittest.main()
