"""Shared semantic field taxonomy regressions for #389."""
import json
import unittest
from pathlib import Path

from services.applications.form_analysis import analyze_controls
from services.applications.form_review import analyze_form_html
from services.applications.semantic_fields import map_semantic_field


class SemanticFormTaxonomyTests(unittest.TestCase):
    def test_docker_web_build_includes_the_repository_root_taxonomy_contract(self):
        root = Path(__file__).resolve().parents[2]
        dockerfile = (root / "infra/docker/Dockerfile").read_text(encoding="utf-8")

        self.assertIn("COPY contracts/ /contracts/", dockerfile)

    def test_playwright_analysis_uses_versioned_semantics_without_capturing_values(self):
        result = analyze_controls([
            {"tag": "input", "name": "first_name", "labels": ["First name"]},
            {"tag": "input", "name": "professional_profile_url",
             "labels": ["Professional profile URL"]},
            {"tag": "input", "name": "work_authorization",
             "labels": ["Are you authorized to work in this country?"]},
        ])

        self.assertEqual(result["status"], "PASS")
        fields = result["fields"]
        self.assertEqual([field.get("semantic_field_id") for field in fields], [
            "first_name", "professional_profile_url", "work_authorization",
        ])
        self.assertTrue(all(field.get("semantic_contract_version") == 1 for field in fields))
        self.assertTrue(fields[0].get("offline_eligible"))
        self.assertTrue(fields[1].get("offline_eligible"))
        self.assertFalse(fields[2].get("offline_eligible"))
        self.assertEqual(fields[2]["sensitivity"], "SENSITIVE")
        self.assertNotIn("value", json.dumps(result).lower())

    def test_authored_field_taxonomy_classifies_each_supported_label(self):
        labels = {
            "first_name": "First name",
            "middle_name": "Middle name",
            "last_name": "Last name",
            "full_name": "Full name",
            "email": "Email address",
            "phone": "Phone number",
            "address": "Street address",
            "city": "City",
            "state": "State",
            "postal_code": "Postal code",
            "country": "Country of residence",
            "linkedin": "LinkedIn profile",
            "github": "GitHub profile",
            "portfolio": "Portfolio URL",
            "current_company": "Current employer",
            "current_title": "Current job title",
            "work_authorization": "Are you authorized to work in this country?",
            "sponsorship": "Visa sponsorship",
            "desired_salary": "Desired salary",
            "travel": "Willing to travel",
            "relocation": "Willing to relocate",
            "remote": "Remote work",
            "education": "Education history",
            "experience": "Years of experience",
            "resume_upload": "Upload resume",
            "cover_letter_upload": "Upload cover letter",
        }
        sensitive_fields = {
            "work_authorization", "sponsorship", "desired_salary", "travel",
            "relocation", "resume_upload", "cover_letter_upload",
        }
        upload_fields = {"resume_upload", "cover_letter_upload"}
        report = analyze_controls([
            {
                "tag": "input",
                "input_type": "file" if field_id in upload_fields else "text",
                "labels": [label],
            }
            for field_id, label in labels.items()
        ])

        self.assertEqual(report["status"], "PASS")
        self.assertEqual(len(report["fields"]), len(labels))
        for field_id, result in zip(labels, report["fields"], strict=True):
            with self.subTest(field_id=field_id):
                self.assertEqual(result["semantic_field_id"], field_id)
                is_sensitive = field_id in sensitive_fields
                self.assertEqual(result["sensitivity"], "SENSITIVE" if is_sensitive else "STANDARD")
                if is_sensitive:
                    self.assertFalse(result["offline_eligible"])
        self.assertNotIn("value", json.dumps(report).lower())

    def test_conflicting_semantic_metadata_fails_closed_without_guessing(self):
        result = analyze_controls([{
            "tag": "input", "name": "first_name", "labels": ["Last name"],
        }])

        self.assertEqual(result["status"], "PASS")
        self.assertIsNone(result["fields"][0].get("semantic_field_id"))

    def test_sensitive_taxonomy_alias_stays_sensitive_when_context_conflicts(self):
        result = analyze_controls([{
            "tag": "input", "name": "q1", "labels": ["Willing to travel"],
            "nearby_text": "Contact email",
        }])
        field = result["fields"][0]
        self.assertEqual(field["sensitivity"], "SENSITIVE")
        self.assertIsNone(field["semantic_field_id"])
        self.assertFalse(field["offline_eligible"])

    def test_linkedin_is_distinct_contact_metadata_and_never_offline_eligible(self):
        result = analyze_controls([{
            "tag": "input", "name": "linkedin", "labels": ["LinkedIn URL"],
        }])
        generic = map_semantic_field({"label": "Professional profile URL"})
        conflict = map_semantic_field({
            "name": "linkedin", "aria_label": "GitHub profile",
        })

        self.assertEqual(result["status"], "PASS")
        field = result["fields"][0]
        self.assertEqual(field["semantic_field_id"], "linkedin")
        self.assertEqual(field["sensitivity"], "STANDARD")
        self.assertFalse(field["offline_eligible"])
        self.assertEqual(generic["id"], "professional_profile_url")
        self.assertTrue(generic["offline_allowed"])
        self.assertIsNone(conflict)
        self.assertNotIn("value", json.dumps(result).lower())

    def test_sensitive_alias_stays_behind_the_online_human_review_gate(self):
        report = analyze_form_html(
            "greenhouse",
            '<form><label for="work_auth">Are you authorized to work in this country?</label>'
            '<input id="work_auth" name="work_authorization" type="text"></form>',
            route_url="https://boards.greenhouse.io/example/jobs/123",
        )

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")

    def test_distinct_aliases_are_ambiguous_even_when_one_alias_is_longer(self):
        for label in (
            "First name and sponsorship",
            "Current company for travel",
            "Current title and email",
            "Email address and home address",
            "Email address and address",
            "Work authorization and country of residence",
            "Are you authorized to work in this country? First name",
        ):
            with self.subTest(label=label):
                self.assertIsNone(map_semantic_field({"label": label}))
        # A shorter alias inside the same phrase is not a distinct question.
        self.assertEqual(map_semantic_field({"label": "Email address"})["id"], "email")
        self.assertEqual(map_semantic_field({"label": "Professional profile URL"})["id"],
                         "professional_profile_url")
        self.assertEqual(map_semantic_field({"label": "Fírst näme"})["id"], "first_name")

    def test_unsafe_or_sensitive_context_cannot_become_a_standard_semantic_match(self):
        contexts = (
            {"input_type": "password"},
            {"inputType": " password "},
            {"type": "password"},
            {"fieldset_legend": "Voluntary disability status"},
            {"fieldsetLegend": "Voluntary disability status"},
            {"nearby_text": "Account password"},
            {"options": ["Prefer not to disclose citizenship"]},
            {"options": [{"label": "Voluntary disability status", "value": "opaque"}]},
            {"name": "first_name_password"},
            {"name": "first_name_gender"},
            {"unsafe_text_context": True},
            {"ambiguous": True},
            {"sensitivity": "UNKNOWN"},
            {"sensitivity": "SENSITIVE"},
            {"sensitivity": ["STANDARD"]},
        )
        for context in contexts:
            with self.subTest(context=context):
                self.assertIsNone(map_semantic_field({
                    "name": "first_name", "label": "First name", **context,
                }))
        analyzed = analyze_controls([{
            "tag": "input", "name": "first_name", "label": "First name",
            "fieldset_legend": "Voluntary disability status",
        }])["fields"][0]
        self.assertEqual(analyzed["sensitivity"], "SENSITIVE")
        self.assertIsNone(analyzed["semantic_field_id"])
        self.assertFalse(analyzed["offline_eligible"])

    def test_camel_case_and_separator_identifiers_are_split_before_context_review(self):
        from services.applications.semantic_fields import semantic_context_sensitivity

        review_cases = (
            ({"name": "passwordHint"}, "CREDENTIAL"),
            ({"label": "accessToken"}, "CREDENTIAL"),
            ({"name": "secret_Token"}, "CREDENTIAL"),
            ({"name": "api-key"}, "CREDENTIAL"),
            ({"name": "private_key"}, "CREDENTIAL"),
            ({"label": "applicantSSN"}, "SENSITIVE"),
            ({"name": "visaSponsorship"}, "SENSITIVE"),
            ({"label": "social-security-number"}, "SENSITIVE"),
        )
        for context, expected in review_cases:
            with self.subTest(context=context):
                self.assertEqual(semantic_context_sensitivity(context), expected)
                self.assertIsNone(map_semantic_field({"name": "first_name", **context}))

        # Innocuous identifiers keep normal behavior after the split.
        for context in ({"name": "homepage"}, {"name": "packageVersion"}):
            with self.subTest(context=context):
                self.assertEqual(semantic_context_sensitivity(context), "STANDARD")
        self.assertEqual(map_semantic_field({"name": "homepage", "label": "Website"})["id"],
                         "portfolio")
        self.assertEqual(map_semantic_field({"name": "packageVersion", "label": "First name"})["id"],
                         "first_name")

    def test_ambiguous_camel_case_sensitive_token_requires_manual_review(self):
        from services.applications.semantic_fields import semantic_context_sensitivity

        self.assertEqual(semantic_context_sensitivity({"name": "raceCourse"}), "SENSITIVE")
        self.assertIsNone(map_semantic_field({"name": "raceCourse", "label": "First name"}))

    def test_oversized_identifier_context_fails_closed(self):
        from services.applications.semantic_fields import semantic_context_sensitivity

        self.assertEqual(semantic_context_sensitivity({"name": "x" * 1025}), "UNKNOWN")
        self.assertIsNone(map_semantic_field({"name": "first_name", "label": "y" * 1025}))

    def test_astral_boundary_and_combined_supported_context_use_code_points(self):
        from services.applications.semantic_fields import semantic_context_sensitivity

        # 500 astral code points are 1000 UTF-16 units; the bound counts code points.
        self.assertEqual(semantic_context_sensitivity({"label": "\U0001F600" * 500}), "STANDARD")
        self.assertEqual(semantic_context_sensitivity({"label": "\U0001F600" * 501}), "UNKNOWN")
        # Several supported 400-character sources remain a normal, mappable context.
        self.assertEqual(map_semantic_field({
            "name": "first_name", "label": "First name",
            "placeholder": "a" * 400, "nearby_text": "b" * 400, "section_heading": "c" * 400,
        })["id"], "first_name")


if __name__ == "__main__":
    unittest.main()
