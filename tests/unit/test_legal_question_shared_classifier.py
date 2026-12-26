"""Shared legal/salary classifier table and fail-closed preflight guards (Refs #108)."""
import json
from pathlib import Path
import unittest

from services.answers.legal_question_patterns import legal_question_classes
from services.answers.question_sensitivity import (
    classify_question, is_sensitive_question,
)
from services.answers.review import assess_answer_review, is_review_sensitive_question
from services.applications.preflight import build_preflight_result
from services.documents.answers import match_answer_question
from tests.integration.test_legal_question_preflight import ROUTE, questionnaire
from tests.integration.test_spine import PROFILE


FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "legal_question_sensitivity.json")
    .read_text(encoding="utf-8")
)
SECRET = "SYNTHETIC_LEGAL_CLASSIFIER_VALUE_DO_NOT_ECHO"


def sensitive_questions():
    return [
        *[label for labels in FIXTURE["preflight_classes"].values() for label in labels],
        *FIXTURE["extra_sensitive_questions"],
        *FIXTURE["paraphrase_corpus"]["sensitive_questions"],
    ]


class SharedLegalQuestionClassifierTests(unittest.TestCase):
    def test_docker_web_stage_copies_shared_classifier_and_parity_fixture(self):
        root = Path(__file__).resolve().parents[2]
        self.assertTrue((root / "contracts/legal_question_classifier.v1.json").is_file())
        dockerfile = (root / "infra/docker/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY contracts/ /contracts/", dockerfile)
        self.assertIn(
            "COPY tests/fixtures/legal_question_sensitivity.json "
            "/tests/fixtures/legal_question_sensitivity.json",
            dockerfile,
        )

    def test_contact_labels_are_the_complete_reuse_list(self):
        from services.answers.legal_question_patterns import SAFE_ANSWER_QUESTIONS
        self.assertEqual(SAFE_ANSWER_QUESTIONS, {"name", "email", "phone", "country"})
        for label in SAFE_ANSWER_QUESTIONS:
            for variant in (label.upper(), f" {label}? * ", f"* {label}:", label + "*"):
                self.assertEqual(match_answer_question(label, variant),
                                 {"method": "EXACT_NORMALIZATION", "score": 1.0})
            for other in SAFE_ANSWER_QUESTIONS - {label}:
                self.assertIsNone(match_answer_question(label, other))
        for question in [*FIXTURE["one_use_questions"], "Approved fixture answer",
                         "Remote role", "Email address", "E-mail", "Count ry",
                         "Country (required)", "Country**", "Country\n", "Country/"]:
            with self.subTest(question=question):
                row = {"question": question, "id": "held", "text": SECRET, "source": "fixture",
                       "verified": True, "user_approved": True, "confidence": 100}
                plain = assess_answer_review(question, [row])
                marked = assess_answer_review(question, [row], reviewed_ordinary_questions=[question])
                self.assertEqual(plain, marked)
                self.assertTrue(marked["review_required"])
                self.assertEqual(marked["matches"], [])
                self.assertIsNone(match_answer_question(question, question))
                result = build_preflight_result(
                    {**PROFILE, "answers": [row]}, ROUTE, questionnaire({
                        "id": "held", "label": question, "required": True,
                        "requirements": {"answer_ids": ["held"]},
                    }), {"resume", "cover-letter"})
                self.assertNotEqual(result["result"], "PASS")
                self.assertEqual(result["mappings"], [])

    def test_shared_sensitivity_table_matches_python_answer_gates(self):
        for label in sensitive_questions():
            with self.subTest(label=label):
                self.assertTrue(is_sensitive_question(label))
                self.assertTrue(is_review_sensitive_question(label))
                self.assertIsNone(match_answer_question(label, label))
                self.assertIsNone(match_answer_question(label.upper(), label))
        ordinary_reuse_fixture = [*FIXTURE["ordinary_questions"],
                                  *FIXTURE["paraphrase_corpus"]["ordinary_questions"]]
        attestations = FIXTURE["attestation_questions"]
        held = [label for label in attestations
                if classify_question(label) != "ORDINARY"]
        self.assertEqual((len(held), len(ordinary_reuse_fixture) + len(attestations)), (1, 55))
        for label in ordinary_reuse_fixture:
            with self.subTest(label=label):
                self.assertFalse(is_sensitive_question(label))
                self.assertFalse(is_review_sensitive_question(label))
                self.assertIsNone(match_answer_question(label, label))
        for attestation in attestations:
            self.assertEqual(classify_question(attestation), "SENSITIVE")
            self.assertIsNone(match_answer_question(attestation, attestation))

    def test_synthetic_paraphrase_corpus_measures_fail_closed_recall_and_false_holds(self):
        corpus = FIXTURE["paraphrase_corpus"]
        sensitive = corpus["sensitive_questions"]
        ordinary = corpus["ordinary_questions"]
        held_sensitive = sum(is_review_sensitive_question(label) for label in sensitive)
        held_ordinary = sum(is_review_sensitive_question(label) for label in ordinary)
        recall = held_sensitive / len(sensitive)
        false_hold_rate = held_ordinary / len(ordinary)
        self.assertEqual((len(sensitive), held_sensitive), (37, 37),
                         f"sensitive recall {held_sensitive}/{len(sensitive)} ({recall:.1%})")
        self.assertEqual((len(ordinary), held_ordinary), (30, 0),
                         f"ordinary false holds {held_ordinary}/{len(ordinary)} ({false_hold_rate:.1%})")

        for index, label in enumerate(sensitive):
            with self.subTest(corpus="sensitive", label=label):
                self.assertIsNone(match_answer_question(label, label))
                result = build_preflight_result(
                    {**PROFILE, "email": "fixture@example.test"}, ROUTE,
                    questionnaire({
                        "id": f"paraphrase-sensitive-{index}", "label": label,
                        "required": True,
                        "requirements": {"profile_paths": ["email"]},
                    }), {"resume", "cover-letter"},
                )
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])

    def test_base_main_sensitive_examples_stay_sensitive(self):
        examples = (
            "What is your race?",
            "What is your ethnicity?",
            "What are your ethnicities?",
            "Are you ethnically diverse?",
            "What is your ethnic background?",
            "What is your gender?",
            "What is your sex?",
            "What is your sexual orientation?",
            "Do you have a disability?",
            "Are you a veteran?",
            "Are you religious?",
            "What are your religious beliefs?",
            "What is your religion?",
            "What is your date of birth?",
            "What is your birth date?",
            "What is your social security number?",
            "What is your SSN?",
            "What is your national id?",
            "What is your national origin?",
            "What is your age?",
            "What is your marital status?",
            "What is your citizenship?",
            "Are you a citizen?",
            "Are you authorized to work?",
            "What is your work authorization?",
            "Are you eligible to work?",
            "What is your work eligibility?",
            "Do you have the right to work?",
            "Are you permitted to work?",
            "Are you allowed to work?",
            "Do you need a visa?",
            "Do you require sponsorship?",
            "Have you committed a criminal offense?",
            "Have you been convicted?",
            "Are you a felon?",
            "Have you had a background check?",
            "Have you undergone a background screening?",
            "Are you legally authorized to work?",
            "What are your salary expectations?",
            "What is your salary range?",
            "What is your desired compensation?",
            "What are your compensation expectations?",
            "Do you have a non-compete?",
            "Do you have a conflict of interest?",
            "What is the minimum age?",
            "Are you 5 years old?",
            "Are you over 18?",
            "Are you at least eighteen?",
            "Are you 18+?",
            "Do you attest to the accuracy?",
            "Do you certify you can lift 50 pounds?",
            "The applicant certifies the statements.",
            "Do you have a legal certificate?",
            "Is this legal certification?",
            "Is this under penalty of perjury?",
            "Are your answers true and complete?",
            "Is the information accurate and complete?",
            "Have you been sworn in?",
            "Did you sign an affidavit?",
            "Do you confirm the information?",
            "Do you acknowledge all the information?",
        )
        preferences = {
            path.split(".", 1)[1]: (
                "NOT_REQUIRED" if path.endswith("sponsorship_needs") else SECRET
            )
            for path in FIXTURE["preflight_classes"]
        }
        profile = {**PROFILE, "preferences": preferences}
        for index, label in enumerate(examples):
            with self.subTest(label=label):
                self.assertTrue(is_sensitive_question(label), label)
                self.assertTrue(is_review_sensitive_question(label), label)
                self.assertIsNone(match_answer_question(label, label), label)
                item = {
                    "id": f"base-sensitive-{index}",
                    "label": label,
                    "required": True,
                    "requirements": {"profile_paths": ["email"]},
                }
                result = build_preflight_result(
                    profile, ROUTE, questionnaire(item), {"resume", "cover-letter"},
                )
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])

    def test_retired_review_override_never_matches_and_never_releases_sensitive_question(self):
        phrase = "Tell us more about your approach"
        self.assertIsNone(match_answer_question(phrase, phrase))
        self.assertIsNone(match_answer_question(
            phrase, phrase, reviewed_ordinary_questions=[phrase],
        ))
        self.assertIsNone(match_answer_question(
            phrase + "?", phrase, reviewed_ordinary_questions=[phrase],
        ))
        sensitive = "Are you eligible to work in the United States?"
        self.assertIsNone(match_answer_question(
            sensitive, sensitive, reviewed_ordinary_questions=[sensitive],
        ))

    def test_current_possession_alone_is_not_an_ordinary_topic(self):
        self.assertEqual(classify_question("Do you currently have a valid credential?"), "UNKNOWN")
        self.assertEqual(classify_question("What position do you currently have?"), "UNKNOWN")
        self.assertEqual(classify_question("What is your preferred start date?"), "UNKNOWN")

    def test_legal_holds_precede_ordinary_signals_and_exact_review(self):
        for question in FIXTURE["hard_hold_questions"]:
            with self.subTest(question=question):
                answer = {"id": "synthetic", "question": question, "text": SECRET,
                          "verified": True, "user_approved": True, "confidence": 100,
                          "source": "Synthetic fixture"}
                for marks in ([], [question]):
                    review = assess_answer_review(
                        question, [answer], reviewed_ordinary_questions=marks)
                    self.assertTrue(review["review_required"])
                    self.assertEqual(review["reason"], "SENSITIVE_QUESTION")
                    self.assertEqual(review["matches"], [])
                self.assertEqual(classify_question(question), "SENSITIVE")
                self.assertEqual(classify_question(question, [question]), "SENSITIVE")
                self.assertIsNone(match_answer_question(
                    question, question, reviewed_ordinary_questions=[question]))

    def test_exact_country_works_independently_of_marks_and_variations_stay_held(self):
        country = "Country"
        self.assertEqual(classify_question(country), "ORDINARY")
        self.assertEqual(classify_question(country, [country]), "ORDINARY")
        self.assertEqual(match_answer_question(
            country, country, reviewed_ordinary_questions=[country],
        ), {"method": "EXACT_NORMALIZATION", "score": 1.0})
        for question in (
            "Are you legally authorized to work?",
            "Have you ever been convicted of a crime?",
            "Please confirm the information in your profile is current",
        ):
            with self.subTest(question=question):
                self.assertEqual(classify_question(question, [question]), "SENSITIVE")
                self.assertIsNone(match_answer_question(
                    question, question, reviewed_ordinary_questions=[question],
                ))

    def test_preflight_legal_and_salary_classes_are_always_sensitive(self):
        for path, labels in FIXTURE["preflight_classes"].items():
            field = path.split(".", 1)[1]
            value = "NOT_REQUIRED" if field == "sponsorship_needs" else SECRET
            profile = {
                **PROFILE,
                "preferences": {**PROFILE.get("preferences", {}), field: value},
            }
            for index, label in enumerate(labels):
                with self.subTest(path=path, label=label):
                    self.assertEqual(legal_question_classes(label), [path])
                    self.assertTrue(is_review_sensitive_question(label))
                    item = {
                        "id": f"class-{field}-{index}",
                        "label": label,
                        "required": True,
                        "requirements": {"profile_paths": [path]},
                    }
                    result = build_preflight_result(
                        profile, ROUTE, questionnaire(item), {"resume", "cover-letter"},
                    )
                    self.assertEqual(result["result"], "UNKNOWN", result)
                    self.assertEqual(result["mappings"], [])
                    self.assertTrue(result["answer_review"][0]["review_required"])
                    self.assertNotIn(SECRET, str(result))

    def test_optional_sensitive_questions_mapped_to_email_fail_closed(self):
        preferences = {
            path.split(".", 1)[1]: (
                "NOT_REQUIRED" if path.endswith("sponsorship_needs") else SECRET
            )
            for path in FIXTURE["preflight_classes"]
        }
        profile = {**PROFILE, "preferences": preferences}
        labels = (
            "What is your visa status?",
            "Do you have a visa?",
            "visa",
            "Have you committed a misdemeanor?",
            "misdemeanor",
            "Do you have a noncompete?",
            "noncompete",
            "Are you a minor?",
            "Will you be a minor?",
            "Can you work in the United States?",
            "What is your salary?",
            "What is your desired salary?",
            "What compensation are you targeting?",
            "What is your current salary?",
        )
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                item = {
                    "id": f"optional-sensitive-{index}",
                    "label": label,
                    "required": False,
                    "requirements": {"profile_paths": ["email"]},
                }
                result = build_preflight_result(
                    profile, ROUTE, questionnaire(item), {"resume", "cover-letter"},
                )
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(SECRET, str(result))

    def test_experience_questions_cannot_reuse_an_email_mapping(self):
        labels = (
            "Describe a minor production incident you resolved.",
            "How do you handle minor bugs during a release?",
            "Have you worked with minor version upgrades?",
            "How do you ensure current pay bands are competitive?",
            "What current compensation systems have you used?",
            "Do you have 18+ years of développement experience?",
            "Do you have 18 years of développement experience?",
            "Do you have 18 years or more of développement experience?",
        )
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                item = {
                    "id": f"ordinary-context-{index}",
                    "label": label,
                    "required": True,
                    "requirements": {"profile_paths": ["email"]},
                }
                result = build_preflight_result(
                    {**PROFILE, "email": "fixture@example.test"},
                    ROUTE, questionnaire(item), {"resume", "cover-letter"},
                )
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])

    def test_application_ids_are_not_reusable_answers(self):
        labels = ("Application ID", "What is the application ID?",
                  "Enter the application ID")
        for label in labels:
            with self.subTest(label=label):
                self.assertEqual(classify_question(label), "UNKNOWN")

    def test_salary_expectation_paraphrases_fail_closed(self):
        labels = (
            "What is your annual salary?",
            "expected annual salary",
            "base salary",
            "What salary are you looking for?",
            "current annual salary",
            "What is your expected annual salary?",
            "What is your base salary?",
            "What is your current annual salary?",
            "What compensation are you looking for?",
            "What annual salary are you seeking?",
        )
        preferences = {
            path.split(".", 1)[1]: (
                "NOT_REQUIRED" if path.endswith("sponsorship_needs") else SECRET
            )
            for path in FIXTURE["preflight_classes"]
        }
        profile = {**PROFILE, "preferences": preferences}
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                self.assertEqual(legal_question_classes(label), [])
                self.assertTrue(is_sensitive_question(label))
                self.assertTrue(is_review_sensitive_question(label))
                self.assertIsNone(match_answer_question(label, label))
                self.assertIsNone(match_answer_question(label.upper(), label))
                for path in ("email", "preferences.salary_expectations"):
                    for required in (True, False):
                        path_key = path.replace(".", "-")
                        item = {
                            "id": f"salary-closed-{index}-{path_key}-{int(required)}",
                            "label": label,
                            "required": required,
                            "requirements": {"profile_paths": [path]},
                        }
                        result = build_preflight_result(
                            profile, ROUTE, questionnaire(item), {"resume", "cover-letter"},
                        )
                        self.assertEqual(result["result"], "UNKNOWN", result)
                        self.assertEqual(
                            result["reason"],
                            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION" if required
                            else "UNMAPPED_REQUIRED_QUESTION",
                        )
                        self.assertEqual(result["mappings"], [])
                        self.assertNotIn(SECRET, str(result))


if __name__ == "__main__":
    unittest.main()
