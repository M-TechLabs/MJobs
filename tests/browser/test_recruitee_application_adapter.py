"""Controlled DOM checks for Recruitee's review-only validation surface."""
import json
import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.recruitee import RecruiteeApplicationAdapter


class RecruiteeApplicationAdapterBrowserTests(unittest.TestCase):
    def test_controlled_dom_validation_and_challenge_fail_closed(self):
        valid_form = '''<form>
          <input id="name" name="name" aria-label="Full name"
                 value="SYNTHETIC_NAME" required>
          <input id="email" name="email" aria-label="Email address" type="email"
                 value="synthetic@example.invalid" required>
        </form>'''
        malformed_form = valid_form.replace(
            'value="synthetic@example.invalid"', 'value="not-an-email"',
        )
        missing_required_form = valid_form.replace('value="SYNTHETIC_NAME"', 'value=""')
        challenge_form = valid_form.replace(
            "<form>", '<form><div class="cf-turnstile" data-sitekey="synthetic-site-key">SYNTHETIC_CHALLENGE</div>',
        )
        adapter = RecruiteeApplicationAdapter()
        reports = []
        requests = []

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                try:
                    context.route("**/*", lambda route: route.abort())
                    page = context.new_page()
                    page.on("request", lambda request: requests.append(request.url))

                    for markup in (
                        valid_form,
                        malformed_form,
                        missing_required_form,
                        challenge_form,
                    ):
                        page.set_content(markup)
                        analysis = adapter.analyze_page(page)
                        reports.append(analysis)
                        if markup != challenge_form:
                            reports.append(adapter.validate_page(page, analysis))
                        self.assertEqual(page.locator('input[type="file"]').count(), 0)

                    self.assertEqual(reports[1], {"status": "PASS", "reason": None})
                    self.assertEqual(reports[3], {
                        "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
                    })
                    self.assertEqual(reports[5], {
                        "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
                    })
                    self.assertEqual(reports[6], {
                        "status": "UNKNOWN", "reason": "CHALLENGE_PRESENT", "fields": [],
                    })
                    serialized = json.dumps(reports)
                    for private_value in (
                        "SYNTHETIC_NAME", "synthetic@example.invalid", "not-an-email",
                        "SYNTHETIC_CHALLENGE",
                    ):
                        self.assertNotIn(private_value, serialized)
                    self.assertEqual(requests, [])
                finally:
                    context.close()
            finally:
                browser.close()
