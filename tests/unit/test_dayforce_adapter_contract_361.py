"""Offline contract tests for the review-first Dayforce adapter (MJ-REQ-122.L06).

Every fixture and assertion here is synthetic and in-process. These tests
never fetch a Dayforce page, launch a browser, upload a document, fill a
live form, submit an application, or claim confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.dayforce import (
    DayforceApplicationAdapter,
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


ROUTE = "https://us.dayforcehcm.com/CandidatePortal/en-US/acme"
POSTING_ROUTE = (
    "https://us232.dayforcehcm.com/CandidatePortal/en-US/acme"
    "/Posting/View/1563"
)
FIXTURE_DIR = (
    Path(__file__).resolve().parents[1] / "fixtures" / "adapter_361" / "dayforce"
)
PRIVATE_MARKERS = (
    "PRIVATE-DF-NAME",
    "private-df@example.invalid",
    "PRIVATE-DF-EMAIL",
    "PRIVATE-DF-ANSWER",
    "PRIVATE-DF-PASSWORD",
    "PRIVATE-DF-SSN",
    "PRIVATE-DF-SITEKEY",
    "+10000000000",
    "Why do you want to join this synthetic Dayforce team?",
)


def _offline():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class DayforceApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = DayforceApplicationAdapter()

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
        self.assertEqual(capabilities("dayforce"), expected)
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

    def test_registry_wires_dayforce_and_keeps_detection_application_unsupported(self):
        self.assertIn("dayforce", providers())
        self.assertEqual(get_provider("dayforce").provider, "dayforce")
        first, second, browser = _offline()
        with first, second, browser:
            detected = detect_ats(ROUTE)
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "dayforce")
        self.assertFalse(detected.application_supported)

    def test_normalizes_canonical_candidate_portal_routes_and_postings(self):
        self.assertEqual(
            self.adapter.normalize_route({"provider": "dayforce", "url": ROUTE}),
            {
                "provider": "dayforce",
                "tenant": "acme",
                "locale": "en-US",
                "host": "us.dayforcehcm.com",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "Dayforce",
                "url": (
                    "https://US232.DayforceHCM.com/CandidatePortal/en-us/ACME"
                    "/Posting/View/1563?utm_source=fixture&src=linkedin"
                ),
                "tenant": "ACME",
                "locale": "en-us",
                "requisition": "1563",
                "host": "US232.DayforceHCM.com",
            }),
            {
                "provider": "dayforce",
                "tenant": "acme",
                "locale": "en-US",
                "requisition": "1563",
                "host": "us232.dayforcehcm.com",
                "url": POSTING_ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "dayforce",
                "url": "https://globalus241.dayforcehcm.com/CandidatePortal/fr-ca/Acme",
            }),
            {
                "provider": "dayforce",
                "tenant": "acme",
                "locale": "fr-CA",
                "host": "globalus241.dayforcehcm.com",
                "url": (
                    "https://globalus241.dayforcehcm.com"
                    "/CandidatePortal/fr-CA/acme"
                ),
            },
        )
        self.assertEqual(
            normalize_application_route(
                "dayforce", POSTING_ROUTE, route_metadata={
                    "tenant": "Acme", "requisition": "1563",
                    "host": "us232.dayforcehcm.com",
                },
            ),
            {
                "provider": "dayforce",
                "tenant": "acme",
                "locale": "en-US",
                "requisition": "1563",
                "host": "us232.dayforcehcm.com",
                "url": POSTING_ROUTE,
            },
        )

    def test_rejects_noncanonical_origins_paths_queries_and_conflicting_identity(self):
        invalid = [
            "http://us.dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://user@us.dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://user:pass@us.dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com:443/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com:8443/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com:/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme#apply",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme#",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/apply",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/extra/segments",
            "https://us.dayforcehcm.com/CandidatePortal",
            "https://us.dayforcehcm.com/CandidatePortal/",
            "https://us.dayforcehcm.com/CandidatePortal/apply",
            "https://us.dayforcehcm.com/CandidatePortal/en-US",
            "https://us.dayforcehcm.com/candidateportal/en-US/acme",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/View/abc",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/View/",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/View/1563/",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/View/1563/extra",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/Detail/1563",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme/Posting/View/" + "9" * 33,
            "https://us.dayforcehcm.com/CandidatePortal/english/acme",
            "https://us.dayforcehcm.com/CandidatePortal/en_US/acme",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/-acme",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme%20inc",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/" + "a" * 65,
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme\\evil",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme\n",
            "https://www.dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com.evil.test/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com@evil.test/CandidatePortal/en-US/acme",
            "https://sub.us.dayforcehcm.com/CandidatePortal/en-US/acme",
            "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL",
            "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/15888",
            "https://us.dayforce.com/CandidatePortal/en-US/acme",
            "https://us.mydayforce.com/CandidatePortal/en-US/acme",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?job=1563",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?jobId=1563",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?tenant=Other",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?company=Other",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?culture=en-US",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?site=Other",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?req=1563",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?posting=1563",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?utm_source=a&utm_source=b",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?bad",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?=value",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?src=%C3%A9xample",
            "https://us.dayforcehcm.com/CandidatePortal/en-US/acme?x=" + "a" * 2048,
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(
                    self.adapter.normalize_route({"provider": "dayforce", "url": url})
                )

        self.assertIsNone(
            self.adapter.normalize_route({"provider": "lever", "url": ROUTE})
        )
        self.assertIsNone(self.adapter.normalize_route(None))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": ROUTE, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": POSTING_ROUTE, "requisition": "1564",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": ROUTE, "requisition": "1563",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": ROUTE, "host": "us232.dayforcehcm.com",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": ROUTE, "locale": "en-GB",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "dayforce", "url": ROUTE, "tenant": 7,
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
                        "dayforce", raw, route_url=ROUTE,
                    )
                    second_report = analyze_application_form(
                        "dayforce", text, route_url=ROUTE,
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
                        "dayforce", markup, route_url=ROUTE,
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
                        "dayforce", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "ANALYZED", report)
                    self.assertIsNone(report["reason"])
                    self.assertIsNone(report["fields"][0]["review_reason"])

    def test_ambiguous_controls_and_route_and_input_failures_fail_closed(self):
        first, second, browser = _offline()
        with first, second, browser:
            ambiguous = analyze_application_form(
                "dayforce",
                '<form><input id="same" name="email">'
                '<input id="same" name="other"></form>',
                route_url=ROUTE,
            )
            bad_route = analyze_application_form(
                "dayforce", "<form></form>",
                route_url=(
                    "https://us.dayforcehcm.com.attacker.test"
                    "/CandidatePortal/en-US/acme"
                ),
            )
            bad_markup = analyze_application_form(
                "dayforce", object(), route_url=ROUTE,
            )
            too_large = analyze_application_form(
                "dayforce", "x" * 100_001, route_url=ROUTE,
            )
            bad_bytes = analyze_application_form(
                "dayforce", b"\xff\xfe", route_url=ROUTE,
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
                "dayforce", {"provider": "dayforce", "url": ROUTE},
            )
        self.assertEqual(normalized, {
            "provider": "dayforce",
            "tenant": "acme",
            "locale": "en-US",
            "host": "us.dayforcehcm.com",
            "url": ROUTE,
        })


if __name__ == "__main__":
    unittest.main()
