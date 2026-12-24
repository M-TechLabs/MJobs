"""Sensitive reuse follows the same boundary regardless of the caller."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from services.documents.answers import match_answer_question
from services.documents.answer_automatic_policy import (
    is_automatic_fact_allowed,
    is_automatic_question_allowed,
)
from services.answers.review import assess_answer_review, is_review_sensitive_question


CORPUS = json.loads(
    (Path(__file__).resolve().parents[2] / "apps" / "web" / "src" /
      "answer-question-classifier-corpus.v1.json").read_text(encoding="utf-8"))


class AnswerReuseSensitiveBoundaryTests(unittest.TestCase):
    def test_shared_corpus_sensitive_questions_and_fact_texts_require_review(self):
        for question in (*CORPUS["sensitive"], *CORPUS["sensitive_fact_texts"]):
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                self.assertIsNone(match_answer_question(question, question))
                row = {
                    "id": "saved-sensitive", "question": question,
                    "text": "SYNTHETIC_SENSITIVE_ANSWER", "source": "Synthetic fixture",
                    "verified": True, "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])
                self.assertNotIn("SYNTHETIC_SENSITIVE_ANSWER", str(result))

    def test_shared_corpus_ordinary_questions_remain_reusable(self):
        for question in CORPUS["ordinary"]:
            with self.subTest(question=question):
                self.assertFalse(is_review_sensitive_question(question))
                self.assertEqual(match_answer_question(question, question), {
                    "method": "EXACT_NORMALIZATION", "score": 1.0,
                })
                row = {
                    "id": "saved-ordinary", "question": question,
                    "text": "SYNTHETIC_ORDINARY_ANSWER", "source": "Synthetic fixture",
                    "verified": True, "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertFalse(result["review_required"])
                self.assertEqual([match["answer_id"] for match in result["matches"]],
                                 ["saved-ordinary"])

    def test_shared_corpus_must_review_examples_never_use_answers_automatically(self):
        for question in CORPUS["must_review"]:
            with self.subTest(question=question):
                self.assertFalse(is_automatic_question_allowed(question))
                self.assertFalse(is_automatic_fact_allowed(question))
                self.assertIsNone(match_answer_question(question, question))
                row = {
                    "id": "saved-must-review", "question": question,
                    "text": "SYNTHETIC_REVIEW_ANSWER", "source": "Synthetic fixture",
                    "verified": True, "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertTrue(result["review_required"])
                self.assertEqual(result["matches"], [])
                self.assertNotIn("SYNTHETIC_REVIEW_ANSWER", str(result))

    def test_shared_corpus_safe_professional_questions_and_facts_share(self):
        safe_questions = CORPUS["safe_questions"]
        safe_facts = CORPUS["safe_facts"]
        allowed = sum(is_automatic_question_allowed(q) for q in safe_questions)
        allowed += sum(is_automatic_fact_allowed(text) for text in safe_facts)
        total = len(safe_questions) + len(safe_facts)
        self.assertGreater(total, 0)
        self.assertGreaterEqual(allowed / total, 0.95)
        for question in safe_questions:
            with self.subTest(safe_question=question):
                self.assertTrue(is_automatic_question_allowed(question))
                self.assertIsNotNone(match_answer_question(question, question))
        for text in safe_facts:
            with self.subTest(safe_fact=text):
                self.assertTrue(is_automatic_fact_allowed(text))

    def test_restricted_personal_answer_text_never_reused_under_safe_question(self):
        question = "What tools do you use for deployments?"
        for text in (
            "I use Terraform for deployments while I have asthma.",
            "I use Terraform for deployments. I am an attorney.",
            "I use Terraform for deployments. My day rate is 900 USD.",
            "I use Terraform for deployments. I was born in 1995.",
            "I use Terraform for deployments. I have a bachelor's degree.",
        ):
            with self.subTest(answer_text=text):
                row = {
                    "id": "saved-wrapped", "question": question, "text": text,
                    "source": "Synthetic fixture", "verified": True,
                    "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertTrue(result["review_required"])
                self.assertEqual(result["matches"], [])
                self.assertNotIn(text, str(result))

    def test_desired_salary_and_professional_license_require_saved_answer_review(self):
        for question in (
            "What salary are you looking for?",
            "What are your pay expectations?",
            "What is your required salary?",
            "Are you 18 or older?",
            "Are you a licensed attorney?",
            "Do you hold a CPA license?",
            "What is your desired salary?",
            "Do you hold a professional license?",
            "What is your target salary?",
            "Do you have a professional engineering license?",
            "Are you licensed to practice?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                row = {
                    "id": "saved-sensitive", "question": question,
                    "text": "SYNTHETIC_SAVED_ANSWER", "source": "Synthetic fixture",
                    "verified": True, "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])
                self.assertNotIn("SYNTHETIC_SAVED_ANSWER", str(result))

    def test_ordinary_license_and_compensation_analysis_questions_remain_reusable(self):
        for question in (
            "Do you have experience with software license management?",
            "How have you used salary trend analysis?",
            "Describe your experience with pay equity audits.",
            "Have you worked with trade show licensing?",
            "Do you have a license for the software?",
            "software license management",
            "salary trend analysis",
            "pay equity audits",
            "trade show licensing",
        ):
            with self.subTest(question=question):
                self.assertFalse(is_review_sensitive_question(question))
                self.assertEqual(match_answer_question(question, question), {
                    "method": "EXACT_NORMALIZATION", "score": 1.0,
                })
                row = {
                    "id": "saved-ordinary", "question": question,
                    "text": "SYNTHETIC_ORDINARY_ANSWER", "source": "Synthetic fixture",
                    "verified": True, "user_approved": True, "confidence": 95,
                }
                result = assess_answer_review(question, [row])
                self.assertFalse(result["review_required"])
                self.assertEqual([match["answer_id"] for match in result["matches"]],
                                 ["saved-ordinary"])

    def test_sensitive_and_legal_paraphrases_never_become_exact_reuse(self):
        questions = (
            "What is your race or ethnicity?",
            "What is your faith tradition?",
            "What is your gender identity?",
            "What are your pronouns?",
            "Which pronouns do you use?",
            "Do you have a disability?",
            "Have you served in the armed forces?",
            "What is your national origin?",
            "Are you permitted to work in the United States?",
            "Will you require sponsorship?",
            "Have you ever been arrested?",
            "Are you at least 18 years old?",
            "Are you 18+ years old?",
            "Are you 18 + years old?",
            "Are you 18+years or older?",
            "Are you 18+ years?",
            "Do you have conflicts of interest?",
            "What legal certifications do you hold?",
            "What is your expected salary?",
            "What is your desired salary?",
            "Do you hold a professional license?",
            "Do you have a professional engineering license?",
            "Are you licensed to practice?",
            "Do you have restrictive covenants?",
            "What is your medical history?",
            "Which medical software have you used to track your own medical condition?",
            "What is your social security number?",
        )
        for question in questions:
            with self.subTest(question=question):
                self.assertIsNone(match_answer_question(question, question))
                self.assertIsNone(match_answer_question(question.upper(), question))

    def test_language_discussion_of_pronouns_stays_ordinary(self):
        question = "How do pronouns work in TypeScript?"
        self.assertEqual(match_answer_question(question, question), {
            "method": "EXACT_NORMALIZATION", "score": 1.0,
        })

    def test_either_side_of_a_high_overlap_pair_can_require_individual_review(self):
        ordinary = "How many years of cloud service experience do you have?"
        sensitive = "How many years of military service experience do you have?"
        for requested, saved in ((ordinary, sensitive), (sensitive, ordinary)):
            with self.subTest(requested=requested, saved=saved):
                self.assertIsNone(match_answer_question(requested, saved))

    def test_explicit_personal_health_context_requires_review_on_either_side(self):
        for ordinary, personal in (
            ("Do you research asthma?", "Do you have asthma?"),
            ("Do you have asthma patients that you monitor at work?",
             "Do you have asthma that affects your work?"),
            ("Which medical software do you use to manage patient diabetes?",
             "Which medical software do you use to manage your diabetes?"),
            ("Which medical software do you use to manage your diabetes registry while traveling?",
             "Which medical software do you use to manage your diabetes while traveling?"),
            ("Which medical software do you use to monitor patient blood pressure?",
             "Which medical software do you use to monitor your blood pressure?"),
            ("Do you have 5+ years of Python experience and have you treated patients for asthma?",
             "Do you have 5+ years of Python experience and have you been treated for asthma?"),
            ("Which medical software do you use to track your migraine patients?",
             "Which medical software do you use to track your migraines during the day?"),
            ("Which medical software do you use to manage patient care plans?",
             "Which medical software do you use to manage your chronic pain?"),
            ("Which medical software do you use to track your clinic registry?",
             "Which medical software do you use to track your fatigue after work?"),
            ("Which medical software do you use to monitor patient records?",
             "Which medical software do you use to monitor patient records and your recovery?"),
            ("Which medical software do you use to document patient outcomes?",
             "Which medical software do you use to document patient outcomes alongside personal recovery?"),
            ("Which medical software have you used in clinical practice?",
             "Which medical software have you used to record symptoms you experience?"),
            ("Have you used medical software in your role?",
             "Have you used medical software to manage a condition you experience?"),
            ("Which medical software do you use to monitor patient symptoms?",
             "Which medical software do you use to monitor your clinical symptoms?"),
            ("Which medical software do you use to manage clinical workflows?",
             "Which medical software do you use to manage clinical symptoms?"),
            ("Which medical software do you use to monitor clinic records?",
             "Which medical software do you use to monitor your clinical records?"),
            ("Which medical software do you use to monitor patient records?",
             "Which medical software do you use to monitor your patient records?"),
            ("Which medical software do you use to track patient outcomes?",
             "Which medical software do you use to track your clinical depression?"),
            ("Which medical software do you use to record clinical documentation?",
             "Which medical software do you use to record your clinical history?"),
            ("Which medical software do you use to document patient records?",
             "Which medical software do you use to document your patient history?"),
            ("Which medical software do you use to manage your clinic registry?",
             "Which medical software do you use to manage your patient portal?"),
            ("Which medical software do you use to manage patient care plans?",
             "Which medical software do you use to manage patient portal access?"),
        ):
            with self.subTest(ordinary=ordinary):
                self.assertEqual(match_answer_question(ordinary, ordinary), {
                    "method": "EXACT_NORMALIZATION", "score": 1.0,
                })
            for requested, saved in ((personal, personal), (ordinary, personal), (personal, ordinary)):
                with self.subTest(requested=requested, saved=saved):
                    self.assertIsNone(match_answer_question(requested, saved))

    def test_ordinary_terms_and_numeric_context_keep_exact_reuse(self):
        for question in (
            "Describe the origin tracking you implemented for data pipelines.",
            "How have you used salary benchmarking reports in workforce analytics?",
            "Do you have experience with software license management?",
            "Have you implemented military-grade encryption for stored data?",
            "Which tools have you used for orchestration service monitoring?",
            "Have you built permission controls for internal services?",
            "How did you maintain 18 servers during the migration?",
            "Do you have 5 years of Python experience?",
            "Do you have 5+ years of Python experience?",
            "Do you have 5 + years of Python experience?",
            "Do you have 5+years of Python experience?",
            "Do you have 5+ years experience in Python?",
            "Which medical software have you used?",
        ):
            with self.subTest(question=question):
                self.assertEqual(match_answer_question(question, question), {
                    "method": "EXACT_NORMALIZATION", "score": 1.0,
                })

    def test_ordinary_nearby_wording_still_respects_polarity(self):
        positive = "Have you implemented military-grade encryption for stored data?"
        for negative in (
            "Have you not implemented military-grade encryption for stored data?",
            "Have you never implemented military-grade encryption for stored data?",
            "Haven't you implemented military-grade encryption for stored data?",
        ):
            with self.subTest(negative=negative):
                self.assertIsNone(match_answer_question(positive, negative))
                self.assertIsNone(match_answer_question(negative, positive))

    def test_shared_policy_imports_work_in_both_fresh_process_orders(self):
        root = Path(__file__).resolve().parents[2]
        for first in ("services.documents.answers", "services.answers.review"):
            with self.subTest(first=first):
                script = f"""import importlib
importlib.import_module({first!r})
from services.documents.answers import match_answer_question
from services.answers.review import is_review_sensitive_question
question = 'Have you served in the armed forces?'
assert is_review_sensitive_question(question)
assert match_answer_question(question, question) is None
assert match_answer_question('Which languages have you used?', 'Which languages have you used?')['score'] == 1.0
"""
                result = subprocess.run(
                    [sys.executable, "-B", "-c", script], cwd=root,
                    capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
