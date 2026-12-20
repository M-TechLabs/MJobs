"""MJ-REQ-107: remaining legal/attestation categories resolve only from explicit values."""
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
SECRET = "SYNTHETIC_LEGAL_VALUE_DO_NOT_ECHO"


def run(preferences, item):
    profile = {**PROFILE, "preferences": preferences}
    return build_preflight_result(profile, ROUTE, questionnaire(item), {"resume", "cover-letter"})


class LegalCategoryTests(unittest.TestCase):
    def test_each_category_passes_with_explicit_value_without_echo(self):
        for field, label in CATEGORIES:
            path = f"preferences.{field}"
            with self.subTest(field=field):
                result = run({field: SECRET}, question(label, path, field.replace("_", "-")))
                self.assertEqual(result["result"], "PASS")
                self.assertEqual(result["mappings"][0]["profile_paths"], [path])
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

    def test_ordinary_name_and_email_mappings_still_pass(self):
        for path, label in (("name", "What is your full name?"),
                            ("email", "What is your email address?")):
            with self.subTest(path=path):
                result = run({}, question(label, path, f"ordinary-{path}"))
                self.assertEqual(result["result"], "PASS")
                self.assertEqual(result["mappings"][0]["profile_paths"], [path])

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
