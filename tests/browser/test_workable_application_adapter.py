"""Controlled headless Chromium checks for the synthetic Workable fixtures."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from services.applications.adapters import workable
from services.applications.adapters.workable import WorkableApplicationAdapter


FIXTURE_DIR = (
    Path(__file__).resolve().parents[1]
    / "fixtures" / "adapter_350" / "workable"
)
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
PRIVATE_MARKERS = (
    "PRIVATE_DECOY_NAME_350",
    "private-workable-350@example.invalid",
    "PRIVATE_DECOY_ANSWER_350",
    "PRIVATE_DECOY_GENDER_350",
    "PRIVATE_DECOY_PASSWORD_350",
    "+10000000350",
)


def _summary(analysis, adapter):
    return {
        "status": analysis.get("status"),
        "reason": analysis.get("reason"),
        "requires_human_review": adapter.requires_human_review(analysis),
        "fields": [
            {
                "name": field.get("name"),
                "tag": field.get("tag"),
                "input_type": field.get("input_type"),
                "sensitivity": field.get("sensitivity"),
                "visible": field.get("visible"),
                "editable": field.get("editable"),
                "interactive": field.get("interactive"),
            }
            for field in analysis.get("fields", [])
        ],
    }


class WorkableApplicationAdapterBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except BaseException:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(service_workers="block")
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.requests = []
        self.page.route("**/*", self._refuse_request)

    def _refuse_request(self, route):
        self.requests.append(route.request.url)
        route.abort()

    def test_fixture_corpus_matches_golden_reports_offline(self):
        adapter = WorkableApplicationAdapter()
        fixture_names = sorted(path.stem for path in FIXTURE_DIR.glob("*.html"))
        self.assertEqual(fixture_names, sorted(EXPECTED))
        for fixture_name in fixture_names:
            with self.subTest(fixture=fixture_name):
                self.requests.clear()
                markup = (FIXTURE_DIR / f"{fixture_name}.html").read_text(
                    encoding="utf-8",
                )
                self.page.set_content(markup)
                analysis = adapter.analyze_page(self.page)
                self.assertEqual(_summary(analysis, adapter), EXPECTED[fixture_name])
                serialized = json.dumps(analysis, sort_keys=True)
                for marker in PRIVATE_MARKERS:
                    self.assertNotIn(marker, serialized)
                allowed_prefixes = {
                    "challenge_iframe": ("https://challenges.cloudflare.com/",),
                    "challenge_iframe_title": ("https://widgets.example.invalid/",),
                }.get(fixture_name)
                if allowed_prefixes is not None:
                    # The embedded challenge iframe attempt is aborted locally
                    # by page.route and never reaches the network.
                    self.assertTrue(all(
                        url.startswith(allowed_prefixes) for url in self.requests
                    ), self.requests)
                else:
                    self.assertEqual(self.requests, [], fixture_name)

    def test_aria_readonly_and_transformed_clipping_fail_closed(self):
        adapter = WorkableApplicationAdapter()
        self.page.set_content(
            (FIXTURE_DIR / "aria_readonly.html").read_text(encoding="utf-8"),
        )
        readonly = adapter.analyze_page(self.page)
        self.assertEqual(readonly.get("status"), "PASS")
        self.assertIs(readonly["fields"][0].get("editable"), False)
        self.assertTrue(adapter.requires_human_review(readonly))

        self.page.set_content(
            (FIXTURE_DIR / "transformed_clipped_control.html").read_text(
                encoding="utf-8",
            ),
        )
        clipped = adapter.analyze_page(self.page)
        self.assertEqual(clipped.get("status"), "PASS")
        self.assertIs(clipped["fields"][0].get("visible"), False)
        self.assertTrue(adapter.requires_human_review(clipped))
        self.assertEqual(self.requests, [])

    def test_aria_readonly_variants_fail_closed_case_insensitively(self):
        adapter = WorkableApplicationAdapter()
        self.page.set_content(
            (FIXTURE_DIR / "aria_readonly_variants.html").read_text(
                encoding="utf-8",
            ),
        )
        analysis = adapter.analyze_page(self.page)
        self.assertEqual(
            _summary(analysis, adapter), EXPECTED["aria_readonly_variants"],
        )
        fields = {field["name"]: field for field in analysis["fields"]}
        for name in (
            "email_upper", "email_mixed", "email_spaced",
            "email_one", "email_ancestor",
        ):
            with self.subTest(name=name):
                self.assertIs(fields[name]["editable"], False)
        self.assertIs(fields["email_writable"]["editable"], True)
        self.assertTrue(adapter.requires_human_review(analysis))
        self.assertEqual(self.requests, [])

    def test_challenge_iframe_title_only_fails_closed(self):
        adapter = WorkableApplicationAdapter()
        self.requests.clear()
        self.page.set_content(
            (FIXTURE_DIR / "challenge_iframe_title.html").read_text(
                encoding="utf-8",
            ),
        )
        analysis = adapter.analyze_page(self.page)
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "CHALLENGE_PROTECTED_FORM",
            "fields": [],
        })
        self.assertTrue(adapter.requires_human_review(analysis))
        self.assertTrue(all(
            url.startswith("https://widgets.example.invalid/")
            for url in self.requests
        ), self.requests)

    def test_challenge_detection_precedes_metadata_read(self):
        adapter = WorkableApplicationAdapter()
        self.page.set_content(
            (FIXTURE_DIR / "challenge_data_cf_chl.html").read_text(encoding="utf-8"),
        )
        with patch.object(
            workable, "analyze_form_page",
            side_effect=AssertionError("metadata must not be read"),
        ):
            analysis = adapter.analyze_page(self.page)
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "CHALLENGE_PROTECTED_FORM",
            "fields": [],
        })
        self.assertTrue(adapter.requires_human_review(analysis))
        self.assertEqual(self.requests, [])

    def test_control_identity_change_after_metadata_fails_closed_offline(self):
        adapter = WorkableApplicationAdapter()
        markup = (FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
        self.page.set_content(markup)
        original = workable.analyze_form_page

        def mutate_after_metadata(page, *, check=None):
            analysis = (original(page, check=check) if check is not None
                        else original(page))
            page.evaluate("""() => {
                const input = document.getElementById('email');
                input.name = 'custom_question';
                input.id = 'custom_question';
                input.type = 'text';
                input.setAttribute('aria-label', 'Why do you want to work here?');
            }""")
            return analysis

        with patch.object(
            workable, "analyze_form_page", side_effect=mutate_after_metadata,
        ):
            analysis = adapter.analyze_page(self.page)
        self.assertEqual(analysis, {
            "status": "UNKNOWN",
            "reason": "FORM_CONTROL_METADATA_CHANGED",
            "fields": [],
        })
        self.assertTrue(adapter.requires_human_review(analysis))
        serialized = json.dumps(analysis, sort_keys=True)
        for marker in PRIVATE_MARKERS:
            self.assertNotIn(marker, serialized)
        self.assertEqual(
            self.page.locator("#custom_question").input_value(),
            "private-workable-350@example.invalid",
        )
        self.assertEqual(self.requests, [])

    def test_standard_contact_fixture_is_read_only(self):
        adapter = WorkableApplicationAdapter()
        markup = (FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
        self.page.set_content(markup)
        self.page.evaluate("""() => {
            window.fixtureActions = {input: 0, change: 0, submit: 0};
            for (const kind of Object.keys(window.fixtureActions)) {
                document.getElementById('workable-application').addEventListener(
                    kind, event => {
                        window.fixtureActions[kind]++;
                        if (kind === 'submit') event.preventDefault();
                    },
                );
            }
        }""")
        analysis = adapter.analyze_page(self.page)
        self.assertEqual(_summary(analysis, adapter), EXPECTED["standard_contact"])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.page.evaluate("window.fixtureActions"), {
            "input": 0, "change": 0, "submit": 0,
        })
        self.assertEqual(
            self.page.locator("#email").input_value(),
            "private-workable-350@example.invalid",
        )
        self.assertEqual(
            self.page.locator("#full_name").input_value(),
            "PRIVATE_DECOY_NAME_350",
        )


if __name__ == "__main__":
    unittest.main()
