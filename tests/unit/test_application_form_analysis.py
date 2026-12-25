"""Bounded, value-free metadata analysis for synthetic application forms."""
import json
import time
import unittest

from services.applications.form_analysis import (
    MAX_CONTROLS,
    MAX_METADATA_LENGTH,
    MAX_OPTIONS,
    analyze_controls,
)
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_review import analyze_form_html


class ApplicationFormAnalysisTests(unittest.TestCase):
    def test_each_supported_metadata_source_is_extracted(self):
        cases = (
            ("labels", ["Legal name"], "Legal name"),
            ("name", "full_name", "full_name"),
            ("id", "applicant-name", "applicant-name"),
            ("placeholder", "Enter your name", "Enter your name"),
            ("aria_label", "Applicant name", "Applicant name"),
            ("input_type", "email", "email"),
            ("nearby_text", "Use the name on your resume", "Use the name on your resume"),
            ("section_heading", "Contact details", "Contact details"),
            ("fieldset_legend", "Applicant identity", "Applicant identity"),
            ("options", ["United States", "Canada"], "Canada"),
        )
        for field, value, expected in cases:
            with self.subTest(field=field):
                result = analyze_controls([{"tag": "select" if field == "options" else "input",
                                           "id": "metadata-source-test", field: value}])
                self.assertEqual(result["status"], "PASS")
                self.assertIn(expected, json.dumps(result))

    def test_metadata_sources_combine_without_capturing_field_values(self):
        result = analyze_controls([{
            "tag": "input", "labels": ["Work email"], "name": "email",
            "id": "contact-email", "placeholder": "name@example.test",
            "aria_label": "Email address", "input_type": "email",
            "nearby_text": "Use an address you check regularly",
            "section_heading": "Contact details", "fieldset_legend": "Applicant",
        }])

        self.assertEqual(result["status"], "PASS")
        field = result["fields"][0]
        self.assertEqual(field["labels"], ["Work email"])
        self.assertEqual(field["name"], "email")
        self.assertEqual(field["id"], "contact-email")
        self.assertEqual(field["placeholder"], "name@example.test")
        self.assertEqual(field["aria_label"], "Email address")
        self.assertEqual(field["input_type"], "email")
        self.assertEqual(field["nearby_text"], "Use an address you check regularly")
        self.assertEqual(field["section_heading"], "Contact details")
        self.assertEqual(field["fieldset_legend"], "Applicant")
        serialized = json.dumps(result)
        self.assertNotIn("value", field)
        self.assertNotIn("PRIVATE_CURRENT_VALUE", serialized)

    def test_sensitive_and_credential_controls_include_classification_only(self):
        result = analyze_controls([
            {"tag": "input", "name": "password", "input_type": "password",
             "labels": ["Account password"]},
            {"tag": "input", "name": "ssn", "labels": ["Social Security number"]},
        ])

        self.assertEqual(result["status"], "PASS")
        self.assertEqual([field["sensitivity"] for field in result["fields"]],
                         ["CREDENTIAL", "SENSITIVE"])
        serialized = json.dumps(result)
        self.assertNotIn("password-value", serialized)
        self.assertNotIn("ssn-value", serialized)
        self.assertTrue(all("value" not in field for field in result["fields"]))

    def test_controls_with_any_value_key_fail_closed_without_echoing_it(self):
        result = analyze_controls([{
            "tag": "input", "name": "password", "input_type": "password",
            "value": "PRIVATE_CURRENT_VALUE",
        }])

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "FORBIDDEN_VALUE_METADATA")
        self.assertEqual(result["fields"], [])
        self.assertNotIn("PRIVATE_CURRENT_VALUE", json.dumps(result))

    def test_dynamic_text_context_fails_closed_without_returning_text(self):
        result = analyze_controls([{
            "tag": "input", "id": "current-answer",
            "unsafe_text_context": True,
        }])

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "UNSAFE_TEXT_CONTEXT")
        self.assertEqual(result["fields"], [])

    def test_duplicate_stable_identifiers_are_marked_ambiguous(self):
        result = analyze_controls([
            {"tag": "input", "id": "duplicate", "name": "given_name", "labels": ["First"]},
            {"tag": "input", "id": "duplicate", "name": "middle_name", "labels": ["Middle"]},
        ])

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertTrue(all(field["ambiguous"] for field in result["fields"]))

    def test_malformed_controls_and_metadata_lengths_are_bounded(self):
        malformed = analyze_controls([{"tag": "script", "id": "not-a-control"}])
        too_long = analyze_controls([{"tag": "input", "placeholder": "x" * (MAX_METADATA_LENGTH + 1)}])
        too_many = analyze_controls([{"tag": "input", "name": f"field-{index}"}
                                     for index in range(MAX_CONTROLS + 1)])
        too_many_options = analyze_controls([{"tag": "select", "id": "country",
                                               "options": [f"option-{index}" for index in range(MAX_OPTIONS + 1)]}])

        for result in (malformed, too_long, too_many, too_many_options):
            with self.subTest(result=result):
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["fields"], [])

    def test_identifier_spelling_and_credential_precedence_drive_review_flags(self):
        sensitive_ids = (
            "work_authorization", "workAuthorization", "socialSecurityNumber",
            "social_security_number", "dateOfBirth", "candidate_gender",
            "candidateSSN", "salaryExpectations",
        )
        credential_ids = (
            "password_confirmation", "passwordConfirmation", "refresh_token",
            "refreshToken", "user_api_key",
        )
        expected = (
            [(identifier, "SENSITIVE") for identifier in sensitive_ids]
            + [(identifier, "CREDENTIAL") for identifier in credential_ids]
        )
        route_url = "https://boards.greenhouse.io/example/jobs/1234"
        for identifier, classification in expected:
            with self.subTest(identifier=identifier):
                analysis = analyze_controls([{
                    "tag": "input", "name": identifier, "id": identifier,
                    "input_type": "text",
                }])
                self.assertEqual(analysis["status"], "PASS")
                self.assertEqual(analysis["fields"][0]["sensitivity"], classification)
                self.assertTrue(GreenhouseApplicationAdapter.requires_human_review(analysis))

                html = (f'<form><input id="{identifier}" name="{identifier}" '
                        'type="text"></form>')
                report = analyze_form_html("greenhouse", html, route_url=route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 f"{classification}_FIELD")
                self.assertEqual(report["fields"][0]["id"], identifier)

        for identifier in ("homepage", "packageVersion", "contact_email"):
            with self.subTest(benign=identifier):
                analysis = analyze_controls([{
                    "tag": "input", "name": identifier, "id": identifier,
                    "input_type": "text",
                }])
                self.assertEqual(analysis["status"], "PASS")
                self.assertEqual(analysis["fields"][0]["sensitivity"], "STANDARD")
                self.assertFalse(GreenhouseApplicationAdapter.requires_human_review(analysis))

    def test_conflicting_context_alias_cannot_demote_sensitive_taxonomy_field(self):
        cases = (
            {"labels": ["Willing to travel"], "nearby_text": "Contact email"},
            {"labels": ["Willing to relocate"], "section_heading": "Contact email"},
            {"labels": ["Upload resume"], "fieldset_legend": "Contact email"},
            {"labels": ["Contact email"], "nearby_text": "Willing to travel"},
        )
        for metadata in cases:
            with self.subTest(metadata=metadata):
                analysis = analyze_controls([{
                    "tag": "input", "id": "q1", "name": "q1",
                    "input_type": "text", **metadata,
                }])
                self.assertEqual(analysis["status"], "PASS")
                field = analysis["fields"][0]
                self.assertEqual(field["sensitivity"], "SENSITIVE")
                self.assertFalse(field["offline_eligible"])
                self.assertTrue(GreenhouseApplicationAdapter.requires_human_review(analysis))

    def test_boundary_split_sensitive_aliases_and_terms_classify(self):
        cases = (
            ("tra vel", "SENSITIVE", "travel"),
            ("re sume", "SENSITIVE", "resume_upload"),
            ("will ing to trav el", "SENSITIVE", "travel"),
            ("work auth ori zation", "SENSITIVE", "work_authorization"),
            ("pass word", "CREDENTIAL", None),
            ("s s n", "SENSITIVE", None),
            ("homepage", "STANDARD", None),
        )
        for label, expected, field_id in cases:
            with self.subTest(label=label):
                result = analyze_controls([{
                    "tag": "input", "id": "q", "name": "q",
                    "input_type": "text", "labels": [label],
                }])
                field = result["fields"][0]
                self.assertEqual(field["sensitivity"], expected)
                self.assertEqual(field["semantic_field_id"], field_id)

    def test_hundred_long_options_analyze_in_linear_bounded_time(self):
        options = [(f"{index:03d} " + "word " * 98)[:499]
                   for index in range(MAX_OPTIONS)]
        self.assertEqual(len(set(options)), MAX_OPTIONS)
        started = time.perf_counter()
        result = analyze_controls([{
            "tag": "select", "id": "q", "name": "q", "options": options,
        }])
        elapsed = time.perf_counter() - started

        self.assertEqual(result["status"], "PASS")
        self.assertEqual(len(result["fields"][0]["options"]), MAX_OPTIONS)
        self.assertLess(elapsed, 1.0)


if __name__ == "__main__":
    unittest.main()
