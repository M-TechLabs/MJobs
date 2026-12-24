"""Deterministic contract tests for the Recruitee adapter (MJ-REQ-122.A06 / #351).

These tests cover only local allowlisted Recruitee route shapes, supplied
synthetic markup fixtures, a synthetic page facade, and the unsupported fixture
upload boundary. No test launches a browser process, opens a network
connection, fetches a public ATS page, uploads a document, fills a form,
submits an application, or confirms one.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
import unittest
from unittest.mock import patch

from services.applications.adapters.recruitee import RecruiteeApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
)
from services.ats_detection.detector import detect_ats
from workers.operations import OperationCancelled


FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "adapter_351" / "recruitee"
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
ROUTE = EXPECTED["fixture_route"]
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
PRIVATE_MARKERS = (
    "PRIVATE_NAME_MJ_REQ_122_A06",
    "PRIVATE_SURNAME_MJ_REQ_122_A06",
    "PRIVATE_EMAIL_MJ_REQ_122_A06",
    "PRIVATE_PHONE_MJ_REQ_122_A06",
    "PRIVATE_ANSWER_MJ_REQ_122_A06",
    "PRIVATE_PASSWORD_MJ_REQ_122_A06",
    "PRIVATE_SSN_MJ_REQ_122_A06",
    "PRIVATE_SITEKEY_MJ_REQ_122_A06",
    "PRIVATE_CHALLENGE_MJ_REQ_122_A06",
    "PRIVATE_WIDGET_MJ_REQ_122_A06",
    "What should we know about you?",
    "Describe your availability",
    "Why do you want to work here?",
    "Social Security Number",
    "Prénom",
)


def offline_sentinels():
    return (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    )
class RecruiteeAdapter351ContractTests(unittest.TestCase):
    def setUp(self):
        self.adapter = RecruiteeApplicationAdapter()

    def test_capabilities_are_exact_registered_and_do_not_imply_actions(self):
        declared = self.adapter.capabilities()
        self.assertEqual(declared, EXPECTED_CAPABILITIES)
        self.assertEqual(EXPECTED["capabilities"], EXPECTED_CAPABILITIES)
        self.assertEqual(capabilities("recruitee"), EXPECTED_CAPABILITIES)
        registered = get_provider("recruitee")
        self.assertIsInstance(registered, RecruiteeApplicationAdapter)
        self.assertEqual(registered.capabilities(), EXPECTED_CAPABILITIES)
        self.assertTrue(all(type(value) is bool for value in declared.values()))

        for name in ("fill", "set_input_files", "click", "submit", "confirm",
                     "confirmation", "autofill"):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)
        for name in ("normalize_route", "analyze_page", "validate_page",
                     "requires_human_review", "upload_mock_fixture_documents"):
            self.assertTrue(callable(getattr(self.adapter, name, None)), name)

    def test_route_normalization_is_canonical_and_fails_closed(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "Recruitee",
            "url": "https://Example.recruitee.com/o/Software-Engineer?utm_source=fixture",
        }), {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee",
            "url": "https://example.recruitee.com:443/o/software-engineer",
        }), {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": ROUTE,
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee",
            "url": "https://example.recruitee.com/o/software-engineer",
            "tenant": "Example",
            "requisition": "Software-Engineer",
        }), {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": ROUTE,
        })
        self.assertEqual(
            normalize_route("recruitee", {
                "provider": "recruitee",
                "url": "https://example.recruitee.com/o/software-engineer",
            }),
            {
                "provider": "recruitee",
                "tenant": "example",
                "requisition": "software-engineer",
                "url": ROUTE,
            },
        )
        self.assertEqual(
            normalize_application_route("Recruitee", ROUTE),
            {
                "provider": "recruitee",
                "tenant": "example",
                "requisition": "software-engineer",
                "url": ROUTE,
            },
        )

        max_tenant = "a" * 63
        max_slug = "b" * 120
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee",
            "url": f"https://{max_tenant}.recruitee.com/o/{max_slug}",
        }), {
            "provider": "recruitee",
            "tenant": max_tenant,
            "requisition": max_slug,
            "url": f"https://{max_tenant}.recruitee.com/o/{max_slug}",
        })
        self.assertEqual(self.adapter.normalize_route({
            "provider": "recruitee",
            "url": "https://a.recruitee.com/o/a",
        }), {
            "provider": "recruitee",
            "tenant": "a",
            "requisition": "a",
            "url": "https://a.recruitee.com/o/a",
        })

        invalid_routes = (
            None,
            [],
            {"url": ROUTE},
            {"provider": 123, "url": ROUTE},
            {"provider": "lever", "url": ROUTE},
            {"provider": "recruitee", "url": None},
            {"provider": "recruitee", "url": 123},
            {"provider": "recruitee", "url": ""},
            {"provider": "recruitee", "url": "http://example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "ftp://example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com.attacker.test/o/job"},
            {"provider": "recruitee", "url": "https://recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://a.b.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://-example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example-.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://ex_ample.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://" + "a" * 64 + ".recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://user@example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://user:pass@example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com:8443/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com:80/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job/extra"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job%2fother"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/jobs/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/-bad"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/bad-"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/software_engineer"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/" + "a" * 121},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job#apply"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job "},
            {"provider": "recruitee", "url": " https://example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job\n"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job\\evil"},
            {"provider": "recruitee", "url": ROUTE + "?" + "a" * 2100},
            {"provider": "recruitee", "url": ROUTE, "tenant": "other"},
            {"provider": "recruitee", "url": ROUTE, "tenant": 123},
            {"provider": "recruitee", "url": ROUTE, "tenant": ""},
            {"provider": "recruitee", "url": ROUTE, "requisition": "different-job"},
            {"provider": "recruitee", "url": ROUTE, "requisition": ["software-engineer"]},
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(normalize_route("lever", {"provider": "lever", "url": ROUTE}))

        network, sockets, browser = offline_sentinels()
        with network, sockets, browser:
            self.assertEqual(analyze_application_form(
                "recruitee",
                "<form><input id='email' name='email' type='email'></form>",
                route_url="https://example.recruitee.com.attacker.test/o/software-engineer",
            ), {
                "status": "REVIEW_REQUIRED",
                "reason": "ROUTE_UNSUPPORTED",
                "fields": [],
            })
            self.assertEqual(analyze_application_form(
                "lever",
                "<form><input id='email' name='email' type='email'></form>",
                route_url=ROUTE,
            ), {
                "status": "REVIEW_REQUIRED",
                "reason": "ROUTE_UNSUPPORTED",
                "fields": [],
            })
            detected = detect_ats(ROUTE)
            self.assertEqual(detected.status, "MATCH")
            self.assertEqual(detected.provider, "recruitee")
            self.assertFalse(detected.application_supported)
            lookalike = detect_ats(
                "https://example.recruitee.com.attacker.test/o/software-engineer",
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
                report = analyze_application_form("recruitee", markup, route_url=ROUTE)
                repeat = analyze_application_form("recruitee", markup, route_url=ROUTE)
                from_bytes = analyze_application_form(
                    "recruitee", markup.encode("utf-8"), route_url=ROUTE,
                )
            with self.subTest(fixture=name):
                self.assertEqual(report, expected[name])
                self.assertEqual(repeat, expected[name])
                self.assertEqual(from_bytes, expected[name])
                self.assertEqual(set(report), {"status", "reason", "fields"})
                self.assertIn(report["status"], {"ANALYZED", "REVIEW_REQUIRED"})
                self.assertIsInstance(report["fields"], list)
                serialized = json.dumps(report, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)
                self.assertNotIn("PRIVATE_", serialized)
                self.assertNotIn("submission", serialized)
                self.assertNotIn("confirmation", serialized)
                for field in report["fields"]:
                    self.assertEqual(set(field), {
                        "id", "name", "type", "required", "review_reason",
                    })
                    self.assertIs(type(field["required"]), bool)
                    self.assertIsInstance(field["type"], str)

    def test_custom_prompt_under_known_field_name_stops_for_human_review(self):
        known = {
            "tag": "input", "id": "email", "name": "email", "input_type": "email",
            "labels": [], "placeholder": None, "aria_label": None,
            "sensitivity": "STANDARD", "ambiguous": False,
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [{**known, "labels": ["Email address"]}],
        }))
        for field in (
            {**known, "labels": ["Describe your availability"]},
            {**known, "aria_label": "Why do you want to work here?"},
            {**known, "placeholder": "Describe your availability"},
            {**known, "labels": ["Email address"],
             "aria_label": "Why do you want to work here?"},
            {**known, "labels": ["Email\u00a0address"]},
            {**known, "aria_label": "Prénom"},
            {**known, "labels": "Describe your availability"},
            {**known, "labels": [], "aria_label": 123},
        ):
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))

        for markup in (
            '<form><label for="email">Describe your availability</label>'
            '<input id="email" name="email" type="email"></form>',
            '<form><input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><input id="email" name="email" type="email" '
            'placeholder="Describe your availability"></form>',
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" '
            'aria-label="Why do you want to work here?"></form>',
            '<form><label for="first_name">Prénom</label>'
            '<input id="first_name" name="first_name" type="text"></form>',
        ):
            with self.subTest(markup=markup):
                report = analyze_application_form("recruitee", markup, route_url=ROUTE)
                self.assertEqual(report["status"], "REVIEW_REQUIRED")
                self.assertEqual(report["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                self.assertEqual(report["fields"][0]["review_reason"],
                                 "UNKNOWN_QUESTION")

    def test_page_review_gate_stops_custom_prompt_without_native_inspection(self):
        analysis = {
            "status": "PASS", "fields": [{
                "tag": "input", "id": "email", "name": "email",
                "input_type": "email", "labels": [],
                "placeholder": None,
                "aria_label": "Why do you want to work here?",
                "sensitivity": "STANDARD", "ambiguous": False,
            }],
        }

        class ChallengeLocator:
            def count(self):
                return 0

        class ReviewPage:
            def __init__(self):
                self.form_inspected = False

            def locator(self, selector):
                if selector == "form":
                    self.form_inspected = True
                    raise AssertionError("native validity must not be inspected")
                return ChallengeLocator()

        page = ReviewPage()
        with patch(
            "services.applications.adapters.greenhouse.analyze_form_page",
            return_value=analysis,
        ):
            analyzed = self.adapter.analyze_page(page)
            self.assertEqual(analyzed, analysis)
            self.assertTrue(self.adapter.requires_human_review(analyzed))
            self.assertEqual(
                self.adapter.validate_page(page, analyzed),
                {"status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW"},
            )
        self.assertFalse(page.form_inspected)

    def test_upload_rejects_public_origin_before_inspection(self):
        class PublicOriginPage:
            url = "https://example.recruitee.com/o/software-engineer"

            def __getattr__(self, name):
                raise AssertionError(f"page.{name} inspected before origin rejection")

        with self.assertRaisesRegex(
            ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$",
        ):
            self.adapter.upload_mock_fixture_documents(
                PublicOriginPage(), object(), object())

        class Poison:
            def __getattribute__(self, name):
                raise AssertionError("fixture input inspected after check")

        cancelled = OperationCancelled("synthetic cancellation")
        def check():
            raise cancelled

        with self.assertRaises(OperationCancelled) as caught:
            self.adapter.upload_mock_fixture_documents(
                Poison(), Poison(), Poison(), check=check,
            )
        self.assertIs(caught.exception, cancelled)


if __name__ == "__main__":
    unittest.main()
