"""Sensitive reuse follows the same boundary regardless of the caller."""
from pathlib import Path
import subprocess
import sys
import unittest

from services.documents.answers import match_answer_question


class AnswerReuseSensitiveBoundaryTests(unittest.TestCase):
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
            "Are you 18 or older?",
            "Are you eighteen and over?",
            "Are you 18+?",
            "Are you 18?",
            "Are you 21 or older?",
            "Are you at least eighteen (18) years old?",
            "Are you 18 years of age or older?",
            "Do you meet the minimum age requirement of 18?",
            "Do you have conflicts of interest?",
            "What legal certifications do you hold?",
            "Do you certify that the information provided is true and complete?",
            "Do you certify that the information provided is truthful?",
            "Are you certifying that the information in this application is accurate and complete?",
            "I certify that all information provided is true and complete.",
            "Do you attest that the information provided is accurate and complete?",
            "Do you confirm that the information provided is true and complete?",
            "Under penalty of perjury, is the information provided true and complete?",
            "Have you ever been convicted of a misdemeanor?",
            "Are you eligible for employment in the United States?",
            "Can you legally work in the United States?",
            "Can you work in the United States?",
            "Are you older than 18?",
            "Have you ever been found guilty of a crime?",
            "Will you need immigration support?",
            "Are you currently subject to any non-competition agreement?",
            "What is your salary?",
            "What is your desired salary?",
            "What compensation are you targeting?",
            "What is your expected salary?",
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
            "Have you implemented military-grade encryption for stored data?",
            "Which tools have you used for orchestration service monitoring?",
            "Have you built permission controls for internal services?",
            "How did you maintain 18 servers during the migration?",
            "Do you have over 18 years of experience?",
            "Do you have 18+ years of Python experience?",
            "Do you have 18 years or more of experience?",
            "How many years of professional work experience do you have?",
            "Can you work weekends?",
            "Are you able to work weekends?",
            "How many years of professional work experience do you have?",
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

    def test_current_profile_confirmation_requires_attestation_review(self):
        question = "Please confirm the information in your profile is current"
        self.assertIsNone(match_answer_question(question, question))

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
