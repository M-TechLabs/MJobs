"""Controlled Chromium checks for the synthetic Teamtailor adapter fixtures."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from services.applications.adapters import teamtailor
from services.applications.adapters.teamtailor import TeamtailorApplicationAdapter


FIXTURE_DIR = (
    Path(__file__).resolve().parents[1]
    / "fixtures" / "adapter_352" / "teamtailor"
)
EXPECTED = json.loads(
    (FIXTURE_DIR / "expected_reports.json").read_text(encoding="utf-8")
)
PRIVATE_MARKERS = (
    "PRIVATE_DECOY_NAME_352",
    "private-decoy-352@example.invalid",
    "PRIVATE_DECOY_ANSWER_352",
    "PRIVATE_DECOY_HIDDEN_352",
    "PRIVATE_DECOY_PASSWORD_352",
    "+10000000352",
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
                "user_visible": field.get("user_visible"),
                "user_editable": field.get("user_editable"),
            }
            for field in analysis.get("fields", [])
        ],
    }


class TeamtailorApplicationAdapterBrowserTests(unittest.TestCase):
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
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.requests = []
        self.page.route("**/*", self._refuse_request)

    def _refuse_request(self, route):
        self.requests.append(route.request.url)
        route.abort()

    def test_synthetic_fixtures_match_golden_reports_offline(self):
        adapter = TeamtailorApplicationAdapter()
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
                if fixture_name == "challenge_iframe":
                    # The fixture's embedded challenge iframe attempt is aborted
                    # locally by page.route; it never reaches the network.
                    self.assertTrue(all(
                        url.startswith("https://challenges.cloudflare.com/")
                        for url in self.requests
                    ), self.requests)
                else:
                    self.assertEqual(self.requests, [], fixture_name)

    def test_control_identity_change_after_metadata_fails_closed_offline(self):
        adapter = TeamtailorApplicationAdapter()
        markup = (FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
        self.page.set_content(markup)
        original = teamtailor.analyze_form_page

        def mutate_after_metadata(page, *, check=None):
            analysis = (original(page, check=check) if check is not None
                        else original(page))
            page.evaluate("""() => {
                const input = document.getElementById('email');
                input.name = 'custom_question';
                input.id = 'custom_question';
                input.type = 'text';
                input.setAttribute('aria-label', 'Why do you want to work here?');
                input.removeAttribute('placeholder');
            }""")
            return analysis

        with patch.object(
                teamtailor, "analyze_form_page", side_effect=mutate_after_metadata,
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
            "private-decoy-352@example.invalid",
        )
        self.assertEqual(self.requests, [])

    def test_standard_contact_fixture_is_read_only(self):
        adapter = TeamtailorApplicationAdapter()
        markup = (FIXTURE_DIR / "standard_contact.html").read_text(encoding="utf-8")
        self.page.set_content(markup)
        self.page.evaluate("""() => {
            window.fixtureActions = {input: 0, change: 0, submit: 0};
            for (const kind of Object.keys(window.fixtureActions)) {
                document.getElementById('application').addEventListener(kind, event => {
                    window.fixtureActions[kind]++;
                    if (kind === 'submit') event.preventDefault();
                });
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
            "private-decoy-352@example.invalid",
        )


if __name__ == "__main__":
    unittest.main()
