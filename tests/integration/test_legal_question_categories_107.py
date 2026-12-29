"""MJ-REQ-107: legal and attestation questions stay held even with explicit values."""
import unittest

from packages.domain.profile import JobPreferences
from services.applications.preflight import build_preflight_result
from tests.integration.test_legal_question_preflight import ROUTE, question, questionnaire
from tests.integration.test_spine import PROFILE

CATEGORIES = (
    ("criminal_history_attestation", "Have you ever been convicted of a felony?"),
    ("minimum_age_attestation", "Are you at least 18 years old?"),
    ("conflict_of_interest_disclosure", "Do you have any conflicts of interest?"),
    ("legal_certifications", "Do you certify that the information provided is true and complete?"),
    ("non_compete_obligations", "Are you currently subject to a non-compete agreement?"),
)
ALL_LEGAL_CATEGORIES = (
    ("work_authorization", "Are you legally authorized to work in the United States?"),
    ("sponsorship_needs", "Will you require sponsorship?"),
    ("salary_expectations", "What are your salary expectations?"),
    *CATEGORIES,
)
PARAPHRASES = {
    "work_authorization": (
        "Do you have authorization to work in the United States?",
        "Do you have the right to work in the United States?",
        "Are you legally allowed to work in the United States?",
        "Are you eligible for employment in the United States?",
        "Are you authorized for employment in the United States?",
        "Can you legally work in the United States?",
        "Can you lawfully work in the country?",
    ),
    "sponsorship_needs": (
        "Do you require sponsorship for employment?",
        "Do you need sponsorship to work in the United States?",
        "Will you require immigration sponsorship?",
        "Will you now or in the future require sponsorship for employment visa status?",
        "Will you need immigration support?",
        "Do you require support with immigration?",
        "Will you need visa assistance?",
    ),
    "salary_expectations": (
        "What is your salary expectation?",
        "What are your salary requirements?",
        "What is your expected salary?",
        "What is your expected compensation?",
        "What is your desired compensation?",
        "What salary are you expecting?",
    ),
    "criminal_history_attestation": (
        "Have you ever been convicted of a misdemeanor?",
        "Have you ever been convicted of a felony or misdemeanor?",
        "Do you have any felony convictions?",
        "Have you ever been found guilty of a crime?",
        "Have you ever pleaded guilty to a felony?",
        "Do you have a criminal record?",
    ),
    "minimum_age_attestation": (
        "Are you 18 or older?",
        "Are you eighteen and over?",
        "Are you 18+?",
        "Are you 18?",
        "Are you 21 or older?",
        "Are you at least eighteen (18) years old?",
        "Are you 18 years of age or older?",
        "Do you meet the minimum age requirement of 18?",
        "Are you older than 18?",
        "Are you over the age of 18?",
    ),
    "conflict_of_interest_disclosure": (
        "Do you have a conflict of interest?",
        "Do you have any actual or potential conflicts of interest?",
        "Are you aware of any conflicts of interest?",
    ),
    "legal_certifications": (
        "Do you certify that the information provided is truthful?",
        "Do you certify that the information you have provided is accurate and complete?",
        "I certify that all information provided is true and complete.",
        "Do you attest that the information provided is accurate and complete?",
        "Do you confirm that the information provided is true and complete?",
        "Are you certifying that the information provided is true and complete?",
        "Under penalty of perjury, is the information provided true and complete?",
        "Are the statements in this application true and complete?",
    ),
    "non_compete_obligations": (
        "Are you bound by a non-compete agreement?",
        "Do you have a non-compete agreement?",
        "Do you have any non-compete obligations?",
        "Are you under any non-compete agreement?",
        "Are you currently subject to any non-competition agreement?",
        "Are you bound by a non-competition clause?",
    ),
}
SECRET = "SYNTHETIC_LEGAL_VALUE_DO_NOT_ECHO"


def value_for(field):
    return "NOT_REQUIRED" if field == "sponsorship_needs" else SECRET


def run(preferences, item):
    profile = {**PROFILE, "preferences": preferences}
    return build_preflight_result(profile, ROUTE, questionnaire(item), {"resume", "cover-letter"})


