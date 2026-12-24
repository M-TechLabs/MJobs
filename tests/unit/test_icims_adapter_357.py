"""Deterministic acceptance contract for the review-first iCIMS adapter.

This suite exercises only local route normalization, supplied synthetic markup,
the review predicate, and value-free projections. It never fetches a provider
page, launches a browser, uploads a document, fills a live form, or submits an
application.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.icims import ICIMSApplicationAdapter
from services.applications.adapters.lever_markup import analyze_lever_markup
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "adapter_357" / "icims"
ROUTE = "https://careers-example.icims.com/jobs/6534/hr-it--project-manager/job"
PRIVATE_MARKER = re.compile(r"PRIVATE_[A-Z0-9_]+")
EXPECTED_CAPABILITIES = {
    "route_normalization": True,
    "form_metadata_extraction": True,
    "human_review_for_uncertainty": True,
    "mock_fixture_upload": False,
    "document_upload": False,
    "live_form_interaction": False,
    "submission": False,
}


@contextmanager
def _offline_sentinels():
    with (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    ):
        yield


class ICIMSAdapterAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ICIMSApplicationAdapter()

    def test_capabilities_are_exact_and_unsupported_actions_are_absent(self):
        self.assertEqual(self.adapter.capabilities(), EXPECTED_CAPABILITIES)
        self.assertTrue(all(type(value) is bool
                            for value in self.adapter.capabilities().values()))
        for entrypoint in (
            "normalize_route", "analyze_form", "requires_human_review",
        ):
            with self.subTest(entrypoint=entrypoint):
                self.assertTrue(callable(getattr(self.adapter, entrypoint, None)))
        for forbidden in (
            "fill", "click", "set_input_files", "submit", "autofill",
            "confirmation", "upload_mock_fixture_documents", "analyze_page",
            "validate_page",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertFalse(callable(getattr(self.adapter, forbidden, None)))

    def test_route_normalization_is_exact_for_canonical_icims_routes(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "icims",
            "url": ROUTE + "?mode=apply&source=fixture",
            "tenant": "example",
            "requisition": "6534",
        }), {
            "provider": "icims",
            "tenant": "example",
            "requisition": "6534",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "ICIMS",
            "url": "https://careers-example.icims.com/jobs/6534/"
                   "Senior-HR-Specialist/job",
        }), {
            "provider": "icims",
            "tenant": "example",
            "requisition": "6534",
            "url": "https://careers-example.icims.com/jobs/6534/"
                   "Senior-HR-Specialist/job",
        })
        self.assertEqual(normalize_application_route("icims", ROUTE), {
            "provider": "icims",
            "tenant": "example",
            "requisition": "6534",
            "url": ROUTE,
        })
        self.assertEqual(normalize_application_route(
            "icims", ROUTE, route_metadata={
                "tenant": "example", "requisition": "6534",
            }), {
            "provider": "icims",
            "tenant": "example",
            "requisition": "6534",
            "url": ROUTE,
        })

    def test_route_normalization_rejects_untrusted_or_malformed_shapes(self):
        invalid = (
            {"provider": "greenhouse", "url": ROUTE},
            {"provider": "icims", "url": ROUTE.replace("https://", "http://")},
            {"provider": "icims", "url": "https://user@" + ROUTE[len("https://"):]},
            {"provider": "icims", "url": ROUTE.replace(".icims.com", ".icims.com:443")},
            {"provider": "icims", "url": ROUTE + "#apply"},
            {"provider": "icims", "url": ROUTE + "\\path"},
            {"provider": "icims", "url": ROUTE + "\n"},
            {"provider": "icims", "url": " " + ROUTE},
            {"provider": "icims", "url": ROUTE + "/apply"},
            {"provider": "icims", "url": ROUTE.replace("/jobs/6534/", "/jobs/%2f6534/")},
            {"provider": "icims", "url": ROUTE.replace(".icims.com", ".icims.com.evil.test")},
            {"provider": "icims", "url": ROUTE.replace("hr-it--project-manager", "role-\u212aelvin")},
            {"provider": "icims", "url": ROUTE.replace(".icims.com", ".icims.com") + "?q=" + "a" * 2100},
            {"provider": "icims", "url": ROUTE, "tenant": "other"},
            {"provider": "icims", "url": ROUTE, "requisition": "54321"},
            {"provider": "icims", "url": None},
            {"provider": "icims"},
            "not-a-mapping",
            None,
        )
        for route in invalid:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(normalize_application_route(
            "icims", ROUTE.replace("careers-example", "careers-example.evil"),
        ))
        self.assertIsNone(normalize_application_route("lever", ROUTE))

    def test_fixture_reports_match_exact_goldens_and_stay_value_free(self):
        expected = json.loads((FIXTURES / "expected_reports.json").read_text(
            encoding="utf-8"))
        fixture_names = sorted(path.name for path in FIXTURES.glob("*.html"))
        self.assertEqual(sorted(expected), fixture_names)
        self.assertEqual(len(fixture_names), 20)

        with _offline_sentinels():
            for name in fixture_names:
                with self.subTest(fixture=name):
                    markup = (FIXTURES / name).read_text(encoding="utf-8")
                    first = analyze_application_form(
                        "icims", markup, route_url=ROUTE)
                    second = analyze_application_form(
                        "icims", markup, route_url=ROUTE)
                    self.assertEqual(first, second, "analysis must be deterministic")
                    self.assertEqual(first, expected[name])
                    self.assertEqual(set(first), {"status", "reason", "fields"})
                    self.assertIsInstance(first["fields"], list)
                    serialized = json.dumps(first, sort_keys=True)
                    for marker in PRIVATE_MARKER.findall(markup):
                        self.assertNotIn(marker, serialized)
                    self.assertNotIn("submission", serialized)
                    self.assertNotIn("confirmation", serialized)
                    for field in first["fields"]:
                        self.assertEqual(set(field), {
                            "id", "name", "type", "required", "review_reason",
                        })

                    analysis = analyze_lever_markup(markup)
                    if first["status"] == "ANALYZED":
                        self.assertEqual(analysis["status"], "PASS")
                        self.assertFalse(self.adapter.requires_human_review(analysis))
                    elif (analysis["status"] == "PASS"
                          and any(field["review_reason"] not in
                                  (None, "REQUIRED_FIELD_REVIEW")
                                  for field in first["fields"])):
                        self.assertTrue(self.adapter.requires_human_review(analysis))

            self.assertEqual(
                analyze_application_form(
                    "icims",
                    (FIXTURES / "standard_contact.html").read_bytes(),
                    route_url=ROUTE,
                ),
                expected["standard_contact.html"],
            )
            self.assertEqual(
                analyze_application_form(
                    "icims", "<form></form>", route_url=ROUTE),
                {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
            )
            self.assertEqual(
                analyze_application_form(
                    "icims", "<form></form>", route_url="https://evil.example/jobs/1/job"),
                {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []},
            )

    def test_unsupported_control_types_require_review_even_with_known_prompts(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="file" aria-label="Email"></form>',
            '<form><label for="website">Website</label>'
            '<input id="website" name="website" type="file"></form>',
            '<form><label>Email<textarea name="note">PRIVATE_NOTE</textarea></label></form>',
            '<form><label for="email">Email</label>'
            '<textarea id="email" name="email">PRIVATE_NOTE</textarea></form>',
            '<form><input id="email" name="email" type="hidden" aria-label="Email"></form>',
            '<form><input id="email" name="email" type="submit" aria-label="Email"></form>',
            '<form><input id="email" name="email" type="range" aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="password"></form>',
        )
        for markup in blocked:
            with self.subTest(markup=markup):
                analysis = analyze_lever_markup(markup)
                self.assertTrue(self.adapter.requires_human_review(analysis))
                report = analyze_application_form(
                    "icims", markup, route_url=ROUTE)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertTrue(all(field["review_reason"] for field in report["fields"]))
                self.assertNotIn("PRIVATE_NOTE", json.dumps(report))

        allowed = analyze_lever_markup(
            '<form><label for="country">Country</label>'
            '<select id="country" name="country"><option>United States</option></select>'
            '<label for="email">Email</label>'
            '<input id="email" name="email" type="email"></form>'
        )
        self.assertFalse(self.adapter.requires_human_review(allowed))

    def test_textarea_values_and_self_closing_markup_fail_closed(self):
        wrapped = analyze_lever_markup(
            (FIXTURES / "wrapped_textarea.html").read_text(encoding="utf-8"))
        self.assertEqual(wrapped["status"], "PASS")
        self.assertEqual(wrapped["fields"][0]["labels"], ["Email address"])
        self.assertNotIn("PRIVATE_", json.dumps(wrapped))

        markup_value = analyze_lever_markup(
            (FIXTURES / "textarea_markup.html").read_text(encoding="utf-8"))
        self.assertEqual(
            [field["name"] for field in markup_value["fields"]],
            ["note", "email"],
        )
        self.assertNotIn("phantom", json.dumps(markup_value))
        self.assertNotIn("PRIVATE_", json.dumps(markup_value))

        unclosed = analyze_lever_markup(
            '<form><textarea name="note">PRIVATE_UNCLOSED')
        self.assertEqual(unclosed, {
            "status": "UNKNOWN", "reason": "MARKUP_PARSE_FAILED", "fields": [],
        })
        self.assertEqual(analyze_application_form(
            "icims", '<form><textarea name="note">PRIVATE_UNCLOSED',
            route_url=ROUTE), {
            "status": "REVIEW_REQUIRED",
            "reason": "MARKUP_PARSE_FAILED",
            "fields": [],
        })

        closed = analyze_lever_markup(
            '<form><label>Cover note '
            '<textarea name="note"/>PRIVATE_SELF_CLOSING_VALUE</textarea>'
            '</label></form>'
        )
        self.assertEqual(closed["status"], "PASS")
        self.assertNotIn("PRIVATE_SELF_CLOSING_VALUE", json.dumps(closed))
        report = analyze_application_form(
            "icims",
            '<form><label>Cover note '
            '<textarea name="note"/>PRIVATE_SELF_CLOSING_VALUE</textarea>'
            '</label></form>',
            route_url=ROUTE,
        )
        self.assertEqual(report, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_REQUIRES_HUMAN_REVIEW",
            "fields": [{
                "id": None, "name": "note", "type": "textarea",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            }],
        })
        self.assertNotIn("PRIVATE_SELF_CLOSING_VALUE", json.dumps(report))
        for markup in (
            '<form><textarea name="note"/></form>',
            '<form><textarea name="note" /></form>',
            '<form><label>Cover note <textarea name="note"/>'
            'PRIVATE_SELF_CLOSING_VALUE</label></form>',
        ):
            with self.subTest(markup=markup):
                self.assertEqual(analyze_application_form(
                    "icims", markup, route_url=ROUTE), {
                    "status": "REVIEW_REQUIRED",
                    "reason": "MARKUP_PARSE_FAILED",
                    "fields": [],
                })

    def test_custom_or_non_ascii_prompts_override_known_identifiers(self):
        for markup in (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'placeholder="Why do you want to work here?"></form>',
            '<form><label for="email">\u7535\u5b50\u90ae\u4ef6</label>'
            '<input id="email" name="email" type="email"></form>',
            '<form><input id="email" name="email" type="email" '
            'aria-label="\u0647\u0630\u0627 \u0633\u0624\u0627\u0644 \u0645\u062e\u0635\u0635"></form>',
        ):
            with self.subTest(markup=markup):
                report = analyze_application_form(
                    "icims", markup, route_url=ROUTE)
                self.assertEqual(report, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                    "fields": [{
                        "id": "email", "name": "email", "type": "email",
                        "required": False, "review_reason": "UNKNOWN_QUESTION",
                    }],
                })

    def test_bytes_size_invalid_encoding_and_malformed_inputs_fail_closed(self):
        self.assertEqual(analyze_application_form(
            "icims", b"\xff\xfe<form></form>", route_url=ROUTE), {
            "status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": [],
        })
        self.assertEqual(analyze_application_form(
            "icims", "<form>" + "a" * 100_001 + "</form>", route_url=ROUTE), {
            "status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": [],
        })
        self.assertEqual(analyze_application_form(
            "icims", object(), route_url=ROUTE), {
            "status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": [],
        })


if __name__ == "__main__":
    unittest.main()
