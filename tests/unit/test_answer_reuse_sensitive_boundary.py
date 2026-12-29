"""Sensitive reuse follows the same boundary regardless of the caller."""
from pathlib import Path
import json
import shutil
import subprocess
import sys
import unittest

from services.documents.answers import match_answer_question
from services.answers.review import (
    assess_answer_review,
    is_restricted_personal_content,
    is_review_sensitive_question,
)
from services.documents.answer_approvals import question_key
from services.documents.answer_auto_reuse import (
    classify_auto_reuse_question,
    is_auto_reuse_question,
    is_automatic_fact_allowed,
    is_automatic_question_allowed,
    is_safe_auto_reuse_answer,
)


class AnswerReuseSensitiveBoundaryTests(unittest.TestCase):
    def test_retired_allowlist_never_authorizes_automatic_reuse(self):
        row = {"id": "saved", "question": "", "text": "Synthetic safe answer",
               "source": "Synthetic", "confidence": 100, "verified": True,
               "user_approved": True}
        for question in (
            "How did you hear about this job?",
            "Which tools do you use?",
            "Can you work weekends?",
            "Preferred name",
            "How many years of experience do you have with Python?",
            "Which tools do you use to track HIV patients?",
            "How many years of experience do you have with leadership?",
            "What is your greatest weakness?",
        ):
            with self.subTest(question=question):
                self.assertIsNone(classify_auto_reuse_question(question))
                self.assertFalse(is_auto_reuse_question(question))
                self.assertFalse(is_automatic_question_allowed(question))
                result = assess_answer_review(
                    question, [{**row, "question": question}],
                    approvals=[{"question_key": question_key(question),
                                "text": row["text"], "fact_ids": []}],
                )
                self.assertTrue(result["review_required"])
        for question in (
            "What is your race?",
            "Are you legally authorized to work in the United States?",
        ):
            with self.subTest(sensitive=question):
                result = assess_answer_review(
                    question, [{**row, "question": question}],
                    approvals=[{"question_key": question_key(question),
                                "text": row["text"], "fact_ids": []}],
                )
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])
        for field_type in ("fixture_question", "Website", "country", "remote",
                           "weekend_availability", "state"):
            for question in ("Country", "Remote role", "Approved fixture answer",
                             "Weekend availability", "State or province",
                             "What is your greatest weakness?"):
                with self.subTest(field_type=field_type, question=question):
                    self.assertIsNone(classify_auto_reuse_question(question, field_type))
                    self.assertFalse(is_auto_reuse_question(question, field_type))
        for text in ("Salary 150000 USD", "I am HIV positive"):
            with self.subTest(text=text):
                question = "How did you hear about this job?"
                self.assertFalse(is_safe_auto_reuse_answer(question, text))
                self.assertFalse(is_automatic_fact_allowed(text))
                result = assess_answer_review(
                    question, [{**row, "question": question, "text": text}],
                    approvals=[{"question_key": question_key(question),
                                "text": text, "fact_ids": []}],
                )
                self.assertTrue(result["review_required"])
                self.assertEqual(result["matches"], [])

    def test_retired_allowlist_matches_browser_fail_closed(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node unavailable for cross-language review parity")
        root = Path(__file__).resolve().parents[2]
        matcher_path = root / "apps" / "web" / "src" / "answer-matching.ts"
        questions = [
            "How did you hear about this job?", "Preferred name",
            "Which tools do you use?", "Can you work weekends?",
            "How many years of experience do you have with Python?",
            "What is your greatest weakness?", "What is your race?",
        ]
        answers = [
            {"question": "How did you hear about this job?", "text": "LinkedIn"},
            {"question": "How did you hear about this job?", "text": "Salary 150000 USD"},
            {"question": "Which tools do you use?", "text": "Synthetic safe answer"},
        ]
        structured = [
            {"question": "Country", "field_type": "country"},
            {"question": "What is your greatest weakness?", "field_type": "fixture_question"},
        ]
        script = (
            "import fs from 'node:fs';\n"
            f"import {{classifyAutoReuseQuestion, isAutoReuseQuestion, isSafeAutoReuseAnswer}} from {json.dumps(matcher_path.as_uri())};\n"
            "const input = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "process.stdout.write(JSON.stringify({"
            "questions: input.questions.map(q => classifyAutoReuseQuestion(q)),"
            "allowed: input.questions.map(q => isAutoReuseQuestion(q)),"
            "answers: input.answers.map(a => isSafeAutoReuseAnswer(a.question, a.text)),"
            "structured: input.structured.map(p => classifyAutoReuseQuestion(p.question, p.field_type))}));\n"
        )
        result = subprocess.run(
            [node, "--no-warnings", "--experimental-strip-types",
             "--input-type=module", "-e", script],
            cwd=root, input=json.dumps({
                "questions": questions, "answers": answers, "structured": structured}),
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        browser = json.loads(result.stdout)
        self.assertEqual(
            [classify_auto_reuse_question(question) for question in questions],
            browser["questions"],
        )
        self.assertEqual([is_auto_reuse_question(question) for question in questions],
                         browser["allowed"])
        self.assertEqual(
            [is_safe_auto_reuse_answer(pair["question"], pair["text"]) for pair in answers],
            browser["answers"],
        )
        self.assertEqual(
            [classify_auto_reuse_question(pair["question"], pair["field_type"])
             for pair in structured],
            browser["structured"],
        )

    def test_shared_age_and_attestation_table(self):
        root = Path(__file__).resolve().parents[2]
        cases = json.loads((root / "apps" / "web" / "src" /
                            "answer-sensitivity-cases.json").read_text(encoding="utf-8"))
        row = {"id": "saved", "text": "Yes", "source": "Synthetic",
               "confidence": 100, "verified": True, "user_approved": True}
        for question in cases["sensitive"]:
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                self.assertIsNone(match_answer_question(question, question))
                result = assess_answer_review(
                    question, [{**row, "question": question}],
                    approvals=[{"question_key": question_key(question),
                                "text": "Yes", "fact_ids": []}],
                )
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])
        for question in cases["ordinary"]:
            with self.subTest(question=question):
                self.assertFalse(is_review_sensitive_question(question))
                self.assertEqual(match_answer_question(question, question), {
                    "method": "EXACT_NORMALIZATION", "score": 1.0,
                })

    def test_shared_age_and_attestation_table_matches_browser(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node unavailable for cross-language sensitivity parity")
        root = Path(__file__).resolve().parents[2]
        cases = json.loads((root / "apps" / "web" / "src" /
                            "answer-sensitivity-cases.json").read_text(encoding="utf-8"))
        questions = [*cases["sensitive"], *cases["ordinary"]]
        matcher_path = root / "apps" / "web" / "src" / "answer-matching.ts"
        script = (
            "import fs from 'node:fs';\n"
            f"import {{isSensitiveAnswerQuestion}} from {json.dumps(matcher_path.as_uri())};\n"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "process.stdout.write(JSON.stringify(cases.map(isSensitiveAnswerQuestion)));\n"
        )
        result = subprocess.run(
            [node, "--no-warnings", "--experimental-strip-types",
             "--input-type=module", "-e", script],
            cwd=root, input=json.dumps(questions), capture_output=True,
            text=True, encoding="utf-8", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            [is_review_sensitive_question(question) for question in questions],
            json.loads(result.stdout),
        )

    def test_age_and_attestation_questions_fail_closed_through_shared_review(self):
        row = {"id": "saved", "question": "Are you over 18?",
               "text": "Yes", "source": "Synthetic", "confidence": 100,
               "verified": True, "user_approved": True}
        for question in (
            "Are you over 18?",
            "Are you 18+?",
            "Do you certify that the information provided is true and complete?",
            "Do you confirm that the information provided is true and complete?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_review_sensitive_question(question))
                result = assess_answer_review(
                    question, [{**row, "question": question}],
                    approvals=[{"question_key": question_key(question),
                                "text": "Yes", "fact_ids": []}],
                )
                self.assertTrue(result["review_required"])
                self.assertEqual(result["reason"], "SENSITIVE_QUESTION")
                self.assertEqual(result["matches"], [])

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
            "Are you over 18?",
            "Are you 18+?",
            "Do you certify that the information provided is true and complete?",
            "I certify that all information provided is true and complete.",
            "Do you confirm that the information provided is true and complete?",
            "Do you attest that the information provided is accurate and complete?",
            "Under penalty of perjury, is the information provided true and complete?",
            "Do you acknowledge that the information provided is true and complete?",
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
            "Please confirm the information in your profile is current",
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
