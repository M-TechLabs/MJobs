"""Offline contract tests for the review-first SuccessFactors adapter (MJ-REQ-122.L04).

Every fixture and assertion here is synthetic and in-process. These tests
never fetch a SuccessFactors page, launch a browser, upload a document, fill a
live form, submit an application, or claim confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.lever_markup import analyze_lever_markup
from services.applications.adapters.successfactors import (
    SuccessFactorsApplicationAdapter,
)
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


ROUTE = (
    "https://career4.successfactors.com/career"
    "?company=Acme&career_job_req_id=12345"
)
FIXTURE_DIR = (
    Path(__file__).resolve().parents[1] / "fixtures" / "adapter_359" / "successfactors"
)
PRIVATE_MARKERS = (
    "PRIVATE-SF-NAME",
    "private-sf@example.invalid",
    "PRIVATE-SF-EMAIL",
    "PRIVATE-SF-ANSWER",
    "PRIVATE-SF-PASSWORD",
    "PRIVATE-SF-SSN",
    "PRIVATE-SF-SITEKEY",
    "Why do you want to join this synthetic team?",
)


def _offline():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class SuccessFactorsApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = SuccessFactorsApplicationAdapter()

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
        self.assertEqual(capabilities("successfactors"), expected)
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

    def test_registry_wires_successfactors_and_keeps_detection_application_unsupported(self):
        self.assertIn("successfactors", providers())
        self.assertEqual(get_provider("successfactors").provider, "successfactors")
        first, second, browser = _offline()
        with first, second, browser:
            detected = detect_ats(ROUTE)
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "successfactors")
        self.assertFalse(detected.application_supported)

    def test_normalizes_canonical_career_routes_and_requisitions(self):
        self.assertEqual(
            self.adapter.normalize_route({"provider": "successfactors", "url": ROUTE}),
            {
                "provider": "successfactors",
                "tenant": "acme",
                "requisition": "12345",
                "host": "career4.successfactors.com",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "SuccessFactors",
                "url": (
                    "https://ACME.successfactors.eu/career?company=Acme"
                    "&utm_source=agg&career_ns=CAREERSITE"
                ),
                "tenant": "ACME",
                "host": "ACME.successfactors.eu",
            }),
            {
                "provider": "successfactors",
                "tenant": "acme",
                "host": "acme.successfactors.eu",
                "url": "https://acme.successfactors.eu/career?company=Acme",
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "successfactors",
                "url": "https://career7.successfactors.de/career?company=Acme",
            }),
            {
                "provider": "successfactors",
                "tenant": "acme",
                "host": "career7.successfactors.de",
                "url": "https://career7.successfactors.de/career?company=Acme",
            },
        )
        self.assertEqual(
            normalize_application_route(
                "successfactors", ROUTE, route_metadata={
                    "tenant": "Acme", "requisition": "12345",
                    "host": "career4.successfactors.com",
                },
            ),
            {
                "provider": "successfactors",
                "tenant": "acme",
                "requisition": "12345",
                "host": "career4.successfactors.com",
                "url": ROUTE,
            },
        )

    def test_rejects_noncanonical_origins_paths_queries_and_conflicting_identity(self):
        invalid = [
            "http://career4.successfactors.com/career?company=Acme",
            "https://user@career4.successfactors.com/career?company=Acme",
            "https://user:pass@career4.successfactors.com/career?company=Acme",
            "https://career4.successfactors.com:443/career?company=Acme",
            "https://career4.successfactors.com:8443/career?company=Acme",
            "https://career4.successfactors.com:/career?company=Acme",
            "https://career4.successfactors.com/career?company=Acme#apply",
            "https://career4.successfactors.com/career?company=Acme#",
            "https://career4.successfactors.com/career/?company=Acme",
            "https://career4.successfactors.com/career/apply?company=Acme",
            "https://career4.successfactors.com/careers?company=Acme",
            "https://career4.successfactors.com/careersection/2/jobdetail.ftl?company=Acme",
            "https://career4.successfactors.com/career",
            "https://career4.successfactors.com/career?",
            "https://career4.successfactors.com/career?company=",
            "https://career4.successfactors.com/career?company=Acme%20Inc",
            "https://career4.successfactors.com/career?company=-Acme",
            "https://career4.successfactors.com/career?company=Acme&company=Other",
            "https://career4.successfactors.com/career?company=Acme&job=123",
            "https://career4.successfactors.com/career?company=Acme&jobId=123",
            "https://career4.successfactors.com/career?company=Acme&tenant=Other",
            "https://career4.successfactors.com/career?company=Acme&companyId=Other",
            "https://career4.successfactors.com/career?company=Acme&career_job_req_id=not-numeric",
            "https://career4.successfactors.com/career?company=Acme&career_job_req_id=123&career-job-req-id=456",
            "https://career4.successfactors.com/career?company=Acme&utm_source=a&utm_source=b",
            "https://career4.successfactors.com/career?company=Acme&bad",
            "https://career4.successfactors.com/career?company=Acme&=value",
            "https://career4.successfactors.com/career?company=Acme&src=%C3%A9xample",
            "https://career4.successfactors.com/career?company=Acme\n",
            "https://career4.successfactors.com/career?company=" + "a" * 129,
            "https://www.successfactors.com/career?company=Acme",
            "https://successfactors.com/career?company=Acme",
            "https://career4.successfactors.com.evil.test/career?company=Acme",
            "https://career4.successfactors.com@evil.test/career?company=Acme",
            "https://career4.successfactors.com/career?company=Acme\\evil",
            "https://-bad.successfactors.com/career?company=Acme",
            "https://career4.successfactors.com/career?company=Ａcme",
            "https://career4.successfactors.fr/career?company=Acme",
            "https://career4.successfactors.com/career?company=Acme" + "&x=" + "a" * 2048,
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(
                    self.adapter.normalize_route({"provider": "successfactors", "url": url})
                )

        self.assertIsNone(
            self.adapter.normalize_route({"provider": "lever", "url": ROUTE})
        )
        self.assertIsNone(self.adapter.normalize_route(None))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "successfactors", "url": ROUTE, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "successfactors", "url": ROUTE, "requisition": "54321",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "successfactors", "url": ROUTE, "host": "career5.successfactors.com",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "successfactors", "url": ROUTE, "tenant": 7,
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "successfactors",
            "url": "https://career4.successfactors.com/career?company=Acme",
            "requisition": "12345",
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
                        "successfactors", raw, route_url=ROUTE,
                    )
                    second_report = analyze_application_form(
                        "successfactors", text, route_url=ROUTE,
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
                        "successfactors", markup, route_url=ROUTE,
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
                        "successfactors", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "ANALYZED", report)
                    self.assertIsNone(report["reason"])
                    self.assertIsNone(report["fields"][0]["review_reason"])

    def test_ambiguous_controls_and_route_and_input_failures_fail_closed(self):
        first, second, browser = _offline()
        with first, second, browser:
            ambiguous = analyze_application_form(
                "successfactors",
                '<form><input id="same" name="email">'
                '<input id="same" name="other"></form>',
                route_url=ROUTE,
            )
            bad_route = analyze_application_form(
                "successfactors", "<form></form>",
                route_url="https://career4.successfactors.com.attacker.test/career?company=Acme",
            )
            bad_markup = analyze_application_form(
                "successfactors", object(), route_url=ROUTE,
            )
            too_large = analyze_application_form(
                "successfactors", "x" * 100_001, route_url=ROUTE,
            )
            bad_bytes = analyze_application_form(
                "successfactors", b"\xff\xfe", route_url=ROUTE,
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

    def test_free_form_and_unsupported_controls_require_review_with_known_prompts(self):
        markers = (
            "PRIVATE-SF-ANSWER",
            "PRIVATE-SF-TEXTAREA-LABEL",
        )
        blocked = (
            '<form><label for="email">Email</label>'
            '<textarea id="email" name="email">PRIVATE-SF-ANSWER</textarea></form>',
            '<form><label>Email'
            '<textarea name="note">PRIVATE-SF-ANSWER</textarea></label></form>',
            '<form><textarea id="note" name="note" aria-label="Email">'
            'PRIVATE-SF-ANSWER</textarea></form>',
            '<form><textarea id="note" name="note" placeholder="Email">'
            'PRIVATE-SF-ANSWER</textarea></form>',
            '<form><textarea id="email" name="email">'
            'PRIVATE-SF-ANSWER</textarea></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="file" '
            'aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="hidden" '
            'aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="submit" '
            'aria-label="Email"></form>',
            '<form><label for="email">Email</label>'
            '<input id="email" name="email" type="range" '
            'aria-label="Email"></form>',
        )
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for markup in blocked:
                with self.subTest(markup=markup):
                    analysis = analyze_lever_markup(markup)
                    self.assertEqual(analysis["status"], "PASS")
                    self.assertTrue(self.adapter.requires_human_review(analysis))
                    report = analyze_application_form(
                        "successfactors", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "REVIEW_REQUIRED")
                    self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                    self.assertIsNotNone(report["fields"][0]["review_reason"])
                    serialized = json.dumps(report)
                    for marker in markers:
                        self.assertNotIn(marker, serialized)

            allowed = analyze_lever_markup(
                '<form><label for="email">Email</label>'
                '<input id="email" name="email" type="email">'
                '<label for="country">Country</label>'
                '<select id="country" name="country">'
                '<option>United States</option></select></form>'
            )
            self.assertFalse(self.adapter.requires_human_review(allowed))

    def test_textarea_raw_content_and_self_closing_markup_never_leak_or_flip_review(self):
        payloads = (
            '<form><label for="motivation">Why do you want to work here?</label>'
            '<textarea id="motivation" name="motivation">'
            '<input id="PRIVATE-SF-ANSWER" name="email" type="email" '
            'aria-label="Email"></textarea></form>',
            '<form><label>Email<textarea id="email" name="email">'
            'PRIVATE-SF-ANSWER</textarea></label></form>',
            '<form><label>Email<textarea id="email" name="email"/>'
            'PRIVATE-SF-ANSWER</textarea></label></form>',
            '<form><textarea name="note"/>'
            '<input id="PRIVATE-SF-ANSWER" name="email" type="email" '
            'aria-label="Email"></textarea><label for="email">Email</label>'
            '<input id="email" name="email" type="email"></form>',
        )
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for markup in payloads:
                with self.subTest(markup=markup):
                    first = analyze_application_form(
                        "successfactors", markup, route_url=ROUTE,
                    )
                    second = analyze_application_form(
                        "successfactors", markup, route_url=ROUTE,
                    )
                    self.assertEqual(first, second)
                    self.assertEqual(first["status"], "REVIEW_REQUIRED")
                    serialized = json.dumps(first, sort_keys=True)
                    self.assertNotIn("PRIVATE-SF-ANSWER", serialized)
                    for field in first["fields"]:
                        self.assertNotIn("PRIVATE-SF-ANSWER", json.dumps(field))
                        self.assertFalse(str(field["id"]).startswith("PRIVATE"))

            self.assertEqual(
                [
                    field["name"] for field in analyze_application_form(
                        "successfactors", payloads[0], route_url=ROUTE,
                    )["fields"]
                ],
                ["motivation"],
            )
            for markup in (
                '<form><textarea name="email"/>PRIVATE-SF-ANSWER</form>',
                '<form><textarea name="email" />PRIVATE-SF-ANSWER</form>',
                '<form><label>Email<textarea name="email"/>'
                'PRIVATE-SF-ANSWER</label></form>',
            ):
                with self.subTest(unclosed=markup):
                    report = analyze_application_form(
                        "successfactors", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report, {
                        "status": "REVIEW_REQUIRED",
                        "reason": "MARKUP_PARSE_FAILED",
                        "fields": [],
                    })
                    self.assertNotIn("PRIVATE-SF-ANSWER", json.dumps(report))

    def test_uncovered_raw_text_elements_fail_closed_without_leaking_values(self):
        raw_tags = ("title", "xmp", "iframe", "noembed", "noframes", "plaintext")
        first_offline, second_offline, browser_offline = _offline()
        with first_offline, second_offline, browser_offline:
            for tag in raw_tags:
                payloads = (
                    f'<form><{tag}><input id="PRIVATE-SF-ANSWER" '
                    f'name="email" type="email" aria-label="Email"></{tag}></form>',
                    f'<form><label>Email<{tag}>PRIVATE-SF-ANSWER'
                    f'</{tag}></label></form>',
                    f'<form><{tag}/>PRIVATE-SF-ANSWER</{tag}>'
                    '<label for="email">Email</label>'
                    '<input id="email" name="email" type="email"></form>',
                )
                for markup in payloads:
                    with self.subTest(tag=tag, markup=markup):
                        first = analyze_application_form(
                            "successfactors", markup, route_url=ROUTE,
                        )
                        second = analyze_application_form(
                            "successfactors", markup, route_url=ROUTE,
                        )
                        self.assertEqual(first, second)
                        self.assertEqual(first, {
                            "status": "REVIEW_REQUIRED",
                            "reason": "MARKUP_PARSE_FAILED",
                            "fields": [],
                        })
                        self.assertNotIn(
                            "PRIVATE-SF-ANSWER", json.dumps(first, sort_keys=True),
                        )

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
                "successfactors", {"provider": "successfactors", "url": ROUTE},
            )
        self.assertEqual(normalized, {
            "provider": "successfactors",
            "tenant": "acme",
            "requisition": "12345",
            "host": "career4.successfactors.com",
            "url": ROUTE,
        })


if __name__ == "__main__":
    unittest.main()
