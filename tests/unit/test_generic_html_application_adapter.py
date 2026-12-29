"""Synthetic contract tests for the generic HTML safe baseline."""
import json
import unittest

from services.applications.adapters.generic_html import GenericHTMLApplicationAdapter
from services.applications.form_review_providers import analyze_application_form


class GenericHTMLApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = GenericHTMLApplicationAdapter()

    def test_capabilities_are_explicit_and_all_actions_remain_disabled(self):
        self.assertEqual(self.adapter.capabilities(), {
            "route_normalization": True,
            "bounded_control_recognition": True,
            "human_review_for_unknown_fields": True,
            "form_metadata_extraction": True,
            "autofill": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })

    def test_normalizes_https_route_without_fetching(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "generic_html",
            "url": "https://Careers.Example/jobs/42?source=fixture",
        }), {
            "provider": "generic_html",
            "tenant": "careers.example",
            "url": "https://careers.example/jobs/42?source=fixture",
        })

    def test_rejects_ambiguous_or_unsafe_routes(self):
        for route in (
            None,
            {"provider": "greenhouse", "url": "https://careers.example/jobs/42"},
            {"provider": "generic_html", "url": "http://careers.example/jobs/42"},
            {"provider": "generic_html", "url": "https://user@careers.example/jobs/42"},
            {"provider": "generic_html", "url": "https://careers.example:8443/jobs/42"},
            {"provider": "generic_html", "url": "https://careers.example/jobs%2fother"},
            {"provider": "generic_html", "url": "https://careers.example/jobs/../admin"},
            {"provider": "generic_html", "url": "https://careers.example/jobs/./apply"},
            {"provider": "generic_html", "url": r"https://careers.example/jobs\..\admin"},
            {"provider": "generic_html", "url": "https://careers.example/jobs/42#apply"},
            {"provider": "generic_html", "url": "https://careers.example/jobs/42",
             "host": "attacker.example"},
        ):
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))

    def test_recognizes_bounded_metadata_without_exposing_answers(self):
        report = self.adapter.recognize_controls([{
            "tag": "input", "input_type": "email", "name": "email",
            "label": "Email address",
        }])
        self.assertEqual(report["status"], "PASS")
        self.assertNotIn("value", json.dumps(report).casefold())
        self.assertNotIn("applicant@example.test", json.dumps(report))
        self.assertTrue(self.adapter.requires_human_review(report))

    def test_unknown_sensitive_ambiguous_and_malformed_controls_fail_closed(self):
        unknown = self.adapter.recognize_controls([{
            "tag": "textarea", "label": "Why do you want this role?",
            "name": "motivation",
        }])
        sensitive = self.adapter.recognize_controls([{
            "tag": "input", "input_type": "text", "label": "Social Security number",
        }])
        malformed = self.adapter.recognize_controls([{"tag": "button"}])
        oversized = self.adapter.recognize_controls([{
            "tag": "input", "name": f"field_{index}", "label": f"Field {index}",
        } for index in range(101)])
        for report in (unknown, sensitive, malformed, oversized,
                       {"status": "UNKNOWN", "fields": []}, None):
            with self.subTest(report=report):
                self.assertTrue(self.adapter.requires_human_review(report))
        self.assertEqual(oversized["reason"], "CONTROL_LIMIT_EXCEEDED")
        self.assertEqual(malformed["status"], "UNKNOWN")

    def test_supplied_html_projects_only_safe_fields_for_human_review(self):
        markup = (
            "<form>"
            "<label for='custom_q'>Why do you want this synthetic role?</label>"
            "<input id='custom_q' name='custom_question' type='text' required "
            "value='PRIVATE_FORM_VALUE'>"
            "<label for='ssn'>Social Security number</label>"
            "<input id='ssn' name='ssn' type='text' value='PRIVATE_SSN'>"
            "</form>"
        )
        report = analyze_application_form(
            "generic_html", markup,
            route_url="https://careers.example/jobs/42",
        )

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [
            {"id": "custom_q", "name": "custom_question", "type": "text",
             "required": True, "review_reason": "UNKNOWN_QUESTION"},
            {"id": "ssn", "name": "ssn", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
        ])
        serialized = json.dumps(report, sort_keys=True)
        for private in (
            "PRIVATE_FORM_VALUE", "PRIVATE_SSN", "Why do you want",
            "Social Security number", "<form", "value=",
        ):
            self.assertNotIn(private, serialized)

    def test_malformed_and_oversized_html_return_bounded_unknown(self):
        malformed = self.adapter.analyze_form("<form><form><input name='x'></form>")
        oversized = self.adapter.analyze_form(
            "<form><input name='x'></form>" + (" " * (2 * 1024 * 1024))
        )

        self.assertEqual(malformed, {
            "status": "UNKNOWN", "reason": "FORM_STRUCTURE_UNSUPPORTED", "fields": [],
        })
        self.assertEqual(oversized, {
            "status": "UNKNOWN", "reason": "HTML_TOO_LARGE", "fields": [],
        })

    def test_static_heading_legend_and_nearby_context_require_review_without_echo(self):
        cases = (
            ("heading",
             "<form><section><h2>Work authorization</h2>"
             "<input id='email' name='email' type='email'></section></form>",
             "SENSITIVE_FIELD", "Work authorization"),
            ("legend",
             "<form><fieldset><legend>Social Security number</legend>"
             "<input id='email' name='email' type='email'></fieldset></form>",
             "SENSITIVE_FIELD", "Social Security number"),
            ("nearby",
             "<form><p>Candidate password</p>"
             "<input id='email' name='email' type='email'></form>",
             "CREDENTIAL_FIELD", "Candidate password"),
        )
        for source, markup, expected_reason, marker in cases:
            with self.subTest(source=source):
                report = self.adapter.analyze_form(markup)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"], [{
                    "id": "email", "name": "email", "type": "email",
                    "required": False, "review_reason": expected_reason,
                }])
                serialized = json.dumps(report)
                self.assertNotIn(marker, serialized)
                self.assertNotIn("value", serialized.casefold())

    def test_oversized_static_context_fails_closed_without_echo(self):
        marker = "PRIVATE_CONTEXT_" + ("x" * 500)
        report = self.adapter.analyze_form(
            f"<form><h2>{marker}</h2><input name='email'></form>"
        )
        self.assertEqual(report, {
            "status": "UNKNOWN",
            "reason": "FORM_STRUCTURE_UNSUPPORTED",
            "fields": [],
        })
        self.assertNotIn("PRIVATE_CONTEXT_", json.dumps(report))

    def test_context_alias_conflicts_cannot_demote_sensitive_fields(self):
        markup = (
            '<form><label for="q1">Willing to travel</label>'
            '<p>Contact email</p>'
            '<input id="q1" name="q1" type="text"></form>'
        )
        report = self.adapter.analyze_form(markup)

        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        serialized = json.dumps(report)
        for marker in ("Willing to travel", "Contact email"):
            self.assertNotIn(marker, serialized)

    def test_nested_section_and_nearby_wrapper_context_stay_scoped(self):
        heading = self.adapter.analyze_form(
            '<form><section><h2>Social Security number</h2>'
            '<input id="inside" name="inside" type="text"></section>'
            '<input id="outside" name="outside" type="text"></form>'
        )
        by_id = {field["id"]: field for field in heading["fields"]}
        self.assertEqual(by_id["inside"]["review_reason"], "SENSITIVE_FIELD")
        self.assertEqual(by_id["outside"]["review_reason"], "UNKNOWN_QUESTION")

        nearby = self.adapter.analyze_form(
            '<form><div><input id="email" name="email"></div>'
            '<div><p>Social Security number</p>'
            '<input id="q1" name="q1"></div></form>'
        )
        by_id = {field["id"]: field for field in nearby["fields"]}
        self.assertEqual(by_id["email"]["review_reason"], "UNKNOWN_QUESTION")
        self.assertEqual(by_id["q1"]["review_reason"], "SENSITIVE_FIELD")

    def test_context_resumes_after_a_textarea_closes(self):
        report = self.adapter.analyze_form(
            '<form><textarea id="note" name="note">x</textarea>'
            '<h3>Social Security number</h3>'
            '<input id="q1" name="q1"></form>'
        )
        by_id = {field["id"]: field for field in report["fields"]}
        self.assertEqual(by_id["q1"]["review_reason"], "SENSITIVE_FIELD")

    def test_label_association_matches_rendered_scope_with_empty_or_hidden_legend(self):
        cases = (
            ("wrapping_label_first_control",
             '<form><label>Social Security number'
             '<fieldset><legend></legend>'
             '<input id="first_q" name="first_q" type="text">'
             '<input id="second_q" name="second_q" type="text">'
             '</fieldset></label></form>',
             {"first_q": "SENSITIVE_FIELD", "second_q": "UNKNOWN_QUESTION"}),
            ("explicit_for_while_wrapping",
             '<form><label for="target_q">Social Security number'
             '<fieldset><legend hidden></legend>'
             '<input id="wrapped_q" name="wrapped_q" type="text"></fieldset></label>'
             '<input id="target_q" name="target_q" type="text"></form>',
             {"wrapped_q": "UNKNOWN_QUESTION", "target_q": "SENSITIVE_FIELD"}),
            ("external_for_label",
             '<label for="target_q">Social Security number</label>'
             '<form><fieldset><legend></legend>'
             '<input id="target_q" name="target_q" type="text"></fieldset></form>',
             {"target_q": "SENSITIVE_FIELD"}),
        )
        for case_name, markup, expected in cases:
            with self.subTest(case=case_name):
                report = self.adapter.analyze_form(markup)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                by_id = {field["id"]: field for field in report["fields"]}
                for field_id, reason in expected.items():
                    self.assertEqual(by_id[field_id]["review_reason"], reason)
                self.assertNotIn("Social Security number", json.dumps(report))

    def test_duplicate_and_excluded_descendant_labels_preserve_scope_and_ambiguity(self):
        duplicate_for = (
            '<form><label for="dup">Social Security number</label>'
            '<input id="dup" name="first" type="text">'
            '<input id="dup" name="second" type="text"></form>'
        )
        report = self.adapter.analyze_form(duplicate_for)
        self.assertEqual(report["status"], "UNKNOWN")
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
        for case_name, markup in shadowed_cases:
            with self.subTest(case=case_name):
                report = self.adapter.analyze_form(markup)
                self.assertEqual(report["status"], "UNKNOWN")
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
        report = self.adapter.analyze_form(excluded_non_labelable)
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
        for case_name, markup in ambiguous_excluded:
            with self.subTest(case=case_name):
                report = self.adapter.analyze_form(markup)
                self.assertEqual(report["status"], "UNKNOWN")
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
        report = self.adapter.analyze_form(explicit_for_excluded)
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
        for case_name, markup in unresolved:
            with self.subTest(case=case_name):
                report = self.adapter.analyze_form(markup)
                self.assertEqual(report["status"], "UNKNOWN")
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
        report = self.adapter.analyze_form(explicit_preserved)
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
            self.adapter.analyze_form(multiple_forms),
            {"status": "UNKNOWN", "reason": "FORM_STRUCTURE_UNSUPPORTED", "fields": []},
        )

        textarea_raw = (
            '<form><textarea id="notes" name="notes">'
            'literal <form><input id="dup" name="phantom"></form>'
            '<label for="dup">Social Security number</label>'
            '<input id="dup" name="phantom_two"></textarea>'
            '<label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        report = self.adapter.analyze_form(textarea_raw)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [
            {"id": "notes", "name": "notes", "type": "textarea",
             "required": False, "review_reason": "UNKNOWN_QUESTION"},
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
        report = self.adapter.analyze_form(option_raw)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"], [
            {"id": "country", "name": "country", "type": "select",
             "required": False, "review_reason": "UNKNOWN_QUESTION"},
            {"id": "dup", "name": "applicant", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
        ])
        self.assertNotIn("Social Security number", json.dumps(report))

        self_closing_form = (
            '<form/><label for="dup">Social Security number</label>'
            '<input id="dup" name="applicant" type="text"></form>'
        )
        self.assertEqual(
            self.adapter.analyze_form(self_closing_form),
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
        self.assertEqual(self.adapter.analyze_form(external), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "ext_email", "name": "ext_email", "type": "text",
                "required": False, "review_reason": "SENSITIVE_FIELD",
            }],
        })

        external_before = (
            '<input id="ext_name" name="ext_name" type="text" form="application">'
            '<form id="application"></form>'
            '<label for="ext_name">Contact details</label>'
        )
        self.assertEqual(self.adapter.analyze_form(external_before), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "ext_name", "name": "ext_name", "type": "text",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })

        wrapping_external = (
            '<form id="application"></form>'
            '<label>Social Security number'
            '<input id="wrap_email" name="wrap_email" type="text" form="application">'
            '</label>'
        )
        report = self.adapter.analyze_form(wrapping_external)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Social Security number", json.dumps(report))

        explicit_inside = (
            '<form id="application"><section>'
            '<h2>Social Security number</h2>'
            '<label for="q1">Contact details</label>'
            '<input id="q1" name="q1" type="text" form="application">'
            '</section></form>'
        )
        report = self.adapter.analyze_form(explicit_inside)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(report["fields"][0]["review_reason"], "SENSITIVE_FIELD")

        only_foreign = (
            '<form id="application"><label for="ghost">Social Security number</label>'
            '<input id="ghost" name="ghost" type="text" form="missing"></form>'
        )
        self.assertEqual(
            self.adapter.analyze_form(only_foreign),
            {"status": "UNKNOWN", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        foreign_with_valid = (
            '<form id="application"><label for="ghost">Social Security number</label>'
            '<input id="ghost" name="ghost" type="text" form="missing">'
            '<input id="valid" name="valid" type="text"></form>'
        )
        self.assertEqual(self.adapter.analyze_form(foreign_with_valid), {
            "status": "UNKNOWN",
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
            self.adapter.analyze_form(no_form_id),
            {"status": "UNKNOWN", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        ambiguous_form_id = (
            '<span id="application"></span>'
            '<form id="application"><input id="q1" name="q1" type="text"></form>'
        )
        self.assertEqual(
            self.adapter.analyze_form(ambiguous_form_id),
            {"status": "UNKNOWN", "reason": "FORM_STRUCTURE_UNSUPPORTED", "fields": []},
        )

        for markup in (
                '<form id="outer"><input id="a" name="a" type="text">'
                '<form id="inner"><input id="b" name="b" type="text"></form></form>',
                '<form id="one"><input id="a" name="a" type="text"></form>'
                '<form id="two"><input id="b" name="b" type="text"></form>'):
            with self.subTest(markup=markup):
                self.assertEqual(
                    self.adapter.analyze_form(markup),
                    {"status": "UNKNOWN", "reason": "FORM_STRUCTURE_UNSUPPORTED",
                     "fields": []},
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
        self.assertEqual(self.adapter.analyze_form(conflicting_detached), {
            "status": "UNKNOWN",
            "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            "fields": [{
                "id": "valid", "name": "valid", "type": "text",
                "required": False, "review_reason": "AMBIGUOUS_FIELD",
            }],
        })

        detached_only = (
            '<template><form id="detached"></form></template>'
            '<input id="ghost" name="ghost" type="text" form="detached">'
        )
        self.assertEqual(
            self.adapter.analyze_form(detached_only),
            {"status": "UNKNOWN", "reason": "FORM_STRUCTURE_UNSUPPORTED", "fields": []},
        )

        detached_control = (
            '<form id="application"><input id="valid" name="valid" type="text"></form>'
            '<template><label for="decoy">Social Security number</label>'
            '<input id="decoy" name="decoy" type="text" form="application"></template>'
        )
        self.assertEqual(self.adapter.analyze_form(detached_control), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "valid", "name": "valid", "type": "text",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })

        noscript_detached = (
            '<form id="application"><input id="valid" name="valid" type="text"></form>'
            '<noscript><form id="detached"><input id="decoy" name="decoy"></form></noscript>'
            '<input id="ghost" name="ghost" type="text" form="detached">'
        )
        self.assertEqual(self.adapter.analyze_form(noscript_detached), {
            "status": "UNKNOWN",
            "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            "fields": [{
                "id": "valid", "name": "valid", "type": "text",
                "required": False, "review_reason": "AMBIGUOUS_FIELD",
            }],
        })

    def test_table_foster_parented_form_keeps_detached_controls_out_of_scope(self):
        fostered = (
            '<table><form id="application"><tr><td>'
            '<label>Group label<input id="detached" name="detached" type="text"></label>'
            '</td></tr></form></table>'
        )
        self.assertEqual(
            self.adapter.analyze_form(fostered),
            {"status": "UNKNOWN", "reason": "NO_FORM_CONTROLS", "fields": []},
        )

        explicit_owner = (
            '<table><form id="application"><tr>'
            '<td><input id="detached" name="detached" type="text"></td>'
            '<td><input id="owned" name="owned" type="text" '
            'form="application"></td></tr></form></table>'
        )
        self.assertEqual(self.adapter.analyze_form(explicit_owner), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "owned", "name": "owned", "type": "text",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })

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
        self.assertEqual(self.adapter.analyze_form(nested), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "legend_email", "name": "legend_email", "type": "email",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "enabled_email", "name": "enabled_email", "type": "email",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
            ],
        })

        disabled_only = (
            '<form id="application"><fieldset disabled><legend>Details</legend>'
            '<label for="disabled_name">Full name</label>'
            '<input id="disabled_name" name="disabled_name" type="text">'
            '</fieldset></form>'
        )
        self.assertEqual(
            self.adapter.analyze_form(disabled_only),
            {"status": "UNKNOWN", "reason": "NO_FORM_CONTROLS", "fields": []},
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
        self.assertEqual(self.adapter.analyze_form(external), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "external_enabled", "name": "external_enabled",
                 "type": "email", "required": False,
                 "review_reason": "UNKNOWN_QUESTION"},
                {"id": "external_legend", "name": "external_legend",
                 "type": "tel", "required": False,
                 "review_reason": "UNKNOWN_QUESTION"},
            ],
        })

        wrapping = (
            '<form id="application"><label>Group label'
            '<input id="disabled_first" name="disabled_first" type="text" disabled>'
            '<input id="enabled_second" name="enabled_second" type="text">'
            '</label></form>'
        )
        self.assertEqual(self.adapter.analyze_form(wrapping), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "enabled_second", "name": "enabled_second", "type": "text",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })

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
        self.assertEqual(self.adapter.analyze_form(inside_first_legend), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "external_owned", "name": "external_owned",
                "type": "text", "required": False,
                "review_reason": "SENSITIVE_FIELD",
            }],
        })

        in_form = (
            '<form id="application"><label>Social Security number '
            '<input id="hidden_decoy" name="hidden_decoy" type="hidden" disabled>'
            '<input id="answer" name="answer" type="text"></label>'
            '<input id="active" name="active" type="text">'
            '<input id="active" name="disabled_alias" type="hidden" disabled>'
            '</form>'
        )
        self.assertEqual(self.adapter.analyze_form(in_form), {
            "status": "UNKNOWN",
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
        })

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
        self.assertEqual(self.adapter.analyze_form(disabled_first), {
            "status": "UNKNOWN",
            "reason": "AMBIGUOUS_CONTROL_IDENTITY",
            "fields": [{
                "id": "contact", "name": "current_contact", "type": "text",
                "required": False, "review_reason": "AMBIGUOUS_FIELD",
            }],
        })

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
        report = self.adapter.analyze_form(enabled_first)
        self.assertEqual(report["status"], "UNKNOWN")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(
            [field["review_reason"] for field in report["fields"]],
            ["SENSITIVE_FIELD"],
        )
        self.assertNotIn("Social Security number", json.dumps(report))

    def test_static_select_options_drive_review_without_echo(self):
        sensitive = self.adapter.analyze_form(
            '<form><select id="q1" name="q1">'
            '<option value="private-g">Gender</option>'
            '<option value="private-o">Other</option></select></form>'
        )
        self.assertEqual(sensitive["status"], "REVIEW_REQUIRED")
        self.assertEqual(sensitive["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(sensitive["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        serialized = json.dumps(sensitive)
        for marker in ("Gender", "Other", "private-g", "private-o"):
            self.assertNotIn(marker, serialized)

        alias = self.adapter.analyze_form(
            '<form><select id="q1" name="q1">'
            '<option>Desired salary</option></select></form>'
        )
        self.assertEqual(alias["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertNotIn("Desired salary", json.dumps(alias))

        benign = self.adapter.analyze_form(
            '<form><select id="country" name="country">'
            '<option>United States</option><option>Canada</option>'
            '</select></form>'
        )
        self.assertEqual(benign["status"], "REVIEW_REQUIRED")
        self.assertEqual(benign["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(benign["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertNotIn("Canada", json.dumps(benign))

    def test_duplicate_names_across_input_types_fail_closed_in_static_html(self):
        report = self.adapter.analyze_form(
            '<form><input id="a" name="contact" type="text">'
            '<input id="b" name="contact" type="email"></form>'
        )
        self.assertEqual(report["status"], "UNKNOWN")
        self.assertEqual(report["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(
            [field["review_reason"] for field in report["fields"]],
            ["AMBIGUOUS_FIELD", "AMBIGUOUS_FIELD"],
        )


if __name__ == "__main__":
    unittest.main()
