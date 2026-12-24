"""Focused Chromium contract for a custom Breezy prompt under a known field name (#353)."""
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

from services.applications.adapters.breezy import BreezyApplicationAdapter


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "breezy_application_form.html"
PRIVATE_TEXTS = (
    "PRIVATE-BREEZY-EMAIL",
    "PRIVATE-BREEZY-CUSTOM-ANSWER",
    "Why do you want to work here?",
    "Tell us about your experience",
    "Describe your relevant experience",
)


class BreezyKnownFieldPromptTests(unittest.TestCase):
    def test_custom_prompt_under_known_field_name_stops_for_human_review(self):
        adapter = BreezyApplicationAdapter()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(FIXTURE.read_text(encoding="utf-8"))

                analysis = adapter.analyze_page(page)

                self.assertTrue(adapter.requires_human_review(analysis), analysis)
                serialized = repr(analysis)
                for private_text in PRIVATE_TEXTS:
                    self.assertNotIn(private_text, serialized)
                self.assertEqual(
                    page.locator("#email").input_value(), "PRIVATE-BREEZY-EMAIL",
                )
                self.assertEqual(
                    page.locator("#phone").input_value(),
                    "PRIVATE-BREEZY-CUSTOM-ANSWER",
                )
                self.assertEqual(page.evaluate("window.fixtureActions"), {
                    "clicks": 0, "changes": 0, "submits": 0,
                })
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
