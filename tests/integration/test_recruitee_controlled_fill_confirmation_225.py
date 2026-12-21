"""Owned-loopback Recruitee field-fill and fixture confirmation contract."""
from __future__ import annotations

import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.recruitee import RecruiteeApplicationAdapter


class RecruiteeControlledFillConfirmation225Tests(unittest.TestCase):
    def test_approved_fields_fill_and_owned_fixture_receipt_is_detected(self):
        adapter = RecruiteeApplicationAdapter()
        form = '''<!doctype html><html><body><form
          action="/ats/native/recruitee/B/confirmation" method="post">
          <input id="full_name" name="full_name" aria-label="Full name" required>
          <input id="email" name="email" aria-label="Email" type="email" required>
          <button type="submit">Submit fixture</button>
        </form></body></html>'''
        confirmation = '''<!doctype html><html><body>
          <p role="status" data-recruitee-fixture-confirmation="true"
             data-confirmation-reference="fixture-recruitee-B">Received.</p>
        </body></html>'''

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()

                def serve_only_owned_fixture(route):
                    if route.request.url == "http://127.0.0.1:8766/ats/native/recruitee/B":
                        route.fulfill(status=200, content_type="text/html", body=form)
                        return
                    if route.request.url == (
                            "http://127.0.0.1:8766/ats/native/recruitee/B/confirmation"):
                        route.fulfill(status=200, content_type="text/html", body=confirmation)
                        return
                    raise AssertionError("fixture attempted a non-owned browser request")

                page.route("**/*", serve_only_owned_fixture)
                page.goto("http://127.0.0.1:8766/ats/native/recruitee/B")
                analysis = adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "PASS", analysis)
                self.assertFalse(adapter.requires_human_review(analysis))
                with self.assertRaisesRegex(
                        ValueError, "^RECRUITEE_REVIEWED_VALUES_INVALID$"):
                    adapter.fill_mock_fixture_fields(
                        page, analysis, {"full_name": "Synthetic Applicant"},
                    )
                self.assertEqual(page.locator("#full_name").input_value(), "")
                self.assertEqual(page.locator("#email").input_value(), "")
                filled = adapter.fill_mock_fixture_fields(page, analysis, {
                    "full_name": "Synthetic Applicant",
                    "email": "synthetic@example.invalid",
                })
                self.assertEqual(filled, {"status": "FILLED", "field_count": 2})
                self.assertEqual(page.locator("#full_name").input_value(), "Synthetic Applicant")
                self.assertEqual(page.locator("#email").input_value(), "synthetic@example.invalid")

                # The test submits only to the route-intercepted synthetic fixture.
                page.get_by_role("button", name="Submit fixture").click()
                self.assertEqual(adapter.detect_mock_fixture_confirmation(page), {
                    "status": "CONFIRMED_FIXTURE", "reference": "fixture-recruitee-B",
                })
            finally:
                browser.close()

    def test_public_page_is_rejected_before_browser_inspection(self):
        class PublicPage:
            url = "https://example.recruitee.com/o/role"

            def locator(self, _selector):
                raise AssertionError("public Recruitee page must not be inspected")

        adapter = RecruiteeApplicationAdapter()
        with self.assertRaisesRegex(ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$"):
            adapter.fill_mock_fixture_fields(
                PublicPage(), {"status": "PASS", "fields": []}, {"x": "value"},
            )
        with self.assertRaisesRegex(ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$"):
            adapter.detect_mock_fixture_confirmation(PublicPage())
