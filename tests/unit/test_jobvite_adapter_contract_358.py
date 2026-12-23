"""Offline contract tests for the review-first Jobvite adapter (MJ-REQ-122.L03).

Every fixture and assertion here is synthetic and in-process. These tests
never fetch a Jobvite page, launch a browser, upload a document, fill a live
form, submit an application, or claim confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.jobvite import JobviteApplicationAdapter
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


ROUTE = "https://jobs.jobvite.com/example/job/oJxQhfwh"
FIXTURE_DIR = (
    Path(__file__).resolve().parents[1] / "fixtures" / "adapter_358" / "jobvite"
)
PRIVATE_MARKERS = (
    "PRIVATE-JOBVITE-NAME",
    "private-jobvite@example.invalid",
    "PRIVATE-JOBVITE-EMAIL",
    "PRIVATE-JOBVITE-ANSWER",
    "PRIVATE-JOBVITE-PASSWORD",
    "PRIVATE-JOBVITE-SSN",
    "PRIVATE-JOBVITE-SITEKEY",
    "Why do you want to join this synthetic team?",
)


def _offline():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class JobviteApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = JobviteApplicationAdapter()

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
        self.assertEqual(capabilities("jobvite"), expected)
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

    def test_registry_wires_jobvite_and_keeps_detection_application_unsupported(self):
        self.assertIn("jobvite", providers())
        self.assertEqual(get_provider("jobvite").provider, "jobvite")
        first, second, browser = _offline()
        with first, second, browser:
            detected = detect_ats(ROUTE)
        self.assertEqual(detected.status, "MATCH")
        self.assertEqual(detected.provider, "jobvite")
        self.assertFalse(detected.application_supported)

    def test_normalizes_canonical_job_and_application_mode_routes(self):
        self.assertEqual(
            self.adapter.normalize_route({"provider": "jobvite", "url": ROUTE}),
            {
                "provider": "jobvite",
                "tenant": "example",
                "requisition": "oJxQhfwh",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "jobvite",
                "url": ROUTE + "/apply?utm_source=agg&source=fixture",
                "tenant": "Example",
                "requisition": "oJxQhfwh",
            }),
            {
                "provider": "jobvite",
                "tenant": "example",
                "requisition": "oJxQhfwh",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            self.adapter.normalize_route({
                "provider": "JobVite",
                "url": "https://JOBS.JOBVITE.COM/Example/job/123?utm_source=agg",
            }),
            {
                "provider": "jobvite",
                "tenant": "example",
                "requisition": "123",
                "url": "https://jobs.jobvite.com/example/job/123",
            },
        )
        self.assertEqual(
            normalize_application_route(
                "jobvite", ROUTE, route_metadata={
                    "tenant": "example", "requisition": "oJxQhfwh",
                },
            ),
            {
                "provider": "jobvite",
                "tenant": "example",
                "requisition": "oJxQhfwh",
                "url": ROUTE,
            },
        )

    def test_rejects_noncanonical_origins_paths_queries_and_conflicting_identity(self):
        invalid = [
            "http://jobs.jobvite.com/example/job/oJxQhfwh",
            "https://user@jobs.jobvite.com/example/job/oJxQhfwh",
            "https://jobs.jobvite.com:443/example/job/oJxQhfwh",
            "https://jobs.jobvite.com:8443/example/job/oJxQhfwh",
            "https://jobs.jobvite.com:/example/job/oJxQhfwh",
            "https://jobs.jobvite.com/example/job/oJxQhfwh#apply",
            "https://jobs.jobvite.com/example/job/oJxQhfwh#",
            "https://jobs.jobvite.com/example/job/oJxQhfwh/extra",
            "https://jobs.jobvite.com/example/job/oJxQhfwh/apply/extra",
            "https://jobs.jobvite.com/example/job/oJxQhfwh/",
            "https://jobs.jobvite.com/example/jobs/oJxQhfwh",
            "https://jobs.jobvite.com/example/job/",
            "https://jobs.jobvite.com/job/oJxQhfwh",
            "https://jobs.jobvite.com/example",
            "https://jobs.jobvite.com/example/apply",
            "https://jobs.jobvite.com/example/job/%2e%2e",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?jobId=other",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?job=1",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?tenant=other",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?utm_source=a&utm_source=b",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?bad",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?=value",
            "https://jobs.jobvite.com/example/job/oJxQhfwh?src=éxample",
            "https://jobs.jobvite.com/example/job/oJxQhfwh\n",
            "https://jobs.jobvite.com/example/job/" + "a" * 129,
            "https://jobs.jobvite.com.evil.test/example/job/oJxQhfwh",
            "https://jobs.jobvite.com@evil.test/example/job/oJxQhfwh",
            "https://jobs.jobvite.com/example/job/oJxQhfwh\\evil",
            "https://jobs.jobvite.com/-bad/job/oJxQhfwh",
            "https://jobs.jobvite.com/example/job/-bad",
            "https://jobs.jobvite.com/example/job/１２３",
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(
                    self.adapter.normalize_route({"provider": "jobvite", "url": url})
                )

        self.assertIsNone(self.adapter.normalize_route({"provider": "lever", "url": ROUTE}))
        self.assertIsNone(self.adapter.normalize_route(None))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "jobvite", "url": ROUTE, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "jobvite", "url": ROUTE, "requisition": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "jobvite", "url": ROUTE, "tenant": 7,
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
                        "jobvite", raw, route_url=ROUTE,
                    )
                    second_report = analyze_application_form(
                        "jobvite", text, route_url=ROUTE,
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
                        "jobvite", markup, route_url=ROUTE,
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
                        "jobvite", markup, route_url=ROUTE,
                    )
                    self.assertEqual(report["status"], "ANALYZED", report)
                    self.assertIsNone(report["reason"])
                    self.assertIsNone(report["fields"][0]["review_reason"])

    def test_ambiguous_controls_and_route_and_input_failures_fail_closed(self):
        first, second, browser = _offline()
        with first, second, browser:
            ambiguous = analyze_application_form(
                "jobvite",
                '<form><input id="same" name="email">'
                '<input id="same" name="other"></form>',
                route_url=ROUTE,
            )
            bad_route = analyze_application_form(
                "jobvite", "<form></form>",
                route_url="https://jobs.jobvite.com.attacker.test/example/job/1",
            )
            bad_markup = analyze_application_form(
                "jobvite", object(), route_url=ROUTE,
            )
            too_large = analyze_application_form(
                "jobvite", "x" * 100_001, route_url=ROUTE,
            )
            bad_bytes = analyze_application_form(
                "jobvite", b"\xff\xfe", route_url=ROUTE,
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

    def test_registered_route_normalization_never_touches_network_or_browser(self):
        first, second, browser = _offline()
        with first, second, browser:
            normalized = normalize_route(
                "jobvite", {"provider": "jobvite", "url": ROUTE},
            )
        self.assertEqual(normalized, {
            "provider": "jobvite",
            "tenant": "example",
            "requisition": "oJxQhfwh",
            "url": ROUTE,
        })


if __name__ == "__main__":
    unittest.main()
