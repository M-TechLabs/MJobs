"""Sanitized Greenhouse form HTML analysis tests."""
import json
import unittest

from services.applications.form_review import analyze_form_html


class ApplicationFormReviewTests(unittest.TestCase):
    route_url = "https://boards.greenhouse.io/example/jobs/1234"

    def test_returns_only_bounded_value_free_field_metadata(self):
        html = (
            '<form><label for="email">Work email</label>'
            '<input id="email" name="email" type="email" required value="PRIVATE_VALUE">'
            '<label for="note">Optional note</label>'
            '<textarea id="note" name="note">PRIVATE_ANSWER</textarea>'
            '<select id="region" name="region"><option value="private">Canada</option></select>'
            '</form>'
        )
        report = analyze_form_html("greenhouse", html, route_url=self.route_url)

        self.assertEqual(report["status"], "ANALYZED")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["fields"], [
            {"id": "email", "name": "email", "type": "email", "required": True,
             "review_reason": None},
            {"id": "note", "name": "note", "type": "textarea", "required": False,
             "review_reason": None},
            {"id": "region", "name": "region", "type": "select", "required": False,
             "review_reason": None},
        ])
        serialized = json.dumps(report)
        for private_text in ("PRIVATE_VALUE", "PRIVATE_ANSWER", "Work email", "Canada", "private"):
            self.assertNotIn(private_text, serialized)
        self.assertTrue(all(set(field) == {"id", "name", "type", "required", "review_reason"}
                            for field in report["fields"]))

    def test_sensitive_credentials_ambiguous_and_challenge_forms_require_review(self):
        cases = (
            ('<form><input id="ssn" name="ssn" type="text"></form>',
             "FORM_REQUIRES_HUMAN_REVIEW", "SENSITIVE_FIELD"),
            ('<form><input id="account" name="password" type="password"></form>',
             "FORM_REQUIRES_HUMAN_REVIEW", "CREDENTIAL_FIELD"),
            ('<form><input id="same" name="email"><input id="same" name="other"></form>',
             "AMBIGUOUS_CONTROL_IDENTITY", "AMBIGUOUS_FIELD"),
            ('<form><input name="email"></form><form><input name="other"></form>',
             "AMBIGUOUS_FORM", "AMBIGUOUS_FORM"),
            ('<form><input name="email"></form><div class="h-captcha"></div>',
             "CHALLENGE_PROTECTED", "CHALLENGE_PROTECTED"),
        )
        for html, expected_reason, field_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], expected_reason)
                if expected_reason == "CHALLENGE_PROTECTED":
                    self.assertEqual(report["fields"], [])
                else:
                    self.assertTrue(all(field["review_reason"] == field_reason for field in report["fields"]))

    def test_rejects_unsupported_route_and_bounds_html_without_echoing_input(self):
        invalid_route = analyze_form_html(
            "greenhouse", "<form><input name='email'></form>",
            route_url="https://boards.greenhouse.io.attacker.test/example/jobs/1234",
        )
        self.assertEqual(invalid_route, {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []})

        too_large = analyze_form_html("greenhouse", "x" * (2 * 1024 * 1024 + 1), route_url=self.route_url)
        self.assertEqual(too_large, {"status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": []})
        self.assertNotIn("x" * 100, json.dumps(too_large))

    def test_missing_or_unidentifiable_forms_require_review(self):
        no_form = analyze_form_html("greenhouse", "<p>No form</p>", route_url=self.route_url)
        no_fields = analyze_form_html("greenhouse", "<form><input type='email'></form>", route_url=self.route_url)
        self.assertEqual(no_form["reason"], "NO_FORM")
        self.assertEqual(no_fields["reason"], "UNIDENTIFIABLE_CONTROL")
        self.assertEqual(no_form["status"], "REVIEW_REQUIRED")
        self.assertEqual(no_fields["status"], "REVIEW_REQUIRED")

    def test_personal_data_shaped_identifiers_are_not_returned(self):
        report = analyze_form_html(
            "greenhouse",
            '<form><input name="dylan@example.com" type="text"></form>',
            route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertIsNone(report["fields"][0]["name"])
        self.assertEqual(report["fields"][0]["review_reason"], "UNSAFE_IDENTIFIER")
        self.assertNotIn("dylan@example.com", json.dumps(report))

    def test_all_ten_metadata_sources_drive_review_without_returning_context_text(self):
        cases = (
            ("label",
             '<form><label for="q1">Social Security number</label>'
             '<input id="q1" name="q1" type="text"></form>',
             "SENSITIVE_FIELD", "Social Security number"),
            ("name",
             '<form><input id="q1" name="work_authorization" type="text"></form>',
             "SENSITIVE_FIELD", None),
            ("id",
             '<form><input id="candidateSSN" name="q1" type="text"></form>',
             "SENSITIVE_FIELD", None),
            ("placeholder",
             '<form><input id="q1" name="q1" type="text" '
             'placeholder="Date of birth"></form>',
             "SENSITIVE_FIELD", "Date of birth"),
            ("aria_label",
             '<form><input id="q1" name="q1" type="text" '
             'aria-label="Work authorization"></form>',
             "SENSITIVE_FIELD", "Work authorization"),
            ("input_type",
             '<form><input id="q1" name="q1" type="password"></form>',
             "CREDENTIAL_FIELD", None),
            ("nearby_text",
             '<form><p>Enter your Social Security number</p>'
             '<input id="q1" name="q1" type="text"></form>',
             "SENSITIVE_FIELD", "Social Security number"),
            ("section_heading",
             '<form><section><h2>Social Security number</h2>'
             '<input id="q1" name="q1" type="text"></section></form>',
             "SENSITIVE_FIELD", "Social Security number"),
            ("fieldset_legend",
             '<form><fieldset><legend>Work authorization</legend>'
             '<input id="q1" name="q1" type="text"></fieldset></form>',
             "SENSITIVE_FIELD", "Work authorization"),
            ("options",
             '<form><select id="q1" name="q1">'
             '<option value="private-g">Gender</option>'
             '<option value="private-o">Other</option></select></form>',
             "SENSITIVE_FIELD", "Gender"),
        )
        for source, html, expected_reason, marker in cases:
            with self.subTest(source=source):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"], expected_reason)
                serialized = json.dumps(report)
                if marker is not None:
                    self.assertNotIn(marker, serialized)
                self.assertNotIn("private-g", serialized)
                self.assertNotIn("private-o", serialized)

    def test_benign_static_context_remains_analyzed_and_value_free(self):
        html = (
            '<form><section><h2>Contact details</h2>'
            '<fieldset><legend>Applicant information</legend>'
            '<p>Use an address you check regularly</p>'
            '<label for="email">Work email</label>'
            '<input id="email" name="email" type="email" placeholder="name@example.test" '
            'aria-label="Email address" value="PRIVATE_VALUE">'
            '<select id="country" name="country"><option>United States</option>'
            '<option>Canada</option></select>'
            '</fieldset></section></form>'
        )
        report = analyze_form_html("greenhouse", html, route_url=self.route_url)

        self.assertEqual(report["status"], "ANALYZED")
        self.assertIsNone(report["reason"])
        self.assertEqual(report["fields"], [
            {"id": "email", "name": "email", "type": "email", "required": False,
             "review_reason": None},
            {"id": "country", "name": "country", "type": "select", "required": False,
             "review_reason": None},
        ])
        serialized = json.dumps(report)
        for context in (
            "Contact details", "Applicant information", "Use an address",
            "Work email", "name@example.test", "Email address",
            "United States", "Canada", "PRIVATE_VALUE",
        ):
            self.assertNotIn(context, serialized)

    def test_context_sources_are_scoped_to_their_section_and_do_not_bleed(self):
        html = (
            '<form><section><h2>Contact details</h2>'
            '<p>Email address</p><input id="email" name="email" type="email"></section>'
            '<section><h2>Voluntary self-identification</h2>'
            '<p>Social Security number</p><input id="q1" name="q1" type="text"></section>'
            '</form>'
        )
        report = analyze_form_html("greenhouse", html, route_url=self.route_url)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        by_id = {field["id"]: field for field in report["fields"]}
        self.assertIsNone(by_id["email"]["review_reason"])
        self.assertEqual(by_id["q1"]["review_reason"], "SENSITIVE_FIELD")

    def test_nested_context_markup_uses_credential_precedence_without_echo(self):
        html = (
            '<form><section><h2><span>Social</span> Security number</h2>'
            '<fieldset><legend><em>Work</em> authorization</legend>'
            '<p><span>Candidate</span> password</p>'
            '<input id="q1" name="q1" type="text"></fieldset></section></form>'
        )
        report = analyze_form_html("greenhouse", html, route_url=self.route_url)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "CREDENTIAL_FIELD")
        serialized = json.dumps(report)
        for marker in (
            "Social Security number", "Work authorization", "Candidate password",
        ):
            self.assertNotIn(marker, serialized)

    def test_oversized_static_context_fails_closed_without_echo(self):
        private_text = "PRIVATE_HEADING_" + ("x" * 500)
        cases = (
            f'<form><h2>{private_text}</h2><input id="q1" name="q1"></form>',
            f'<form><fieldset><legend>{private_text}</legend>'
            '<input id="q1" name="q1"></fieldset></form>',
            f'<form><p>{private_text}</p><input id="q1" name="q1"></form>',
        )
        for html in cases:
            with self.subTest(html=html[:80]):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "INVALID_FORM_METADATA",
                    "fields": [],
                })
                self.assertNotIn("PRIVATE_HEADING_", json.dumps(report))

    def test_context_alias_conflicts_cannot_demote_sensitive_fields(self):
        cases = (
            ("nearby",
             '<form><label for="q1">Willing to travel</label><p>Contact email</p>'
             '<input id="q1" name="q1" type="text"></form>'),
            ("heading",
             '<form><section><h2>Contact email</h2>'
             '<label for="q1">Willing to relocate</label>'
             '<input id="q1" name="q1" type="text"></section></form>'),
            ("legend",
             '<form><fieldset><legend>Contact email</legend>'
             '<label for="q1">Upload resume</label>'
             '<input id="q1" name="q1" type="text"></fieldset></form>'),
            ("context-sensitive",
             '<form><label for="q1">Contact email</label><p>Willing to travel</p>'
             '<input id="q1" name="q1" type="text"></form>'),
        )
        for source, html in cases:
            with self.subTest(source=source):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "SENSITIVE_FIELD")
                serialized = json.dumps(report)
                for marker in ("Willing to travel", "Willing to relocate",
                               "Contact email", "Upload resume"):
                    self.assertNotIn(marker, serialized)

    def test_nested_section_heading_does_not_bleed_to_enclosing_form_or_section(self):
        html = (
            '<form><section>'
            '<input id="outside" name="outside" type="text">'
            '<section><h2>Social Security number</h2>'
            '<input id="inside" name="inside" type="text"></section>'
            '</section>'
            '<input id="form_level" name="form_level" type="text"></form>'
        )
        report = analyze_form_html("greenhouse", html, route_url=self.route_url)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        by_id = {field["id"]: field for field in report["fields"]}
        self.assertEqual(by_id["inside"]["review_reason"], "SENSITIVE_FIELD")
        self.assertIsNone(by_id["outside"]["review_reason"])
        self.assertIsNone(by_id["form_level"]["review_reason"])

    def test_repeated_and_wrapped_headings_are_scoped_in_document_order(self):
        cases = (
            ("repeated_heading",
             '<form><section><h2>Contact details</h2>'
             '<input id="email" name="email" type="email">'
             '<h2>Social Security number</h2>'
             '<input id="q1" name="q1" type="text"></section></form>'),
            ("wrapped_headings",
             '<form><div><h2>Contact details</h2>'
             '<input id="email" name="email" type="email"></div>'
             '<div><h2>Social Security number</h2>'
             '<input id="q1" name="q1" type="text"></div></form>'),
        )
        for case_name, html in cases:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                by_id = {field["id"]: field for field in report["fields"]}
                self.assertIsNone(by_id["email"]["review_reason"])
                self.assertEqual(by_id["q1"]["review_reason"], "SENSITIVE_FIELD")
                serialized = json.dumps(report)
                for marker in ("Contact details", "Social Security number"):
                    self.assertNotIn(marker, serialized)

    def test_nested_fieldset_legends_and_headings_keep_context_and_fail_closed(self):
        scoped = (
            ("nested_fieldset_outer_sensitive",
             '<form><section><h2>Contact details</h2>'
             '<fieldset><legend>Social Security number</legend>'
             '<input id="outer_q" name="outer_q" type="text">'
             '<fieldset><legend>Applicant details</legend>'
             '<input id="inner_q" name="inner_q" type="text"></fieldset>'
             '</fieldset><input id="sibling_q" name="sibling_q" type="text">'
             '</section></form>',
             {"outer_q": "SENSITIVE_FIELD", "inner_q": "SENSITIVE_FIELD",
              "sibling_q": None}),
            ("nested_fieldset_missing_inner_legend",
             '<form><fieldset><legend>Social Security number</legend>'
             '<fieldset><input id="inner_q" name="inner_q" type="text"></fieldset>'
             '</fieldset></form>',
             {"inner_q": "SENSITIVE_FIELD"}),
            ("nested_section_outer_sensitive",
             '<form><section><h2>Social Security number</h2>'
             '<section><h2>Contact details</h2>'
             '<input id="inner_q" name="inner_q" type="text"></section></section></form>',
             {"inner_q": "SENSITIVE_FIELD"}),
        )
        for case_name, html, expected in scoped:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                by_id = {field["id"]: field for field in report["fields"]}
                for field_id, reason in expected.items():
                    self.assertEqual(by_id[field_id]["review_reason"], reason)
                serialized = json.dumps(report)
                for marker in ("Contact details", "Social Security number",
                               "Applicant details"):
                    self.assertNotIn(marker, serialized)

        ambiguous = (
            '<form><fieldset><legend>Contact details</legend>'
            '<legend>Social Security number</legend>'
            '<input id="q1" name="q1" type="text"></fieldset></form>'
        )
        report = analyze_form_html("greenhouse", ambiguous, route_url=self.route_url)
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED", "reason": "INVALID_FORM_METADATA", "fields": [],
        })
        for marker in ("Contact details", "Social Security number"):
            self.assertNotIn(marker, json.dumps(report))

    def test_label_association_matches_rendered_scope_with_empty_or_hidden_legend(self):
        first_control_cases = (
            ("empty_legend",
             '<form><label>Social Security number'
             '<fieldset><legend></legend>'
             '<input id="first_q" name="first_q" type="text">'
             '<input id="second_q" name="second_q" type="text">'
             '</fieldset></label></form>'),
            ("hidden_legend",
             '<form><label>Social Security number'
             '<fieldset><legend hidden></legend>'
             '<input id="first_q" name="first_q" type="text">'
             '<input id="second_q" name="second_q" type="text">'
             '</fieldset></label></form>'),
            ("heading_and_aria_context",
             '<form><section><h2>Applicant details</h2>'
             '<label>Social Security number'
             '<fieldset><legend hidden></legend>'
             '<input id="first_q" name="first_q" type="text" '
             'aria-label="Contact details">'
             '<input id="second_q" name="second_q" type="text" '
             'aria-label="Contact details">'
             '</fieldset></label></section></form>'),
        )
        for case_name, html in first_control_cases:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                by_id = {field["id"]: field for field in report["fields"]}
                self.assertEqual(by_id["first_q"]["review_reason"],
                                 "SENSITIVE_FIELD")
                self.assertIsNone(by_id["second_q"]["review_reason"])
                serialized = json.dumps(report)
                for marker in ("Social Security number", "Applicant details",
                               "Contact details"):
                    self.assertNotIn(marker, serialized)

        explicit_and_external = (
            ("explicit_for_while_wrapping",
             '<form><label for="target_q">Social Security number'
             '<fieldset><legend></legend>'
             '<input id="wrapped_q" name="wrapped_q" type="text"></fieldset></label>'
             '<input id="target_q" name="target_q" type="text"></form>'),
            ("external_for_label",
             '<label for="target_q">Social Security number</label>'
             '<form><fieldset><legend hidden></legend>'
             '<input id="target_q" name="target_q" type="text"></fieldset></form>'),
        )
        for case_name, html in explicit_and_external:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                by_id = {field["id"]: field for field in report["fields"]}
                if "wrapped_q" in by_id:
                    self.assertIsNone(by_id["wrapped_q"]["review_reason"])
                self.assertEqual(by_id["target_q"]["review_reason"],
                                 "SENSITIVE_FIELD")
                self.assertNotIn("Social Security number", json.dumps(report))

    def test_duplicate_and_excluded_descendant_labels_preserve_scope_and_ambiguity(self):
        duplicate_for = (
            '<form><label for="dup">Social Security number</label>'
            '<input id="dup" name="first" type="text">'
            '<input id="dup" name="second" type="text"></form>'
        )
        report = analyze_form_html("greenhouse", duplicate_for, route_url=self.route_url)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        fields = {field["name"]: field for field in report["fields"]}
        self.assertEqual(fields["first"]["review_reason"], "SENSITIVE_FIELD")
        self.assertEqual(fields["second"]["review_reason"], "AMBIGUOUS_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

        shadowed_cases = (
            ("hidden_first",
             '<form><label for="dup">Contact details</label>'
             '<input id="dup" type="hidden" name="hidden_control">'
             '<input id="dup" name="q1" type="text"></form>'),
            ("non_labelable_first",
             '<form><span id="dup"></span>'
             '<label for="dup">Contact details</label>'
             '<input id="dup" name="q1" type="text"></form>'),
        )
        for case_name, html in shadowed_cases:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "AMBIGUOUS_FIELD")
                self.assertNotIn("Contact details", json.dumps(report))

        excluded_non_labelable = (
            '<form><label>Social Security number'
            '<span></span><input type="hidden" name="hidden">'
            '<fieldset><legend></legend>'
            '<input id="q1" name="q1" type="text"></fieldset></label></form>'
        )
        report = analyze_form_html(
            "greenhouse", excluded_non_labelable, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

        ambiguous_excluded = (
            ("submit_input",
             '<form><label>Social Security number'
             '<input type="submit" value="Go">'
             '<input id="q1" name="q1" type="text"></label></form>'),
            ("button_element",
             '<form><label>Social Security number'
             '<button type="button">Go</button>'
             '<input id="q1" name="q1" type="text"></label></form>'),
        )
        for case_name, html in ambiguous_excluded:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "AMBIGUOUS_FIELD")
                self.assertNotIn("Social Security number", json.dumps(report))

        explicit_for_excluded = (
            '<form><label for="q1">Social Security number'
            '<input type="submit" value="Go"><input type="hidden" name="h"></label>'
            '<fieldset><legend></legend>'
            '<input id="q1" name="q1" type="text"></fieldset></form>'
        )
        report = analyze_form_html(
            "greenhouse", explicit_for_excluded, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

    def test_unresolved_synthetic_label_targets_fail_safe(self):
        unresolved = (
            ("explicit_hidden_target",
             '<form><label for="ghost">Social Security number</label>'
             '<input id="ghost" type="hidden" name="h">'
             '<input id="q1" name="q1" type="email">'
             '<input id="q2" name="q2" type="tel"></form>'),
            ("explicit_submit_target",
             '<form><label for="ghost">Social Security number</label>'
             '<input id="ghost" type="submit" value="Go">'
             '<input id="q1" name="q1" type="email"></form>'),
            ("explicit_button_target",
             '<form><label for="ghost">Social Security number</label>'
             '<button id="ghost" type="button">Go</button>'
             '<input id="q1" name="q1" type="email"></form>'),
            ("explicit_non_labelable_target",
             '<form><label for="ghost">Social Security number</label>'
             '<span id="ghost"></span>'
             '<input id="q1" name="q1" type="email"></form>'),
            ("wrapping_submit_only",
             '<form><label>Social Security number'
             '<input type="submit" value="Go"></label>'
             '<input id="q1" name="q1" type="email"></form>'),
            ("wrapping_button_only",
             '<form><label>Social Security number'
             '<button type="button">Go</button></label>'
             '<input id="q1" name="q1" type="email"></form>'),
            ("wrapping_hidden_only",
             '<form><label>Social Security number'
             '<input type="hidden" name="h"></label>'
             '<input id="q1" name="q1" type="email"></form>'),
        )
        for case_name, html in unresolved:
            with self.subTest(case=case_name):
                report = analyze_form_html("greenhouse", html, route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
                self.assertTrue(report["fields"])
                self.assertTrue(all(
                    field["review_reason"] == "AMBIGUOUS_FIELD"
                    for field in report["fields"]))
                self.assertNotIn("Social Security number", json.dumps(report))

        explicit_preserved = (
            '<form><label for="q1">Social Security number'
            '<input id="other" type="hidden" name="h"></label>'
            '<input id="q1" name="q1" type="text"></form>'
        )
        report = analyze_form_html(
            "greenhouse", explicit_preserved, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

    def test_repeated_controls_raw_text_and_self_closing_forms_stay_scoped(self):
        multiple_forms = (
            '<form id="source"><input id="dup" name="source" type="text"></form>'
            '<form id="application"><label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", multiple_forms, route_url=self.route_url),
            {"status": "REVIEW_REQUIRED", "reason": "AMBIGUOUS_FORM", "fields": []},
        )

        textarea_raw = (
            '<form><textarea id="notes" name="notes">'
            'literal <form><input id="dup" name="phantom"></form>'
            '<label for="dup">Social Security number</label>'
            '<input id="dup" name="phantom_two"></textarea>'
            '<label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        report = analyze_form_html("greenhouse", textarea_raw, route_url=self.route_url)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [
            {"id": "notes", "name": "notes", "type": "textarea",
             "required": False, "review_reason": None},
            {"id": "dup", "name": "applicant", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
        ])
        self.assertNotIn("Social Security number", json.dumps(report))

        option_raw = (
            '<form><select id="country" name="country"><option value="x">'
            '<form><input id="dup" name="phantom"></form>Canada</option></select>'
            '<label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        report = analyze_form_html("greenhouse", option_raw, route_url=self.route_url)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [
            {"id": "country", "name": "country", "type": "select",
             "required": False, "review_reason": None},
            {"id": "dup", "name": "applicant", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
        ])
        self.assertNotIn("Social Security number", json.dumps(report))

        self_closing_form = (
            '<form/><label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", self_closing_form, route_url=self.route_url,
            ),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                "fields": [{
                    "id": "dup", "name": "applicant", "type": "text",
                    "required": False, "review_reason": "SENSITIVE_FIELD",
                }],
            },
        )

    def test_form_owner_attributes_and_external_controls_preserve_association(self):
        external = (
            '<form id="application"></form>'
            '<label for="ext_email">Social Security number</label>'
            '<input id="ext_email" name="ext_email" type="text" form="application">'
        )
        report = analyze_form_html("greenhouse", external, route_url=self.route_url)
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "ext_email", "name": "ext_email", "type": "text",
                "required": False, "review_reason": "SENSITIVE_FIELD",
            }],
        })
        self.assertNotIn("Social Security number", json.dumps(report))

        external_before = (
            '<input id="ext_name" name="ext_name" type="text" form="application">'
            '<form id="application"></form>'
            '<label for="ext_name">Contact details</label>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", external_before, route_url=self.route_url),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [{
                    "id": "ext_name", "name": "ext_name", "type": "text",
                    "required": False, "review_reason": None,
                }],
            },
        )

        wrapping_external = (
            '<form id="application"></form>'
            '<label>Social Security number'
            '<input id="wrap_email" name="wrap_email" type="text" form="application">'
            '</label>'
        )
        report = analyze_form_html(
            "greenhouse", wrapping_external, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

        external_select = (
            '<form id="application"></form>'
            '<label for="country">Country</label>'
            '<select id="country" name="country" form="application">'
            '<option>Gender</option></select>'
        )
        report = analyze_form_html(
            "greenhouse", external_select, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [{
            "id": "country", "name": "country", "type": "select",
            "required": False, "review_reason": "SENSITIVE_FIELD",
        }])

        explicit_inside = (
            '<form id="application"><section>'
            '<h2>Social Security number</h2>'
            '<label for="q1">Contact details</label>'
            '<input id="q1" name="q1" type="text" form="application">'
            '</section></form>'
        )
        report = analyze_form_html(
            "greenhouse", explicit_inside, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")

        only_foreign = (
            '<form id="application"><label for="ghost">Social Security number</label>'
            '<input id="ghost" name="ghost" type="text" form="missing"></form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", only_foreign, route_url=self.route_url),
            {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        foreign_with_valid = (
            '<form id="application"><label for="ghost">Social Security number</label>'
            '<input id="ghost" name="ghost" type="text" form="missing">'
            '<input id="valid" name="valid" type="text"></form>'
        )
        report = analyze_form_html(
            "greenhouse", foreign_with_valid, route_url=self.route_url,
        )
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            "fields": [{
                "id": "valid", "name": "valid", "type": "text",
                "required": False, "review_reason": "AMBIGUOUS_FIELD",
            }],
        })

        no_form_id = (
            '<form><label for="ext_name">Contact details</label>'
            '<input id="ext_name" name="ext_name" type="text" form="application"></form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", no_form_id, route_url=self.route_url),
            {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        ambiguous_form_id = (
            '<span id="application"></span>'
            '<form id="application"><input id="q1" name="q1" type="text"></form>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", ambiguous_form_id, route_url=self.route_url,
            ),
            {"status": "REVIEW_REQUIRED", "reason": "AMBIGUOUS_FORM", "fields": []},
        )

        for markup in (
                '<form id="outer"><input id="a" name="a" type="text">'
                '<form id="inner"><input id="b" name="b" type="text"></form></form>',
                '<form id="one"><input id="a" name="a" type="text"></form>'
                '<form id="two"><input id="b" name="b" type="text"></form>'):
            with self.subTest(markup=markup):
                self.assertEqual(
                    analyze_form_html("greenhouse", markup, route_url=self.route_url),
                    {"status": "REVIEW_REQUIRED", "reason": "AMBIGUOUS_FORM", "fields": []},
                )

    def test_detached_template_and_noscript_form_owners_preserve_ambiguity(self):
        conflicting_detached = (
            '<form id="application"><label>Group label'
            '<input id="valid" name="valid" type="text"></label></form>'
            '<template><form id="detached"><label>Social Security number'
            '<input id="decoy" name="decoy" form="detached"></label></form></template>'
            '<label for="ghost">Social Security number</label>'
            '<input id="ghost" name="ghost" type="text" form="detached">'
        )
        report = analyze_form_html(
            "greenhouse", conflicting_detached, route_url=self.route_url,
        )
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            "fields": [{
                "id": "valid", "name": "valid", "type": "text",
                "required": False, "review_reason": "AMBIGUOUS_FIELD",
            }],
        })
        self.assertNotIn("Social Security number", json.dumps(report))

        detached_only = (
            '<template><form id="detached"></form></template>'
            '<input id="ghost" name="ghost" type="text" form="detached">'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", detached_only, route_url=self.route_url,
            ),
            {"status": "REVIEW_REQUIRED", "reason": "NO_FORM", "fields": []},
        )

        detached_control = (
            '<form id="application"><input id="valid" name="valid" type="text"></form>'
            '<template><label for="decoy">Social Security number</label>'
            '<input id="decoy" name="decoy" type="text" form="application"></template>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", detached_control, route_url=self.route_url,
            ),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [{
                    "id": "valid", "name": "valid", "type": "text",
                    "required": False, "review_reason": None,
                }],
            },
        )

        noscript_detached = (
            '<form id="application"><input id="valid" name="valid" type="text"></form>'
            '<noscript><form id="detached"><input id="decoy" name="decoy"></form></noscript>'
            '<input id="ghost" name="ghost" type="text" form="detached">'
        )
        report = analyze_form_html(
            "greenhouse", noscript_detached, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(report["fields"], [{
            "id": "valid", "name": "valid", "type": "text",
            "required": False, "review_reason": "AMBIGUOUS_FIELD",
        }])

    def test_table_foster_parented_form_keeps_detached_controls_out_of_scope(self):
        fostered = (
            '<table><form id="application"><tr><td>'
            '<label>Group label<input id="detached" name="detached" type="text"></label>'
            '</td></tr></form></table>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", fostered, route_url=self.route_url),
            {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        explicit_owner = (
            '<table><form id="application"><tr>'
            '<td><input id="detached" name="detached" type="text"></td>'
            '<td><input id="owned" name="owned" type="text" '
            'form="application"></td></tr></form></table>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", explicit_owner, route_url=self.route_url),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [{
                    "id": "owned", "name": "owned", "type": "text",
                    "required": False, "review_reason": None,
                }],
            },
        )

    def test_disabled_controls_and_nested_fieldset_first_legend_parity(self):
        nested = (
            '<form id="application"><fieldset disabled>'
            '<legend><label for="legend_email">Work email</label>'
            '<input id="legend_email" name="legend_email" type="email"></legend>'
            '<label for="disabled_name">Full name</label>'
            '<input id="disabled_name" name="disabled_name" type="text">'
            '<fieldset><legend>Inner</legend>'
            '<label for="nested_phone">Phone</label>'
            '<input id="nested_phone" name="nested_phone" type="tel"></fieldset>'
            '</fieldset><label for="enabled_email">Work email</label>'
            '<input id="enabled_email" name="enabled_email" type="email"></form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", nested, route_url=self.route_url),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [
                    {"id": "legend_email", "name": "legend_email", "type": "email",
                     "required": False, "review_reason": None},
                    {"id": "enabled_email", "name": "enabled_email", "type": "email",
                     "required": False, "review_reason": None},
                ],
            },
        )

        disabled_only = (
            '<form id="application"><fieldset disabled><legend>Details</legend>'
            '<label for="disabled_name">Full name</label>'
            '<input id="disabled_name" name="disabled_name" type="text">'
            '</fieldset></form>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", disabled_only, route_url=self.route_url,
            ),
            {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        external = (
            '<form id="application"></form>'
            '<label for="external_enabled">Work email</label>'
            '<input id="external_enabled" name="external_enabled" type="email" '
            'form="application">'
            '<fieldset disabled><legend><label for="external_legend">Phone</label>'
            '<input id="external_legend" name="external_legend" type="tel" '
            'form="application"></legend>'
            '<input id="external_disabled" name="external_disabled" type="text" '
            'form="application"></fieldset>'
            '<label for="external_own_disabled">Full name</label>'
            '<input id="external_own_disabled" name="external_own_disabled" '
            'type="text" form="application" disabled>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", external, route_url=self.route_url),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [
                    {"id": "external_enabled", "name": "external_enabled",
                     "type": "email", "required": False, "review_reason": None},
                    {"id": "external_legend", "name": "external_legend",
                     "type": "tel", "required": False, "review_reason": None},
                ],
            },
        )

        wrapping = (
            '<form id="application"><label>Group label'
            '<input id="disabled_first" name="disabled_first" type="text" disabled>'
            '<input id="enabled_second" name="enabled_second" type="text">'
            '</label></form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", wrapping, route_url=self.route_url),
            {
                "status": "ANALYZED",
                "reason": None,
                "fields": [{
                    "id": "enabled_second", "name": "enabled_second", "type": "text",
                    "required": False, "review_reason": None,
                }],
            },
        )

    def test_disabled_hidden_input_does_not_consume_wrapping_label(self):
        inside_first_legend = (
            '<form id="application"></form>'
            '<fieldset disabled><legend>'
            '<label>Social Security number '
            '<input id="hidden_decoy" name="hidden_decoy" type="hidden" disabled '
            'form="application">'
            '<input id="external_owned" name="external_owned" type="text" '
            'form="application"></label>'
            '</legend><label>Group label '
            '<input id="fieldset_disabled" name="fieldset_disabled" type="text">'
            '</label></fieldset>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", inside_first_legend, route_url=self.route_url,
            ),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                "fields": [{
                    "id": "external_owned", "name": "external_owned",
                    "type": "text", "required": False,
                    "review_reason": "SENSITIVE_FIELD",
                }],
            },
        )

        in_form = (
            '<form id="application"><label>Social Security number '
            '<input id="hidden_decoy" name="hidden_decoy" type="hidden" disabled>'
            '<input id="answer" name="answer" type="text"></label>'
            '<input id="active" name="active" type="text">'
            '<input id="active" name="disabled_alias" type="hidden" disabled>'
            '</form>'
        )
        self.assertEqual(
            analyze_form_html("greenhouse", in_form, route_url=self.route_url),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "AMBIGUOUS_CONTROL_IDENTITY",
                "fields": [
                    {
                        "id": "answer", "name": "answer", "type": "text",
                        "required": False, "review_reason": "SENSITIVE_FIELD",
                    },
                    {
                        "id": "active", "name": "active", "type": "text",
                        "required": False, "review_reason": "AMBIGUOUS_FIELD",
                    },
                ],
            },
        )

    def test_duplicate_label_targets_across_enabled_and_disabled_fieldsets_fail_closed(self):
        disabled_first = (
            '<form id="application">'
            '<fieldset disabled><legend>Archived contact</legend>'
            '<label for="contact">Social Security number</label>'
            '<input id="contact" name="archived_contact" type="text"></fieldset>'
            '<fieldset><legend>Current contact</legend>'
            '<label for="contact">Email</label>'
            '<input id="contact" name="current_contact" type="text" '
            'aria-label="Current contact"></fieldset>'
            '</form>'
        )
        self.assertEqual(
            analyze_form_html(
                "greenhouse", disabled_first, route_url=self.route_url,
            ),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "AMBIGUOUS_CONTROL_IDENTITY",
                "fields": [{
                    "id": "contact", "name": "current_contact", "type": "text",
                    "required": False, "review_reason": "AMBIGUOUS_FIELD",
                }],
            },
        )

        enabled_first = (
            '<form id="application">'
            '<fieldset><legend>Current contact</legend>'
            '<label for="contact">Email</label>'
            '<input id="contact" name="current_contact" type="text"></fieldset>'
            '<fieldset disabled><legend>Archived contact</legend>'
            '<label for="contact">Social Security number</label>'
            '<input id="contact" name="archived_contact" type="text"></fieldset>'
            '</form>'
        )
        report = analyze_form_html(
            "greenhouse", enabled_first, route_url=self.route_url,
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(
            [field["review_reason"] for field in report["fields"]],
            ["SENSITIVE_FIELD"],
        )
        self.assertNotIn("Social Security number", json.dumps(report))

    def test_nearby_text_does_not_cross_into_another_fields_wrapper(self):
        wrapped = (
            '<form>'
            '<div><input id="email" name="email" type="email"></div>'
            '<div><p>Social Security number</p>'
            '<input id="q1" name="q1" type="text"></div>'
            '</form>'
        )
        direct = (
            '<form><input id="email" name="email" type="email">'
            '<p>Social Security number</p>'
            '<input id="q1" name="q1" type="text"></form>'
        )
        for markup in (wrapped, direct):
            with self.subTest(markup=markup):
                report = analyze_form_html("greenhouse", markup,
                                           route_url=self.route_url)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                by_id = {field["id"]: field for field in report["fields"]}
                self.assertIsNone(by_id["email"]["review_reason"])
                self.assertEqual(by_id["q1"]["review_reason"], "SENSITIVE_FIELD")


if __name__ == "__main__":
    unittest.main()
