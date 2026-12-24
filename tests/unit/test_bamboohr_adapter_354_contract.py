"""Deterministic contract tests for the BambooHR adapter (MJ-REQ-122.A09 / #354).

These tests cover only local allowlisted route shapes and supplied synthetic
markup. No test launches a browser process, opens a network connection, reads
a public ATS page, fills a form, uploads a document, submits an application,
or confirms one.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.bamboohr import BambooHRApplicationAdapter
from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
)
from services.ats_detection.detector import detect_ats


FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "adapter_354" / "bamboohr"
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
ROUTE = EXPECTED["fixture_route"]
EXPECTED_CAPABILITIES = {
    "route_normalization": True,
    "form_metadata_extraction": False,
    "human_review_for_uncertainty": True,
    "mock_fixture_upload": False,
    "document_upload": False,
    "live_form_interaction": False,
    "submission": False,
}
EXPECTED_REVIEW_REPORT = {
    "status": "REVIEW_REQUIRED",
    "reason": "FORM_SEMANTICS_UNSUPPORTED",
    "fields": [],
}
PRIVATE_MARKERS = (
    "PRIVATE_EMAIL_MJ_REQ_122_A09",
    "PRIVATE_NAME_MJ_REQ_122_A09",
    "PRIVATE_PASSWORD_MJ_REQ_122_A09",
    "PRIVATE_SSN_MJ_REQ_122_A09",
    "PRIVATE_SITEKEY_MJ_REQ_122_A09",
    "Describe your availability and notice period",
    "Why do you want to work here?",
)


def offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )


class BambooHRAdapter354ContractTests(unittest.TestCase):
    def setUp(self):
        self.adapter = BambooHRApplicationAdapter()

    def test_capabilities_are_exact_and_no_form_automation_surface_exists(self):
        self.assertEqual(self.adapter.capabilities(), EXPECTED_CAPABILITIES)
        self.assertEqual(capabilities("bamboohr"), EXPECTED_CAPABILITIES)
        registered = get_provider("bamboohr")
        self.assertIsInstance(registered, BambooHRApplicationAdapter)
        self.assertEqual(registered.capabilities(), EXPECTED_CAPABILITIES)
        self.assertTrue(all(
            type(value) is bool for value in self.adapter.capabilities().values()
        ))

        for name in (
            "fill", "set_input_files", "click", "submit", "confirm",
            "confirmation", "autofill", "upload_mock_fixture_documents",
            "analyze_page", "validate_page",
        ):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)
        for name in ("normalize_route", "analyze_form", "requires_human_review"):
            self.assertTrue(callable(getattr(self.adapter, name, None)), name)

    def test_route_normalization_is_canonical_and_fails_closed(self):
        normalized = self.adapter.normalize_route({
            "provider": "BAMBOOHR",
            "url": "https://AcMe.BambooHR.com/careers/12345?utm_source=fixture",
        })
        self.assertEqual(normalized, {
            "provider": "bamboohr",
            "tenant": "acme",
            "requisition": "12345",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "bamboohr",
            "url": ROUTE,
            "tenant": "ACME",
            "requisition": "12345",
        }), normalized)
        self.assertEqual(self.adapter.normalize_route(normalized), normalized)
        self.assertEqual(
            normalize_route("bamboohr", {"provider": "bamboohr", "url": ROUTE}),
            normalized,
        )

        invalid_routes = (
            None,
            {},
            {"provider": "bamboohr"},
            {"provider": "lever", "url": ROUTE},
            {"provider": "bamboohr", "url": None},
            {"provider": None, "url": ROUTE},
            {"provider": 123, "url": ROUTE},
            {"provider": "bamboohr", "url": 123},
            {"provider": "bamboohr", "url": "http://acme.bamboohr.com/careers/12345"},
            {"provider": "bamboohr",
             "url": "https://acme.bamboohr.com.attacker.test/careers/12345"},
            {"provider": "bamboohr",
             "url": "https://attacker.test/acme.bamboohr.com/careers/12345"},
            {"provider": "bamboohr", "url": "https://user@acme.bamboohr.com/careers/12345"},
            {"provider": "bamboohr",
             "url": "https://user:pass@acme.bamboohr.com/careers/12345"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com:443/careers/12345"},
            {"provider": "bamboohr", "url": "https://www.bamboohr.com/careers/12345"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345/extra"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/not-a-job-id"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345/"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers%2F12345"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345#apply"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345?jobId=67890"},
            {"provider": "bamboohr",
             "url": "https://acme.bamboohr.com/careers/12345?source=a&source=b"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345?source"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345 "},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345\n"},
            {"provider": "bamboohr", "url": "https://acme.bamboohr.com/careers/12345\\evil"},
            {"provider": "bamboohr",
             "url": "https://acme.bamboohr.com/careers/12345?" + "a" * 2100},
            {"provider": "bamboohr", "url": "\u017f.bamboohr.com/careers/123"},
            {"provider": "bamboohr", "url": "https://\u017f.bamboohr.com/careers/123"},
            {"provider": "bamboohr", "url": "https://\u212a.bamboohr.com/careers/123"},
            {"provider": "bamboohr", "url": ROUTE, "tenant": "other"},
            {"provider": "bamboohr", "url": ROUTE, "tenant": "\u017f"},
            {"provider": "bamboohr", "url": ROUTE, "tenant": 123},
            {"provider": "bamboohr", "url": ROUTE, "requisition": "67890"},
            {"provider": "bamboohr", "url": ROUTE, "requisition": ["12345"]},
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(normalize_route("lever", {"provider": "lever", "url": ROUTE}))

        network, sockets, browser = offline_sentinels()
        with network, sockets, browser:
            self.assertEqual(analyze_application_form(
                "BAMBOOHR", "<form><input name='email'></form>",
                route_url="https://acme.bamboohr.com.attacker.test/careers/12345",
            ), {
                "status": "REVIEW_REQUIRED",
                "reason": "ROUTE_UNSUPPORTED",
                "fields": [],
            })
            detected = detect_ats(ROUTE)
            self.assertEqual(detected.status, "MATCH")
            self.assertEqual(detected.provider, "bamboohr")
            self.assertFalse(detected.application_supported)
            lookalike = detect_ats(
                "https://acme.bamboohr.com.attacker.test/careers/12345",
            )
            self.assertEqual(lookalike.status, "NO_MATCH")
            self.assertIsNone(lookalike.provider)

    def test_fixtures_are_deterministic_exact_and_value_free(self):
        expected = EXPECTED["reports"]
        fixtures = {path.name: path for path in FIXTURE_DIR.glob("*.html")}
        self.assertEqual(set(expected), set(fixtures))

        for name in sorted(fixtures):
            markup = fixtures[name].read_text(encoding="utf-8")
            first, second, browser = offline_sentinels()
            with first, second, browser:
                report = analyze_application_form("bamboohr", markup, route_url=ROUTE)
                repeat = analyze_application_form("bamboohr", markup, route_url=ROUTE)
                from_bytes = analyze_application_form(
                    "bamboohr", markup.encode("utf-8"), route_url=ROUTE,
                )
                direct = self.adapter.analyze_form(markup)
                direct_bytes = self.adapter.analyze_form(markup.encode("utf-8"))
            with self.subTest(fixture=name):
                self.assertEqual(expected[name], EXPECTED_REVIEW_REPORT)
                self.assertEqual(report, EXPECTED_REVIEW_REPORT)
                self.assertEqual(repeat, EXPECTED_REVIEW_REPORT)
                self.assertEqual(from_bytes, EXPECTED_REVIEW_REPORT)
                self.assertEqual(direct, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "FORM_SEMANTICS_UNSUPPORTED",
                })
                self.assertEqual(direct_bytes, direct)
                self.assertTrue(self.adapter.requires_human_review(direct))
                self.assertEqual(set(report), {"status", "reason", "fields"})
                self.assertEqual(report["fields"], [])
                serialized = json.dumps(report, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)
                self.assertNotIn("submission", serialized)
                self.assertNotIn("confirmation", serialized)

    def test_custom_prompt_under_known_field_name_stops_for_human_review(self):
        markup = (
            FIXTURE_DIR / "custom_prompt_known_field.html"
        ).read_text(encoding="utf-8")
        self.assertIn('name="email"', markup)
        self.assertIn('name="full_name"', markup)
        self.assertIn("Describe your availability and notice period", markup)
        self.assertIn("Why do you want to work here?", markup)

        network, sockets, browser = offline_sentinels()
        with network, sockets, browser:
            report = analyze_application_form("bamboohr", markup, route_url=ROUTE)
            direct = self.adapter.analyze_form(markup)

        self.assertEqual(report, EXPECTED_REVIEW_REPORT)
        self.assertEqual(direct, {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_SEMANTICS_UNSUPPORTED",
        })
        self.assertTrue(self.adapter.requires_human_review(report))
        self.assertTrue(self.adapter.requires_human_review(direct))
        serialized = repr((report, direct))
        for marker in (
            "Describe your availability and notice period",
            "Why do you want to work here?",
            "PRIVATE_EMAIL_MJ_REQ_122_A09",
            "PRIVATE_NAME_MJ_REQ_122_A09",
        ):
            self.assertNotIn(marker, serialized)

    def test_submission_and_interaction_gates_stay_closed_without_authorization(self):
        declared = capabilities("bamboohr")
        self.assertIsNotNone(declared)
        self.assertFalse(declared["submission"])
        self.assertFalse(declared["document_upload"])
        self.assertFalse(declared["live_form_interaction"])
        self.assertFalse(declared["mock_fixture_upload"])

        markup = (
            FIXTURE_DIR / "custom_prompt_known_field.html"
        ).read_text(encoding="utf-8")
        network, sockets, browser = offline_sentinels()
        with network, sockets, browser:
            report = analyze_application_form("BAMBOOHR", markup, route_url=ROUTE)
            unknown_provider = analyze_application_form(
                "unknown", markup, route_url=ROUTE,
            )
            unsupported_route = analyze_application_form(
                "bamboohr", markup,
                route_url="https://acme.bamboohr.com.attacker.test/careers/12345",
            )
        self.assertEqual(report, EXPECTED_REVIEW_REPORT)
        self.assertEqual(unknown_provider, {
            "status": "REVIEW_REQUIRED",
            "reason": "PROVIDER_UNSUPPORTED",
            "fields": [],
        })
        self.assertEqual(unsupported_route, {
            "status": "REVIEW_REQUIRED",
            "reason": "ROUTE_UNSUPPORTED",
            "fields": [],
        })
        self.assertNotIn("submission", report)
        self.assertNotIn("confirmation", report)


if __name__ == "__main__":
    unittest.main()
