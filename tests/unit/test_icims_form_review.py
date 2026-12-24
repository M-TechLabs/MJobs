"""Value-free, deterministic iCIMS static review projection tests."""
import json
from pathlib import Path
import unittest

from services.applications.form_review_providers import analyze_application_form


ROUTE = "https://careers-example.icims.com/jobs/6534/hr-it--project-manager/job"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "icims_application_form.html"


class ICIMSFormReviewTests(unittest.TestCase):
    def test_known_visible_contact_control_is_projected_without_values_or_text(self):
        report = analyze_application_form(
            "icims",
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" value="PRIVATE">'
            '</form>',
            route_url=ROUTE,
        )
        self.assertEqual(report, {
            "status": "ANALYZED", "reason": None,
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "required": False, "review_reason": None}],
        })
        encoded = json.dumps(report)
        self.assertNotIn("PRIVATE", encoded)
        self.assertNotIn("Email address", encoded)

    def test_required_known_fields_still_require_human_review(self):
        report = analyze_application_form(
            "icims", '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" required></form>',
            route_url=ROUTE,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "REQUIRED_FIELD_REVIEW")

    def test_custom_required_and_unsafe_fields_require_review_and_do_not_leak(self):
        html = (
            '<form><label for="experience">Describe work eligibility</label>'
            '<input id="experience" name="custom_field" required value="SECRET">'
            '<input id="dob\u200b" name="unsafe" type="text"></form>'
        )
        report = analyze_application_form("icims", html, route_url=ROUTE)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertTrue(all(field["review_reason"] for field in report["fields"]))
        encoded = json.dumps(report)
        self.assertNotIn("SECRET", encoded)
        self.assertNotIn("Describe work eligibility", encoded)
        self.assertNotIn("dob", encoded)

    def test_unknown_required_question_stays_pending_without_answer_or_submission(self):
        html = (
            '<form><label for="auth">Are you legally authorized to work '
            'in the country?</label>'
            '<select id="auth" name="authorization" required>'
            '<option value="yes">Yes, I am authorized</option>'
            '<option value="no" selected>No</option></select>'
            '<label for="why">Tell us why you want this job</label>'
            '<textarea id="why" name="motivation" required>PRIVATE ANSWER</textarea>'
            '</form>'
        )
        report = analyze_application_form("icims", html, route_url=ROUTE)
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "auth", "name": "authorization", "type": "select",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "why", "name": "motivation", "type": "textarea",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
            ],
        })
        self.assertEqual(set(report), {"status", "reason", "fields"})
        self.assertTrue(all(
            set(field) == {"id", "name", "type", "required", "review_reason"}
            for field in report["fields"]))
        encoded = json.dumps(report)
        for secret in ("PRIVATE ANSWER", "Yes, I am authorized", "selected"):
            self.assertNotIn(secret, encoded)

    def test_unknown_route_and_malformed_markup_fail_closed_with_fixed_report(self):
        self.assertEqual(analyze_application_form(
            "icims", '<form></form>', route_url="https://evil.example/jobs/1/job",
        ), {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []})
        self.assertEqual(analyze_application_form(
            "icims", object(), route_url=ROUTE,
        ), {"status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": []})

    def test_custom_accessible_prompt_overrides_known_contact_identity(self):
        base = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" value="PRIVATE_EMAIL"'
        )
        cases = (
            base + ' aria-label="Why do you want to work here?"></form>',
            base + ' placeholder="Why do you want to work here?"></form>',
            '<form><input id="email" name="email" type="email" value="PRIVATE_EMAIL"'
            ' placeholder="Why do you want to work here?"></form>',
            '<form><input id="email" name="email" type="email" value="PRIVATE_EMAIL"'
            ' aria-label="هذا سؤال مخصص"></form>',
        )
        for html in cases:
            with self.subTest(html=html):
                report = analyze_application_form("icims", html, route_url=ROUTE)
                self.assertEqual(report, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                    "fields": [{
                        "id": "email", "name": "email", "type": "email",
                        "required": False, "review_reason": "UNKNOWN_QUESTION",
                    }],
                })
                serialized = json.dumps(report)
                self.assertNotIn("PRIVATE_EMAIL", serialized)
                self.assertNotIn("Why do you want to work here?", serialized)
                self.assertNotIn("هذا سؤال مخصص", serialized)

    def test_known_visible_and_accessible_prompts_remain_standard_contact(self):
        report = analyze_application_form(
            "icims",
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'placeholder="Email" aria-label="Email address" '
            'value="PRIVATE_EMAIL"></form>',
            route_url=ROUTE,
        )
        self.assertEqual(report, {
            "status": "ANALYZED", "reason": None,
            "fields": [{
                "id": "email", "name": "email", "type": "email",
                "required": False, "review_reason": None,
            }],
        })

    def test_synthetic_icims_fixture_requires_review_and_never_echoes_values(self):
        markup = FIXTURE.read_text(encoding="utf-8")
        first = analyze_application_form("icims", markup, route_url=ROUTE)
        second = analyze_application_form("icims", markup, route_url=ROUTE)
        self.assertEqual(first, second)
        self.assertEqual(first, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "candidate-email", "name": "email", "type": "email",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "candidate-name", "name": "full_name", "type": "text",
                 "required": False, "review_reason": None},
                {"id": "candidate-phone", "name": "phone", "type": "tel",
                 "required": False, "review_reason": None},
                {"id": "candidate-auth", "name": "authorization", "type": "select",
                 "required": True, "review_reason": "SENSITIVE_FIELD"},
            ],
        })
        serialized = json.dumps(first)
        for private in (
            "SYNTHETIC-ICIMS-EMAIL", "SYNTHETIC-ICIMS-NAME",
            "SYNTHETIC-ICIMS-PHONE", "Email address", "Full name",
            "Are you legally authorized to work in this country?",
            "Yes, I am authorized", "Why do you want to work here?",
        ):
            self.assertNotIn(private, serialized)


if __name__ == "__main__":
    unittest.main()
