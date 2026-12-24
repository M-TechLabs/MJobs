"""Deterministic offline contract tests for the Workable adapter (MJ-REQ-122.A05)."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from services.applications.adapters import workable
from services.applications.adapters.workable import WorkableApplicationAdapter
from services.applications.form_review_providers import analyze_application_form
from services.applications.provider_registry import capabilities, providers
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


FIXTURE_DIR = (
    Path(__file__).resolve().parents[1] / "fixtures" / "adapter_350" / "workable"
)
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
CANONICAL_ROUTE = "https://apply.workable.com/exampleco/j/abc123def"
CANONICAL_NORMALIZED = {
    "provider": "workable",
    "tenant": "exampleco",
    "requisition": "abc123def",
    "url": CANONICAL_ROUTE,
}
PRIVATE_MARKERS = (
    "PRIVATE_DECOY_NAME_350",
    "private-workable-350@example.invalid",
    "PRIVATE_DECOY_ANSWER_350",
    "PRIVATE_DECOY_GENDER_350",
    "PRIVATE_DECOY_PASSWORD_350",
    "+10000000350",
)


class WorkableAdapterContract350Tests(unittest.TestCase):
    def setUp(self):
        self.adapter = WorkableApplicationAdapter()

    def test_capabilities_declare_only_review_first_behavior(self):
        self.assertEqual(self.adapter.capabilities(), {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_field_fill": True,
            "mock_fixture_confirmation": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })
        self.assertIn("workable", providers())
        self.assertEqual(capabilities("workable"), self.adapter.capabilities())
        for name in (
            "fill", "click", "goto", "press_key", "set_input_files",
            "submit", "submit_application", "confirm",
        ):
            self.assertFalse(callable(getattr(self.adapter, name, None)), name)

    def test_route_normalization_allowlist_and_identity_conflicts(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "workable",
            "url": "https://Apply.Workable.com/ExampleCo/j/ABC123DEF/?source=fixture",
            "tenant": "ExampleCo",
            "requisition": "ABC123DEF",
        }), CANONICAL_NORMALIZED)
        invalid_routes = (
            {"provider": "lever", "url": CANONICAL_ROUTE},
            {"provider": "w\u043erkable", "url": CANONICAL_ROUTE},
            {"provider": "workable", "url": "http://apply.workable.com/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com.evil.test/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.work\u0430ble.com/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://user@apply.workable.com/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com:443/exampleco/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc123def#fragment"},
            {"provider": "workable", "url": "https://apply.workable.com/example%2fother/j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco\\j/abc123def"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc123def/apply"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abcdefghijklmnopqrstuvwxyzabcdefghijklmnop"},
            {"provider": "workable", "url": "https://apply.workable.com/exampleco/j/abc123def\n"},
            {"provider": "workable", "url": "https://jobs.workable.com/view/exampleco/abc123def"},
            {"provider": "workable", "url": CANONICAL_ROUTE, "tenant": "other"},
            {"provider": "workable", "url": CANONICAL_ROUTE, "requisition": "other"},
        )
        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        self.assertIsNone(self.adapter.normalize_route(None))

    def test_fixture_corpus_matches_golden_keys_and_static_analysis_is_value_free(self):
        fixture_names = sorted(path.stem for path in FIXTURE_DIR.glob("*.html"))
        self.assertEqual(fixture_names, sorted(EXPECTED))
        for fixture_name in fixture_names:
            with self.subTest(fixture=fixture_name):
                payload = (FIXTURE_DIR / f"{fixture_name}.html").read_bytes()
                analysis = analyze_application_form(
                    "workable", payload, route_url=CANONICAL_ROUTE,
                )
                self.assertEqual(analysis, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "DOM_INSPECTION_REQUIRED",
                    "fields": [],
                })
                off_host = analyze_application_form(
                    "workable", payload,
                    route_url="https://apply.workable.com.evil.test/exampleco/j/abc123def",
                )
                self.assertEqual(off_host, {
                    "status": "REVIEW_REQUIRED",
                    "reason": "ROUTE_UNSUPPORTED",
                    "fields": [],
                })
                serialized = json.dumps(analysis, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)

    def test_challenge_detection_runs_before_form_metadata_and_control_reads(self):
        with patch.object(workable, "count_page_selector", return_value=1) as count, \
                patch.object(
                    workable, "analyze_form_page",
                    side_effect=AssertionError("metadata must not be read"),
                ):
            analysis = self.adapter.analyze_page(object())
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "CHALLENGE_PROTECTED_FORM",
            "fields": [],
        })
        self.assertTrue(self.adapter.requires_human_review(analysis))
        self.assertIn("captcha", count.call_args.args[1])
        self.assertIn("[data-cf-chl]", count.call_args.args[1])

    def test_challenge_check_failures_fail_closed_before_metadata(self):
        with patch.object(
                    workable, "count_page_selector",
                    side_effect=RuntimeError("synthetic selector failure"),
                ), patch.object(
                    workable, "analyze_form_page",
                    side_effect=AssertionError("metadata must not be read"),
                ):
            analysis = self.adapter.analyze_page(object())
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "CHALLENGE_CHECK_UNAVAILABLE",
            "fields": [],
        })
        self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_durable_control_failures_propagate_before_metadata(self):
        for control_error in (
            OperationCancelled("synthetic cancellation"),
            OperationTimedOut("synthetic timeout"),
            OperationControlUnavailable(),
        ):
            with self.subTest(error=type(control_error).__name__):
                with patch.object(
                            workable, "count_page_selector",
                            side_effect=control_error,
                        ), patch.object(
                            workable, "analyze_form_page",
                            side_effect=AssertionError("metadata must not be read"),
                        ):
                    with self.assertRaises(type(control_error)):
                        self.adapter.analyze_page(object())

    def test_challenge_selectors_cover_embedded_widget_shapes(self):
        for selector in (
            'iframe[src*="captcha" i]',
            'iframe[title*="captcha" i]',
            'iframe[src*="challenge" i]',
            'iframe[title*="challenge" i]',
            '[name*="captcha" i]',
            '[data-cf-chl]',
            '[class*="challenge" i]',
            '[id*="challenge" i]',
            '[data-sitekey]',
        ):
            with self.subTest(selector=selector):
                self.assertIn(selector, workable._CHALLENGE_SELECTOR)

    def test_control_script_fails_closed_for_aria_readonly_and_transformed_clipping(self):
        script = workable._CONTROL_INTERACTIVITY_SCRIPT
        self.assertIn("getAttribute('aria-readonly')", script)
        self.assertIn("String(value).trim().toLowerCase() !== 'false'", script)
        self.assertIn("const editable = !inert && !ariaReadonly", script)
        self.assertIn("hasNonIdentityTransform", script)
        self.assertIn("transformedClip", script)
        self.assertIn("visible = false;", script)

    def test_requires_human_review_rejects_unproven_control_states(self):
        base = {
            "tag": "input", "input_type": "email", "name": "email", "id": "email",
            "labels": ["Email"], "aria_label": "Email", "sensitivity": "STANDARD",
            "ambiguous": False, "visible": True, "editable": True, "interactive": True,
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [base],
        }))
        for override in (
            {"visible": False},
            {"editable": False},
            {"interactive": False},
            {"sensitivity": "SENSITIVE"},
            {"aria_label": "Why do you want to work here?"},
            {"name": "email_captcha"},
        ):
            with self.subTest(override=override):
                field = {**base, **override}
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))


if __name__ == "__main__":
    unittest.main()