class LegalCategoryTests(unittest.TestCase):
    def test_supported_paraphrases_are_explicit_single_class_questions(self):
        for field, labels in PARAPHRASES.items():
            path = f"preferences.{field}"
            value = value_for(field)
            for index, label in enumerate(labels):
                with self.subTest(field=field, label=label):
                    result = run({field: value},
                                 question(label, path, f"{field}-paraphrase-{index}"))
                    self.assertEqual(result["result"], "UNKNOWN", result)
                    self.assertEqual(result["mappings"], [])
                    self.assertEqual(result["missing"][0]["question"], label)
                    self.assertTrue(result["answer_review"][0]["review_required"])
                    self.assertNotIn(value, str(result))

    def test_paraphrases_mismapped_to_ordinary_fields_stay_unknown(self):
        preferences = {field: value_for(field) for field in PARAPHRASES}
        for field, labels in PARAPHRASES.items():
            for label in labels:
                for path in ("name", "email"):
                    with self.subTest(field=field, label=label, path=path):
                        result = run(preferences, question(
                            label, path, f"{field}-mismapped-{path}"))
                        self.assertEqual(result["result"], "UNKNOWN")
                        self.assertIn(result["reason"], {
                            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                            "UNMAPPED_REQUIRED_QUESTION",
                            "ANSWER_REVIEW_SENSITIVE_QUESTION",
                        })
                        self.assertEqual(result["mappings"], [])
                        self.assertNotIn(SECRET, str(result))

    def test_optional_legal_class_questions_mismapped_to_ordinary_fields_stay_unknown(self):
        preferences = {field: value_for(field) for field in PARAPHRASES}
        for field, labels in PARAPHRASES.items():
            item = {"id": f"{field}-optional-mismapped", "label": labels[0],
                    "required": False, "requirements": {"profile_paths": ["email"]}}
            with self.subTest(field=field, label=labels[0]):
                result = run(preferences, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(SECRET, str(result))

    def test_paraphrases_still_require_an_unambiguous_explicit_value(self):
        for field, labels in PARAPHRASES.items():
            path = f"preferences.{field}"
            for value in ("", "  ", "I think so", "prefer not to answer", "N/A", None):
                with self.subTest(field=field, value=value):
                    result = run({field: value},
                                 question(labels[0], path, f"{field}-ambiguous"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
                    self.assertEqual(result["mappings"], [])
                    self.assertNotIn(SECRET, str(result))

    def test_numeric_and_confirmation_questions_stay_held(self):
        labels = (
            "Do you have over 18 years of experience?",
            "Do you have 18+ years of Python experience?",
            "Do you have 18 years or more of experience?",
            "How did you maintain 18 servers during the migration?",
            "Can you work weekends?",
            "Are you able to work weekends?",
            "How many years of professional work experience do you have?",
        )
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                result = run({}, question(label, "email", f"ordinary-legal-control-{index}"))
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])
                self.assertEqual(result["missing"][0]["question"], label)
                self.assertTrue(result["answer_review"][0]["review_required"])

    def test_profile_current_confirmation_is_held_as_attestation(self):
        label = "Please confirm the information in your profile is current"
        result = run({}, question(label, "email", "profile-current-attestation"))
        self.assertEqual(result["result"], "UNKNOWN", result)
        self.assertEqual(result["reason"], "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
        self.assertEqual(result["mappings"], [])

    def test_extra_legal_paraphrases_fail_closed_even_when_not_supported(self):
        labels = (
            "Do you have legal eligibility for employment?",
            "Are you legally able to work?",
            "Will the company sponsor your work visa?",
            "Have you been charged with a misdemeanor?",
            "Are you of legal working age?",
            "Do you have experience with work permit processing?",
            "What compensation range are you seeking?",
        )
        for index, label in enumerate(labels):
            with self.subTest(label=label):
                result = run({}, question(label, "email", f"extra-legal-{index}"))
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertIn(result["reason"], {
                    "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                    "UNMAPPED_REQUIRED_QUESTION",
                    "ANSWER_REVIEW_SENSITIVE_QUESTION",
                })
                self.assertEqual(result["mappings"], [])

    def test_each_category_stays_held_with_explicit_value_without_echo(self):
        for field, label in CATEGORIES:
            path = f"preferences.{field}"
            with self.subTest(field=field):
                result = run({field: SECRET}, question(label, path, field.replace("_", "-")))
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])
                self.assertEqual(result["missing"][0]["question"], label)
                self.assertTrue(result["answer_review"][0]["review_required"])
                self.assertNotIn(SECRET, str(result))

    def test_absent_empty_or_ambiguous_value_fails_closed(self):
        for field, label in ALL_LEGAL_CATEGORIES:
            path = f"preferences.{field}"
            for prefs in ({}, {field: ""}, {field: "  "}, {field: "I think so"},
                          {field: "prefer not to answer"}, {field: "N/A"}):
                with self.subTest(field=field, prefs=prefs):
                    result = run(prefs, question(label, path, "q"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")

    def test_non_string_explicit_values_fail_closed_for_every_legal_category(self):
        for field, label in ALL_LEGAL_CATEGORIES:
            path = f"preferences.{field}"
            for value in (True, 0, ["yes"], {"value": "yes"}, None):
                with self.subTest(field=field, value_type=type(value).__name__):
                    result = run({field: value}, question(label, path, "invalid-value"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
                    self.assertNotIn(SECRET, str(result))

    def test_mismapped_or_compound_questions_stay_unknown(self):
        for field, label in CATEGORIES:
            others = [f for f, _ in CATEGORIES if f != field]
            prefs = {f: SECRET for f, _ in CATEGORIES}
            cases = [question(label, f"preferences.{others[0]}", "mismapped"),
                     question(label.rstrip("?") + ", and are you a US citizen?",
                              f"preferences.{field}", "compound"),
                     question("Have you ever been convicted of a felony, or do you have a "
                              "conflict of interest?", f"preferences.{field}", "two-classes")]
            for item in cases:
                with self.subTest(field=field, case=item["id"]):
                    result = run(prefs, item)
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertNotIn(SECRET, str(result))

    def test_incompatible_control_shape_stays_unknown(self):
        item = question(CATEGORIES[0][1], "preferences.criminal_history_attestation", "shape")
        item.update(tag="select", input_type="select-one", options=["Yes", "No"])
        result = run({"criminal_history_attestation": SECRET}, item)
        self.assertEqual(result["result"], "UNKNOWN")

    def test_required_categories_mismapped_to_ordinary_fields_stay_unknown(self):
        prefs = {field: SECRET for field, _ in CATEGORIES}
        for field, label in CATEGORIES:
            for path in ("name", "email"):
                with self.subTest(field=field, path=path):
                    result = run(prefs, question(label, path, f"{field}-to-{path}"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertIn(result["reason"], {
                        "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        "UNMAPPED_REQUIRED_QUESTION",
                    })
                    self.assertEqual(result["mappings"], [])
                    self.assertNotIn(SECRET, str(result))

    def test_broad_attestation_and_certification_wording_mismapped_stays_unknown(self):
        labels = (
            ("Do you certify that the information provided is true and correct?",
             "certify-exact-variant"),
            ("Do you certify that the information you have provided is accurate and complete?",
             "certify-paraphrase"),
            ("I certify that all information provided is true and complete.",
             "first-person-certify"),
            ("Do you confirm that the information provided is true and complete?",
             "confirm-attestation"),
            ("Do you attest that the information provided is accurate and complete?", "attest"),
            ("Under penalty of perjury, is the information provided true and complete?", "perjury"),
            ("Do you acknowledge that the information provided is true and complete?", "acknowledge"),
            ("Are you over 18 years old?", "age"),
            ("Are you 18 years of age or older?", "age-of"),
            ("Are you 18+?", "age-plus"),
        )
        prefs = {field: SECRET for field, _ in CATEGORIES}
        for label, case in labels:
            for path in ("name", "email"):
                with self.subTest(case=case, path=path):
                    result = run(prefs, question(label, path, f"{case}-{path}"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertIn(result["reason"], {
                        "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        "UNMAPPED_REQUIRED_QUESTION",
                    })
                    self.assertEqual(result["mappings"], [])
                    self.assertNotIn(SECRET, str(result))

    def test_legal_class_questions_mismapped_to_other_requirement_sources_stay_unknown(self):
        prefs = {field: SECRET for field, _ in CATEGORIES}
        for field, label in CATEGORIES:
            for requirements in (
                {"fact_ids": ["python"]},
                {"answer_ids": ["fixture_question"]},
                {"document_kinds": ["resume"]},
                {"application_context": ["application_id"]},
            ):
                item = {"id": f"{field}-mismapped-source", "label": label,
                        "required": True, "requirements": requirements}
                with self.subTest(field=field, requirements=requirements):
                    result = run(prefs, item)
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertIn(result["reason"], {
                        "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        "UNMAPPED_REQUIRED_QUESTION",
                    })
                    self.assertEqual(result["mappings"], [])
                    self.assertNotIn(SECRET, str(result))

    def test_name_and_email_mappings_stay_held(self):
        for path, label in (("name", "What is your full name?"),
                            ("email", "What is your email address?")):
            with self.subTest(path=path):
                result = run({}, question(label, path, f"ordinary-{path}"))
                self.assertEqual(result["result"], "UNKNOWN", result)
                self.assertEqual(result["mappings"], [])
                self.assertEqual(result["missing"][0]["question"], label)
                self.assertTrue(result["answer_review"][0]["review_required"])

    def test_schema_backward_compatible_and_strict(self):
        prefs = JobPreferences()
        for field, _ in CATEGORIES:
            self.assertEqual(getattr(prefs, field), "")
        self.assertEqual(JobPreferences.model_validate({field: "x" for field, _ in CATEGORIES})
                         .non_compete_obligations, "x")
        with self.assertRaises(Exception):
            JobPreferences.model_validate({"criminal_history_attestation": 5})
        with self.assertRaises(Exception):
            JobPreferences.model_validate({"unknown_legal_field": "x"})


if __name__ == "__main__":
    unittest.main()
