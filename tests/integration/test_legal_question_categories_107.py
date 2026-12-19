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
        for field, label in CATEGORIES:
            path = f"preferences.{field}"
            for prefs in ({}, {field: ""}, {field: "  "}, {field: "I think so"},
                          {field: "prefer not to answer"}, {field: "N/A"}):
                with self.subTest(field=field, prefs=prefs):
                    result = run(prefs, question(label, path, "q"))
                    self.assertEqual(result["result"], "UNKNOWN")
                    self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")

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
