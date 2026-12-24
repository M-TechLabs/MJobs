"""Deterministic acceptance contract for the review-first Lever adapter.

This suite covers only local route normalization, supplied synthetic markup,
the review predicate, and loopback-only fixture upload rejection. It never
fetches a provider page, launches a browser, uploads a document to a public
ATS, fills a live form, or submits an application.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.lever import LeverApplicationAdapter
from services.applications.adapters.lever_markup import analyze_lever_markup
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "adapter_347" / "lever"
ROUTE = "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"
EU_ROUTE = ROUTE.replace("jobs.lever.co", "jobs.eu.lever.co")
PRIVATE_MARKER = re.compile(r"PRIVATE_[A-Z0-9_]+")
EXPECTED_CAPABILITIES = {
    "route_normalization": True,
    "form_metadata_extraction": True,
    "human_review_for_uncertainty": True,
    "mock_fixture_field_fill": True,
    "mock_fixture_confirmation": True,
    "mock_fixture_upload": True,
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


class LeverAdapterAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.adapter = LeverApplicationAdapter()

    def test_capabilities_are_exact_and_unsupported_actions_are_absent(self):
        self.assertEqual(self.adapter.capabilities(), EXPECTED_CAPABILITIES)
        self.assertTrue(all(type(value) is bool
                            for value in self.adapter.capabilities().values()))
        for entrypoint in (
            "normalize_route", "analyze_page", "validate_page",
            "requires_human_review", "upload_mock_fixture_documents",
        ):
            with self.subTest(entrypoint=entrypoint):
                self.assertTrue(callable(getattr(self.adapter, entrypoint, None)))
        for forbidden in (
            "fill", "click", "set_input_files", "submit", "autofill", "confirmation",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertFalse(callable(getattr(self.adapter, forbidden, None)))

    def test_route_normalization_is_exact_for_global_and_eu_instances(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "lever", "url": ROUTE + "/apply?source=fixture",
        }), {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "lever",
            "url": EU_ROUTE.replace("example", "Example").replace(
                "123e4567-e89b-12d3-a456-426614174000",
                "123E4567-E89B-12D3-A456-426614174000",
            ),
        }), {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": EU_ROUTE,
        })
        regional = self.adapter.normalize_route({
            "provider": "lever", "url": EU_ROUTE, "tenant": "eu:example",
        })
        self.assertIsNotNone(regional)
        self.assertEqual(regional["tenant"], "eu:example")
        self.assertEqual(regional["url"], EU_ROUTE)
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "lever", "url": EU_ROUTE, "tenant": "global:example",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "lever", "url": ROUTE, "tenant": "eu:example",
        }))
        self.assertEqual(normalize_application_route("lever", ROUTE), {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": ROUTE,
        })
        self.assertEqual(
            normalize_application_route("lever", EU_ROUTE, route_metadata={
                "tenant": "eu:example",
            }),
            {
                "provider": "lever",
                "tenant": "eu:example",
                "requisition": "123e4567-e89b-12d3-a456-426614174000",
                "url": EU_ROUTE,
            },
        )

    def test_route_normalization_rejects_untrusted_or_malformed_shapes(self):
        invalid = (
            {"provider": "greenhouse", "url": ROUTE},
            {"provider": "lever", "url": ROUTE.replace("https://", "http://")},
            {"provider": "lever", "url": "https://jobs.lever.co.attacker.test/example/"
                                            "123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://user@jobs.lever.co/example/"
                                            "123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://jobs.lever.co:443/example/"
                                            "123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": ROUTE + "#fragment"},
            {"provider": "lever", "url": ROUTE + "\\path"},
            {"provider": "lever", "url": ROUTE + "\n"},
            {"provider": "lever", "url": " " + ROUTE},
            {"provider": "lever", "url": ROUTE + "/"},
            {"provider": "lever", "url": ROUTE + "/unknown"},
            {"provider": "lever", "url": "https://jobs.lever.co/example/"
                                            "not-a-posting-id"},
            {"provider": "lever", "url": "https://jobs.lever.co/example%2fother/"
                                            "123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://jobs.lever.coex\u00e4mple/"
                                            "123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": ROUTE + "?q=" + "a" * 2100},
            {"provider": "lever", "url": ROUTE, "tenant": "other"},
            {"provider": "lever", "url": ROUTE, "requisition": "other"},
            {"provider": "lever", "url": None},
            {"provider": "lever"},
            "not-a-mapping",
            None,
        )
        for route in invalid:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(normalize_application_route(
            "lever", ROUTE.replace("jobs.lever.co", "jobs.lever.co.attacker.test"),
        ))
        self.assertIsNone(normalize_application_route("greenhouse", ROUTE))

    def test_bounded_markup_limit_and_apply_alias_fail_closed(self):
        from services.applications.adapters.lever_markup import MAX_MARKUP_LENGTH

        expected = json.loads((FIXTURES / "expected_reports.json").read_text(
            encoding="utf-8"))
        standard = (FIXTURES / "standard_contact.html").read_text(encoding="utf-8")
        self.assertEqual(normalize_application_route("lever", ROUTE + "/apply"), {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": ROUTE,
        })
        self.assertEqual(
            analyze_application_form(
                "lever", standard, route_url=ROUTE + "/apply"),
            expected["standard_contact.html"],
        )

        # Real Lever posting HTML exceeded the bounded read/analysis cap in the
        # live read-only validation. Any over-limit document must fail closed
        # through both the direct analyzer and provider dispatch without fields.
        oversized = (
            "<!doctype html><html><head>"
            + "x" * (MAX_MARKUP_LENGTH + 1)
            + "</head><body>" + standard + "</body></html>"
        )
        self.assertEqual(analyze_lever_markup(oversized), {
            "status": "UNKNOWN",
            "reason": "MARKUP_LIMIT_EXCEEDED",
            "fields": [],
        })
        self.assertEqual(analyze_application_form(
            "lever", oversized, route_url=ROUTE), {
            "status": "REVIEW_REQUIRED",
            "reason": "MARKUP_LIMIT_EXCEEDED",
            "fields": [],
        })
        self.assertEqual(analyze_application_form(
            "lever", oversized.encode("utf-8"), route_url=ROUTE + "/apply"), {
            "status": "REVIEW_REQUIRED",
            "reason": "MARKUP_LIMIT_EXCEEDED",
            "fields": [],
        })

    def test_fixture_reports_match_exact_goldens_and_stay_value_free(self):
        expected = json.loads((FIXTURES / "expected_reports.json").read_text(
            encoding="utf-8"))
        fixture_names = sorted(path.name for path in FIXTURES.glob("*.html"))
        self.assertEqual(sorted(expected), fixture_names)
        self.assertEqual(len(fixture_names), 17)

        with _offline_sentinels():
            for name in fixture_names:
                with self.subTest(fixture=name):
                    markup = (FIXTURES / name).read_text(encoding="utf-8")
                    first = analyze_application_form(
                        "lever", markup, route_url=ROUTE)
                    second = analyze_application_form(
                        "lever", markup, route_url=ROUTE)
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
                    else:
                        self.assertTrue(
                            analysis["status"] != "PASS"
                            or self.adapter.requires_human_review(analysis)
                        )

            self.assertEqual(
                analyze_application_form(
                    "lever",
                    (FIXTURES / "standard_contact.html").read_bytes(),
                    route_url=ROUTE,
                ),
                expected["standard_contact.html"],
            )
            self.assertEqual(
                analyze_application_form(
                    "lever", "<form></form>", route_url=EU_ROUTE),
                {"status": "REVIEW_REQUIRED", "reason": "NO_FORM_CONTROLS", "fields": []},
            )
            self.assertEqual(
                analyze_application_form(
                    "lever", "<form></form>", route_url="https://jobs.lever.co.evil/a/b"),
                {"status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": []},
            )

    def test_textarea_values_never_leak_into_labels_or_phantom_controls(self):
        wrapped = (FIXTURES / "wrapped_textarea.html").read_text(encoding="utf-8")
        raw = analyze_lever_markup(wrapped)
        self.assertEqual(raw["status"], "PASS")
        note = next(field for field in raw["fields"] if field["name"] == "note")
        self.assertEqual(note["labels"], ["Cover note"])
        self.assertNotIn("PRIVATE_", json.dumps(raw))

        markup_value = (FIXTURES / "textarea_markup.html").read_text(encoding="utf-8")
        raw_markup = analyze_lever_markup(markup_value)
        self.assertEqual(
            [field["name"] for field in raw_markup["fields"]], ["note", "email"])
        self.assertNotIn("phantom", json.dumps(raw_markup))
        self.assertNotIn("PRIVATE_", json.dumps(raw_markup))

        unclosed = analyze_lever_markup(
            '<form><textarea name="note">PRIVATE_UNCLOSED')
        self.assertEqual(unclosed, {
            "status": "UNKNOWN", "reason": "MARKUP_PARSE_FAILED", "fields": [],
        })
        embedded_end = analyze_lever_markup(
            '<form><textarea name="note">value</form></textarea>'
            '<input id="email" name="email" type="email" aria-label="Email"></form>'
        )
        self.assertEqual(
            [field["name"] for field in embedded_end["fields"]],
            ["note", "email"],
        )

    def test_self_closing_non_void_markup_keeps_raw_text_and_fails_closed(self):
        closed = analyze_lever_markup(
            '<form><label>Cover note '
            '<textarea name="note"/>PRIVATE_SELF_CLOSING_VALUE</textarea>'
            '</label></form>'
        )
        self.assertEqual(closed["status"], "PASS")
        note = next(field for field in closed["fields"] if field["name"] == "note")
        self.assertEqual(note["labels"], ["Cover note"])
        self.assertNotIn("PRIVATE_SELF_CLOSING_VALUE", json.dumps(closed))
        report = analyze_application_form(
            "lever",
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

        # A self-closing slash never closes a non-void element, so an unclosed
        # textarea/form/label/raw-text element must fail closed instead of
        # returning PASS or exposing following content as labels or controls.
        unclosed = (
            '<form><textarea name="note"/></form>',
            '<form><textarea name="note" /></form>',
            '<form><textarea name="note"/>PRIVATE_SELF_CLOSING_VALUE</form>',
            '<form><label>Cover note <textarea name="note"/>'
            'PRIVATE_SELF_CLOSING_VALUE</label></form>',
        )
        for markup in unclosed:
            with self.subTest(markup=markup):
                self.assertEqual(analyze_lever_markup(markup), {
                    "status": "UNKNOWN",
                    "reason": "MARKUP_PARSE_FAILED",
                    "fields": [],
                })
                self.assertEqual(analyze_application_form(
                    "lever", markup, route_url=ROUTE), {
                    "status": "REVIEW_REQUIRED",
                    "reason": "MARKUP_PARSE_FAILED",
                    "fields": [],
                })

        # Self-closing ignored raw-text elements stay open until their real
        # end tag: embedded markup stays inert and unclosed ones fail closed.
        for tag in ("script", "style", "noscript", "template"):
            with self.subTest(tag=tag):
                closed_raw = analyze_lever_markup(
                    f'<form><{tag}/>PRIVATE_RAW_TEXT'
                    '<input id="phantom" name="phantom" type="email" aria-label="Email">'
                    f'</{tag}><label for="email">Email</label>'
                    '<input id="email" name="email" type="email"/></form>'
                )
                self.assertEqual(closed_raw["status"], "PASS")
                self.assertEqual(
                    [field["name"] for field in closed_raw["fields"]], ["email"])
                serialized = json.dumps(closed_raw)
                self.assertNotIn("PRIVATE_RAW_TEXT", serialized)
                self.assertNotIn("phantom", serialized)
                self.assertEqual(analyze_lever_markup(
                    f'<form><{tag}/>PRIVATE_RAW_TEXT</form>'), {
                    "status": "UNKNOWN",
                    "reason": "MARKUP_PARSE_FAILED",
                    "fields": [],
                })

        # Non-void form/label self-closing tags remain open; void inputs stay
        # valid with or without the self-closing slash.
        self.assertEqual(analyze_lever_markup(
            '<form/><label for="email">Email</label>'
            '<input id="email" name="email" type="email"/></form>'
        )["fields"][0]["name"], "email")
        self.assertEqual(analyze_lever_markup(
            '<form><label for="email"/><input id="email" name="email" '
            'type="email"></form>'
        ), {
            "status": "UNKNOWN",
            "reason": "MARKUP_PARSE_FAILED",
            "fields": [],
        })
        void = analyze_lever_markup(
            '<form><label>Email<input id="email" name="email" type="email"/>'
            '</label></form>'
        )
        self.assertEqual(void["status"], "PASS")
        self.assertEqual(void["fields"][0]["labels"], ["Email"])
        self.assertEqual(void["fields"][0]["name"], "email")

    def test_unsupported_control_types_require_review_even_with_known_prompts(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="file" aria-label="Email"></form>',
            '<form><label>Email<textarea name="note">PRIVATE_NOTE</textarea></label></form>',
            '<form><input id="email" name="email" type="hidden" aria-label="Email"></form>',
            '<form><input id="email" name="email" type="submit" aria-label="Email"></form>',
            '<form><input id="email" name="email" type="range" aria-label="Email"></form>',
            '<form><input id="email" name="email" type="password" aria-label="Email"></form>',
        )
        for markup in blocked:
            with self.subTest(markup=markup):
                analysis = analyze_lever_markup(markup)
                self.assertTrue(self.adapter.requires_human_review(analysis))
                report = analyze_application_form(
                    "lever", markup, route_url=ROUTE)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertNotIn("PRIVATE_NOTE", json.dumps(report))

        allowed = analyze_lever_markup(
            '<form><label for="country">Country</label>'
            '<select id="country" name="country"><option>United States</option></select>'
            '<label for="email">Email</label>'
            '<input id="email" name="email" type="email"></form>'
        )
        self.assertFalse(self.adapter.requires_human_review(allowed))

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
        ):
            with self.subTest(markup=markup):
                report = analyze_application_form(
                    "lever", markup, route_url=ROUTE)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(
                    report["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
                self.assertNotIn("Why do you want to work here?", json.dumps(report))
                self.assertNotIn("\u7535\u5b50\u90ae\u4ef6", json.dumps(report))

    def test_fixture_upload_rejects_public_origin_before_page_inspection(self):
        class PublicOriginPage:
            url = ROUTE

            def __getattr__(self, name):
                raise AssertionError(f"page.{name} inspected before origin rejection")

        with self.assertRaisesRegex(
                ValueError, "^GREENHOUSE_FIXTURE_ORIGIN_REQUIRED$"):
            self.adapter.upload_mock_fixture_documents(
                PublicOriginPage(), object(), object())

        calls = []

        def cancelled():
            calls.append("check")
            raise RuntimeError("controlled cancellation")

        with self.assertRaises(RuntimeError):
            self.adapter.upload_mock_fixture_documents(
                object(), object(), object(), check=cancelled)
        self.assertEqual(calls, ["check"])


if __name__ == "__main__":
    unittest.main()
