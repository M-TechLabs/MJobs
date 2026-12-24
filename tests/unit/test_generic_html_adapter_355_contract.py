"""Synthetic acceptance contracts for the Generic HTML application adapter.

These tests cover MJ-REQ-122.A10 / issue #355 using only sanitized local
fixtures. They never fetch a page, launch a browser, fill a control, select a
document, submit an application, or claim confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.generic_html import GenericHTMLApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import capabilities, normalize_route


ROUTE = "https://careers.example.test/jobs/42"
FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "generic_html_application_form.html"
)
PRIVATE_MARKERS = (
    "PRIVATE-GENERIC-HIDDEN-TOKEN",
    "PRIVATE-GENERIC-NAME",
    "private-generic@example.invalid",
    "PRIVATE-GENERIC-PHONE",
    "PRIVATE-GENERIC-ANSWER",
    "PRIVATE-GENERIC-ANSWER-MARKUP",
    "PRIVATE-GENERIC-SSN",
    "PRIVATE-GENERIC-PASSWORD",
    "PRIVATE-OPTION-VALUE",
    "Why do you want to work here?",
    "Best number to reach you?",
    "Social Security number",
    "Portal password",
    "Country One",
)


def _offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class GenericHTMLAdapterContract355Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = GenericHTMLApplicationAdapter()
        self.html = FIXTURE_PATH.read_text(encoding="utf-8")

    def test_capabilities_are_exact_and_review_only(self):
        self.assertEqual(capabilities("generic_html"), {
            "route_normalization": True,
            "bounded_control_recognition": True,
            "human_review_for_unknown_fields": True,
            "form_metadata_extraction": True,
            "autofill": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })
        self.assertTrue(capabilities("generic_html")["human_review_for_unknown_fields"])
        for report in (None, {}, {"status": "PASS", "fields": []},
                       {"status": "UNKNOWN", "fields": []}):
            with self.subTest(report=report):
                self.assertTrue(self.adapter.requires_human_review(report))

    def test_deterministic_fixture_is_value_free_and_review_required(self):
        first_socket, second_socket, browser = _offline_sentinels()
        with first_socket, second_socket, browser:
            first = analyze_application_form("generic_html", self.html, route_url=ROUTE)
            second = analyze_application_form(
                "generic_html", FIXTURE_PATH.read_bytes(), route_url=ROUTE,
            )
            direct = self.adapter.analyze_form(self.html)

        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "full-name", "name": "full_name", "type": "text",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "email", "name": "email", "type": "email",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "phone", "name": "phone", "type": "tel",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "availability", "name": "availability", "type": "textarea",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "ssn", "name": "ssn", "type": "text",
                 "required": False, "review_reason": "SENSITIVE_FIELD"},
                {"id": "password", "name": "password", "type": "password",
                 "required": False, "review_reason": "CREDENTIAL_FIELD"},
                {"id": "resume", "name": "resume", "type": "file",
                 "required": False, "review_reason": "SENSITIVE_FIELD"},
                {"id": "country", "name": "country", "type": "select",
                 "required": True, "review_reason": "UNKNOWN_QUESTION"},
            ],
        }
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertEqual(direct, expected)
        serialized = json.dumps(first, sort_keys=True)
        for marker in (*PRIVATE_MARKERS, ROUTE, "<form", "value="):
            self.assertNotIn(marker, serialized)
        for marker in ("submission", "confirmation", "autofill"):
            self.assertNotIn(marker, serialized)
        for field in first["fields"]:
            self.assertEqual(
                set(field), {"id", "name", "type", "required", "review_reason"},
            )
            self.assertIsInstance(field["review_reason"], str)
        self.assertTrue(self.adapter.requires_human_review(first))

    def test_custom_prompts_under_known_names_never_authorize_analysis(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want this synthetic role?"></form>',
            '<form><label for="phone">Phone</label>'
            '<input id="phone" name="phone" type="tel" '
            'placeholder="Why do you want this synthetic role?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Why do you want this synthetic role?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="質問"></form>',
        )
        for markup in blocked:
            with self.subTest(markup=markup):
                report = analyze_application_form("generic_html", markup, route_url=ROUTE)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
                self.assertNotIn("Why do you want this synthetic role?", json.dumps(report))
                self.assertNotIn("質問", json.dumps(report))
                self.assertTrue(self.adapter.requires_human_review(report))

        known = analyze_application_form(
            "generic_html",
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Email address"></form>',
            route_url=ROUTE,
        )
        self.assertEqual(known["status"], "REVIEW_REQUIRED")
        self.assertEqual(known["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(known["fields"][0]["review_reason"], "UNKNOWN_QUESTION")

    def test_raw_route_identity_is_validated_before_url_normalization(self):
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "generic_html",
                "url": "https://Careers.Example.Test/jobs/42?source=é",
            }),
            {
                "provider": "generic_html",
                "tenant": "careers.example.test",
                "url": "https://careers.example.test/jobs/42?source=é",
            },
        )
        rejected = (
            " https://careers.example.test/jobs/42",
            "https://careers.example.test/jobs/42 ",
            "https://careers.example.test/jobs/42/é",
            "https://café.example.test/jobs/42",
            "https://careers.example.test/jobs/42\t",
            "https://careers.example.test/jobs/42/with space",
        )
        for url in rejected:
            with self.subTest(url=url):
                self.assertIsNone(self.adapter.normalize_route({
                    "provider": "generic_html", "url": url,
                }))
                self.assertIsNone(normalize_route(
                    "generic_html", {"provider": "generic_html", "url": url},
                ))
                self.assertIsNone(normalize_application_route("generic_html", url))

        self.assertEqual(
            normalize_application_route("generic_html", ROUTE),
            {"provider": "generic_html", "tenant": "careers.example.test", "url": ROUTE},
        )
        self.assertIsNone(normalize_application_route(
            "generic_html", ROUTE, route_metadata={"requisition": "é"},
        ))
        self.assertEqual(
            normalize_application_route(
                "generic_html", f"{ROUTE}?source=é",
                route_metadata={"tenant": "careers.example.test", "requisition": "job-42"},
            ),
            {
                "provider": "generic_html",
                "tenant": "careers.example.test",
                "url": f"{ROUTE}?source=é",
            },
        )

    def test_phone_like_identifiers_are_not_persisted(self):
        markup = (
            "<form>"
            '<label for="contact">Contact</label>'
            '<input id="15551234567" name="15551234567" type="tel">'
            '<label for="backup">Backup contact</label>'
            '<input id="backup" name="15559876543" type="tel">'
            "</form>"
        )
        report = self.adapter.analyze_form(markup)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["fields"], [
            {"id": None, "name": None, "type": "tel", "required": False,
             "review_reason": "UNSAFE_IDENTIFIER"},
            {"id": "backup", "name": None, "type": "tel", "required": False,
             "review_reason": "UNSAFE_IDENTIFIER"},
        ])
        serialized = json.dumps(report)
        self.assertNotIn("15551234567", serialized)
        self.assertNotIn("15559876543", serialized)

    def test_textarea_prefilled_answer_markup_is_never_parsed_or_leaked(self):
        markup = (
            "<form>"
            '<label for="notes">Notes</label>'
            '<textarea id="notes" name="notes">PRIVATE-GENERIC-ANSWER '
            '<input id="PRIVATE-GENERIC-LEAK" name="PRIVATE-GENERIC-LEAK" type="text">'
            '<label for="email">Social Security number</label>'
            '<select id="PRIVATE-GENERIC-SELECT" name="PRIVATE-GENERIC-SELECT"></select>'
            "</textarea>"
            '<label for="email">Email</label>'
            '<input id="email" name="email" type="email">'
            "</form>"
        )
        expected = {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "notes", "name": "notes", "type": "textarea",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "email", "name": "email", "type": "email",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
            ],
        }
        self.assertEqual(self.adapter.analyze_form(markup), expected)
        self.assertEqual(
            analyze_application_form("generic_html", markup, route_url=ROUTE),
            expected,
        )
        serialized = json.dumps(expected, sort_keys=True)
        for marker in (
            "PRIVATE-GENERIC-ANSWER", "PRIVATE-GENERIC-LEAK",
            "PRIVATE-GENERIC-SELECT", "Social Security number",
        ):
            self.assertNotIn(marker, serialized)

    def test_html_self_closing_rules_keep_raw_text_open_until_end_tag(self):
        textarea_form = (
            "<form>"
            '<textarea id="notes" name="notes"/>'
            '<input id="phantom" name="phantom" type="text">'
            "</textarea>"
            '<input id="real" name="real" type="text">'
            "</form>"
        )
        self.assertEqual(self.adapter.analyze_form(textarea_form), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [
                {"id": "notes", "name": "notes", "type": "textarea",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
                {"id": "real", "name": "real", "type": "text",
                 "required": False, "review_reason": "UNKNOWN_QUESTION"},
            ],
        })
        for unclosed in (
            '<form><textarea id="notes" name="notes"/>'
            '<input id="phantom" name="phantom" type="text"></form>',
            '<form><script/><input id="phantom" name="phantom" type="text"></form>',
            '<form><label for="email"/>Email<input id="email" name="email"></form>',
        ):
            with self.subTest(unclosed=unclosed):
                self.assertEqual(self.adapter.analyze_form(unclosed), {
                    "status": "UNKNOWN",
                    "reason": "FORM_STRUCTURE_UNSUPPORTED",
                    "fields": [],
                })

        script_form = (
            '<form><script/><label for="email">Email</label>'
            '<input id="phantom" name="phantom" type="email"></script>'
            '<input id="real" name="real" type="text"></form>'
        )
        self.assertEqual(self.adapter.analyze_form(script_form)["fields"], [
            {"id": "real", "name": "real", "type": "text",
             "required": False, "review_reason": "UNKNOWN_QUESTION"},
        ])
        label_form = (
            '<form><label for="ssn"/>Social Security number'
            '<input id="ssn" name="ssn" type="text"></label></form>'
        )
        label_report = self.adapter.analyze_form(label_form)
        self.assertEqual(label_report["fields"], [
            {"id": "ssn", "name": "ssn", "type": "text",
             "required": False, "review_reason": "SENSITIVE_FIELD"},
        ])
        self.assertNotIn("Social Security number", json.dumps(label_report))

    def test_self_closing_form_void_controls_and_option_markup_follow_html_rules(self):
        self.assertEqual(
            self.adapter.analyze_form(
                '<form/><input id="email" name="email" type="email" /></form>',
            ),
            {
                "status": "REVIEW_REQUIRED",
                "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                "fields": [{
                    "id": "email", "name": "email", "type": "email",
                    "required": False, "review_reason": "UNKNOWN_QUESTION",
                }],
            },
        )
        option_form = (
            '<form><select id="country" name="country" required>'
            '<option value="x"><input id="phantom" name="phantom" type="text">'
            "Country One</option></select></form>"
        )
        self.assertEqual(self.adapter.analyze_form(option_form), {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": "country", "name": "country", "type": "select",
                "required": True, "review_reason": "UNKNOWN_QUESTION",
            }],
        })
        for unsupported in (
            '<form/><input id="email" name="email" type="email">',
            '<form><select id="country" name="country">'
            '<option value="x">Country One</select></form>',
        ):
            with self.subTest(unsupported=unsupported):
                self.assertEqual(self.adapter.analyze_form(unsupported), {
                    "status": "UNKNOWN",
                    "reason": "FORM_STRUCTURE_UNSUPPORTED",
                    "fields": [],
                })


if __name__ == "__main__":
    unittest.main()
