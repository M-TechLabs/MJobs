"""Offline contract tests for the review-first Oracle Taleo adapter (MJ-REQ-122.L05).

Every fixture and assertion here is synthetic and in-process. These tests
never fetch a Taleo page, launch a browser, upload a document, fill a live
form, submit an application, or claim confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.taleo import TaleoApplicationAdapter
from services.applications.adapters.lever_markup import analyze_lever_markup
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
    providers,
)
from services.ats_detection.detector import detect_ats


ROUTE = "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345"
FIXTURE_DIR = (
    Path(__file__).resolve().parents[1] / "fixtures" / "adapter_360" / "taleo"
)
PRIVATE_MARKERS = (
    "PRIVATE-TALEO-NAME",
    "private-taleo@example.invalid",
    "PRIVATE-TALEO-EMAIL",
    "PRIVATE-TALEO-ANSWER",
    "PRIVATE-TALEO-PASSWORD",
    "PRIVATE-TALEO-SSN",
    "PRIVATE-TALEO-SITEKEY",
    "Why do you want to join this synthetic team?",
)


def _offline():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class TaleoApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = TaleoApplicationAdapter()

    def test_declares_exact_review_only_capabilities_without_action_surfaces(self):
        expected = {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        }
        self.assertEqual(self.adapter.capabilities(), expected)
        self.assertEqual(capabilities("oracle_taleo"), expected)
        self.assertFalse(expected.get("autofill", False))
        self.assertFalse(expected.get("confirmation", False))
        for action in (
            "fill", "click", "goto", "press_key", "set_input_files", "submit",
            "submit_application", "confirm", "upload_mock_fixture_documents",
        ):
            self.assertFalse(
                callable(getattr(self.adapter, action, None)),
                f"review-only adapter must not expose {action}",
            )

    def test_registry_wires_taleo_and_keeps_detection_application_unsupported(self):
        self.assertIn("oracle_taleo", providers())
        self.assertEqual(get_provider("oracle_taleo").provider, "oracle_taleo")
        first, second, browser = _offline()
        with first, second, browser:
            detected = detect_ats(ROUTE)
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "oracle_taleo")
        self.assertFalse(detected.application_supported)

    def test_normalizes_canonical_jobdetail_routes_and_requisitions(self):
        self.assertEqual(
            self.adapter.normalize_route({"provider": "oracle_taleo", "url": ROUTE}),
            {
                "provider": "oracle_taleo",
                "tenant": "acme",
                "requisition": "12345",
                "host": "acme.taleo.net",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "Oracle_Taleo",
                "url": (
                    "https://ACME.taleo.net/careersection/ex/jobdetail.ftl"
                    "?Job=12345&lang=en&utm_source=agg"
                ),
                "tenant": "ACME",
                "host": "ACME.taleo.net",
            }),
            {
                "provider": "oracle_taleo",
                "tenant": "acme",
                "requisition": "12345",
                "host": "acme.taleo.net",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "oracle_taleo",
                "url": (
                    "https://acme.taleo.net/careersection/1001/jobdetail.ftl"
                    "?job=Req_12A"
                ),
            }),
            {
                "provider": "oracle_taleo",
                "tenant": "acme",
                "requisition": "Req_12A",
                "host": "acme.taleo.net",
                "url": (
                    "https://acme.taleo.net/careersection/1001/jobdetail.ftl"
                    "?job=Req_12A"
                ),
            },
        )
        self.assertEqual(
            normalize_application_route(
                "oracle_taleo", ROUTE, route_metadata={
                    "tenant": "Acme", "requisition": "12345",
                    "host": "acme.taleo.net",
                },
            ),
            {
                "provider": "oracle_taleo",
                "tenant": "acme",
                "requisition": "12345",
                "host": "acme.taleo.net",
                "url": ROUTE,
            },
        )

    def test_rejects_noncanonical_origins_paths_queries_and_conflicting_identity(self):
        invalid = [
            "http://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://user@acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://user:pass@acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net:443/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net:8443/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net:/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345#apply",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345#",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl/?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345/extra",
            "https://acme.taleo.net/careersection/ex/jobsearch.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/application.jss?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail?job=12345",
            "https://acme.taleo.net/careersection//jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/extra/jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123%20x",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123%2F45",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&job=456",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&jobId=456",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&job-id=456",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&tenant=Other",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&companyId=Other",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&requisition=456",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&utm_source=a&utm_source=b",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&bad",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&=value",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=123&src=%C3%A9xample",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345\n",
            "https://acme.taleo.net/careersection/" + "s" * 65 + "/jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=" + "a" * 65,
            "https://www.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://careers.acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net.evil.test/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net@evil.test/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345\\evil",
            "https://-bad.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            "https://acme.taleo.net/careersection/Ａcme/jobdetail.ftl?job=12345",
            "https://acme.taleo.com/careersection/ex/jobdetail.ftl?job=12345",
            "https://" + "a" * 64 + ".taleo.net/careersection/ex/jobdetail.ftl?job=12345",
            ROUTE + "&x=" + "a" * 2048,
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(
                    self.adapter.normalize_route({"provider": "oracle_taleo", "url": url})
                )

        self.assertIsNone(
            self.adapter.normalize_route({"provider": "lever", "url": ROUTE})
        )
        self.assertIsNone(self.adapter.normalize_route(None))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "oracle_taleo", "url": ROUTE, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "oracle_taleo", "url": ROUTE, "requisition": "54321",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "oracle_taleo", "url": ROUTE, "host": "other.taleo.net",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "oracle_taleo", "url": ROUTE, "tenant": 7,
        }))

    def test_fixture_reports_are_deterministic_value_free_and_review_gated(self):
        expected = json.loads(
            (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
        )
        first, second, browser = _offline()
        with first, second, browser:
            for name, report_expected in expected.items():
                raw = (FIXTURE_DIR / name).read_bytes()
                text = raw.decode("utf-8")
                with self.subTest(fixture=name):
                    first_report = analyze_application_form(
                        "oracle_taleo", raw, route_url=ROUTE,
                    )
                    second_report = analyze_application_form(
                        "oracle_taleo", text, route_url=ROUTE,
                    )
                    self.assertEqual(first_report, report_expected)
                    self.assertEqual(first_report, second_report)
                    serialized = json.dumps(first_report, sort_keys=True)
                    for marker in PRIVATE_MARKERS:
                        self.assertNotIn(marker, serialized)
                    self.assertNotIn("submission", serialized)
                    self.assertNotIn("confirmation", serialized)
                    for field in first_report["fields"]:
                        self.assertEqual(
                            set(field),
                            {"id", "name", "type", "required", "review_reason"},
                        )

    def test_accessible_prompt_authority_blocks_custom_and_accepts_known_contact(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label>Email'
            '<input name="email" type="email" '
            'placeholder="Why do you want to work here?"></label></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" placeholder="Email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Émail"></form>',
            '<form><textarea id="email" name="email"></textarea></form>',
        )
        first, second, browser = _offline()
        with first, second, browser:
            for markup in blocked:
                with self.subTest(markup=markup):
                    report = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(
                        report["fields"][0]["review_reason"], "UNKNOWN_QUESTION"
                    )
                    self.assertNotIn("Why do you want to work here?", json.dumps(report))

            allowed = (
                '<form><label for="email">Email</label>'
                '<input id="email" name="email" type="email" placeholder="Email" '
                'aria-label="Email address"></form>',
                '<form><input id="email" name="email" type="email"></form>',
                '<form><input id="email" name="email" type="email" '
                'aria-label="Email"></form>',
                '<form><label for="phone">Phone number</label>'
                '<input id="phone" name="phone" type="tel"></form>',
            )
            for markup in allowed:
                with self.subTest(markup=markup):
                    report = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "ANALYZED", report)
                    self.assertIsNone(report["reason"])
                    self.assertIsNone(report["fields"][0]["review_reason"])

    def test_ambiguous_controls_and_route_and_input_failures_fail_closed(self):
        first, second, browser = _offline()
        with first, second, browser:
            ambiguous = analyze_application_form(
                "oracle_taleo",
                '<form><input id="same" name="email">'
                '<input id="same" name="other"></form>',
                route_url=ROUTE,
            )
            bad_route = analyze_application_form(
                "oracle_taleo", "<form></form>",
                route_url="https://acme.taleo.net.evil.test/careersection/ex/jobdetail.ftl?job=12345",
            )
            bad_markup = analyze_application_form(
                "oracle_taleo", object(), route_url=ROUTE,
            )
            too_large = analyze_application_form(
                "oracle_taleo", "x" * 100_001, route_url=ROUTE,
            )
            bad_bytes = analyze_application_form(
                "oracle_taleo", b"\xff\xfe", route_url=ROUTE,
            )

        self.assertEqual(ambiguous["status"], "REVIEW_REQUIRED")
        self.assertEqual(ambiguous["reason"], "AMBIGUOUS_CONTROL_IDENTITY")
        self.assertEqual(
            [field["review_reason"] for field in ambiguous["fields"]],
            ["AMBIGUOUS_FIELD", "AMBIGUOUS_FIELD"],
        )
        self.assertEqual(bad_route, {
            "status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": [],
        })
        self.assertEqual(bad_markup, {
            "status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": [],
        })
        self.assertEqual(too_large, {
            "status": "REVIEW_REQUIRED", "reason": "HTML_TOO_LARGE", "fields": [],
        })
        self.assertEqual(bad_bytes, {
            "status": "REVIEW_REQUIRED", "reason": "ANALYSIS_FAILED", "fields": [],
        })

    def test_textarea_raw_content_and_self_closing_markup_never_leak_or_flip_review(self):
        payloads = (
            '<form><label for="motivation">Why do you want to work here?</label>'
            '<textarea id="motivation" name="motivation">'
            '<input id="PRIVATE-TALEO-ANSWER" name="email" type="email" '
            'aria-label="Email"></textarea></form>',
            '<form><label>Email<textarea id="email" name="email">'
            'PRIVATE-TALEO-ANSWER</textarea></label></form>',
            '<form><label>Email<textarea id="email" name="email"/>'
            'PRIVATE-TALEO-ANSWER</textarea></label></form>',
            '<form><textarea name="note"/>'
            '<input id="PRIVATE-TALEO-ANSWER" name="email" type="email" '
            'aria-label="Email"></textarea><label for="email">Email</label>'
            '<input id="email" name="email" type="email"></form>',
        )
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for markup in payloads:
                with self.subTest(markup=markup):
                    first = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    second = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    self.assertEqual(first, second)
                    self.assertEqual(first["status"], "REVIEW_REQUIRED")
                    serialized = json.dumps(first, sort_keys=True)
                    self.assertNotIn("PRIVATE-TALEO-ANSWER", serialized)
                    for field in first["fields"]:
                        self.assertNotIn("PRIVATE-TALEO-ANSWER", json.dumps(field))
                        self.assertFalse(str(field["id"]).startswith("PRIVATE"))

            self.assertEqual(
                [
                    field["name"] for field in analyze_application_form(
                        "oracle_taleo", payloads[0], route_url=ROUTE,
                    )["fields"]
                ],
                ["motivation"],
            )
            for markup in (
                '<form><textarea name="email"/>PRIVATE-TALEO-ANSWER</form>',
                '<form><textarea name="email" />PRIVATE-TALEO-ANSWER</form>',
                '<form><label>Email<textarea name="email"/>'
                'PRIVATE-TALEO-ANSWER</label></form>',
            ):
                with self.subTest(unclosed=markup):
                    report = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report, {
                        "status": "REVIEW_REQUIRED",
                        "reason": "MARKUP_PARSE_FAILED",
                        "fields": [],
                    })
                    self.assertNotIn("PRIVATE-TALEO-ANSWER", json.dumps(report))

    def test_uncovered_raw_text_elements_fail_closed_without_leaking_values(self):
        raw_tags = ("title", "xmp", "iframe", "noembed", "noframes", "plaintext")
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for tag in raw_tags:
                payloads = (
                    f'<form><{tag}><input id="PRIVATE-TALEO-ANSWER" '
                    f'name="email" type="email" aria-label="Email"></{tag}></form>',
                    f'<form><label>Email<{tag}>PRIVATE-TALEO-ANSWER'
                    f'</{tag}></label></form>',
                    f'<form><{tag}/>PRIVATE-TALEO-ANSWER</{tag}>'
                    '<label for="email">Email</label>'
                    '<input id="email" name="email" type="email"></form>',
                )
                for markup in payloads:
                    with self.subTest(tag=tag, markup=markup):
                        first = analyze_application_form(
                            "oracle_taleo", markup, route_url=ROUTE,
                        )
                        second = analyze_application_form(
                            "oracle_taleo", markup, route_url=ROUTE,
                        )
                        self.assertEqual(first, second)
                        self.assertEqual(first, {
                            "status": "REVIEW_REQUIRED",
                            "reason": "MARKUP_PARSE_FAILED",
                            "fields": [],
                        })
                        self.assertNotIn(
                            "PRIVATE-TALEO-ANSWER", json.dumps(first, sort_keys=True),
                        )

    def test_free_form_and_unsupported_controls_require_review_with_known_prompts(self):
        blocked = (
            '<form><label for="email">Email</label>'
            '<textarea id="email" name="email">PRIVATE-TALEO-ANSWER</textarea></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="hidden" aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="submit" aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="file" aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="range" aria-label="Email"></form>',
        )
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for markup in blocked:
                with self.subTest(markup=markup):
                    analysis = analyze_lever_markup(markup)
                    self.assertTrue(self.adapter.requires_human_review(analysis))
                    report = analyze_application_form(
                        "oracle_taleo", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertNotIn(
                        "PRIVATE-TALEO-ANSWER", json.dumps(report, sort_keys=True),
                    )

            allowed = analyze_lever_markup(
                '<form><label for="email">Email</label>'
                '<input id="email" name="email" type="email">'
                '<label for="country">Country</label>'
                '<select id="country" name="country">'
                '<option>United States</option></select></form>'
            )
            self.assertFalse(self.adapter.requires_human_review(allowed))

    def test_review_predicate_requires_review_for_uncertain_or_missing_analysis(self):
        self.assertTrue(self.adapter.requires_human_review(None))
        self.assertTrue(self.adapter.requires_human_review({
            "status": "UNKNOWN", "fields": [],
        }))
        self.assertTrue(self.adapter.requires_human_review({
            "status": "PASS", "fields": [],
        }))
        self.assertTrue(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "sensitivity": "STANDARD", "ambiguous": False,
                        "labels": ["Describe your availability"]}],
        }))
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS",
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "sensitivity": "STANDARD", "ambiguous": False,
                        "labels": ["Email"], "aria_label": "Email address",
                        "placeholder": "Email"}],
        }))

    def test_registered_route_normalization_never_touches_network_or_browser(self):
        first, second, browser = _offline()
        with first, second, browser:
            normalized = normalize_route(
                "oracle_taleo", {"provider": "oracle_taleo", "url": ROUTE},
            )
        self.assertEqual(normalized, {
            "provider": "oracle_taleo",
            "tenant": "acme",
            "requisition": "12345",
            "host": "acme.taleo.net",
            "url": ROUTE,
        })


if __name__ == "__main__":
    unittest.main()
