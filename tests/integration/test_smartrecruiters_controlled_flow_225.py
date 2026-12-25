"""Owned-loopback SmartRecruiters fixture journey; external submission stays off."""
from __future__ import annotations

import hashlib
import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.greenhouse import file_controls_browser_visible
from services.applications.adapters.smartrecruiters import SmartRecruitersApplicationAdapter
from services.applications.upload_integrity import snapshot_bytes


class SmartRecruitersControlledFlow225Tests(unittest.TestCase):
    def test_owned_fixture_fill_upload_validation_and_confirmation(self):
        adapter = SmartRecruitersApplicationAdapter()
        form = '''<!doctype html><form method="post" action="/ats/native/smartrecruiters/A/confirmation">
          <input id="full_name" name="full_name" aria-label="Full name" required>
          <input id="email" name="email" aria-label="Email" type="email" required>
          <input id="resume_upload" name="resume" aria-label="Resume" type="file" required>
          <input id="cover_letter_upload" name="cover_letter" aria-label="Cover letter" type="file">
          <button type="submit">Submit fixture</button></form>'''
        receipt = '''<!doctype html><p data-smartrecruiters-fixture-confirmation="true"
          data-confirmation-reference="fixture-smartrecruiters-A">Received</p>'''
        resume, letter = b"%PDF-1.4\nsynthetic resume\n", b"%PDF-1.4\nsynthetic letter\n"
        snapshots = [
            snapshot_bytes("resume", "fixture-resume", "resume.pdf", "application/pdf",
                           resume, hashlib.sha256(resume).hexdigest()),
            snapshot_bytes("cover-letter", "fixture-letter", "letter.pdf", "application/pdf",
                           letter, hashlib.sha256(letter).hexdigest()),
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()

                def serve(route):
                    if route.request.url == "http://127.0.0.1:8768/ats/native/smartrecruiters/A":
                        route.fulfill(status=200, content_type="text/html", body=form)
                    elif route.request.url == (
                            "http://127.0.0.1:8768/ats/native/smartrecruiters/A/confirmation"):
                        route.fulfill(status=200, content_type="text/html", body=receipt)
                    else:
                        raise AssertionError("fixture attempted a non-owned browser request")

                page.route("**/*", serve)
                page.goto("http://127.0.0.1:8768/ats/native/smartrecruiters/A")
                analysis = adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "PASS", analysis)
                self.assertTrue(adapter.requires_human_review(analysis))
                self.assertFalse(adapter._review_required_for_page(page, analysis))
                self.assertEqual(adapter.validate_page(page, analysis), {
                    "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
                })
                self.assertEqual(adapter.fill_mock_fixture_fields(page, analysis, {
                    "full_name": "Synthetic Applicant", "email": "synthetic@example.invalid",
                }), {"status": "FILLED", "field_count": 2})
                analysis = adapter.analyze_page(page)
                self.assertEqual(adapter.validate_page(page, analysis), {
                    "status": "PASS", "reason": None,
                })
                uploaded = adapter.upload_mock_fixture_documents(page, analysis, snapshots)
                self.assertEqual(len(uploaded), 2)
                self.assertEqual(page.locator('input[type="file"]').evaluate_all(
                    "nodes => nodes.map(node => node.files.length)"), [1, 1])
                page.get_by_role("button", name="Submit fixture").click()
                self.assertEqual(adapter.detect_mock_fixture_confirmation(page), {
                    "status": "CONFIRMED_FIXTURE", "reference": "fixture-smartrecruiters-A",
                })
            finally:
                browser.close()

    def test_public_page_is_rejected_before_fixture_actions(self):
        class PublicPage:
            url = "https://jobs.smartrecruiters.com/example/12345678-role"

            def locator(self, _selector):
                raise AssertionError("public SmartRecruiters page must not be inspected")

        adapter = SmartRecruitersApplicationAdapter()
        page = PublicPage()
        with self.assertRaisesRegex(ValueError, "^SMARTRECRUITERS_OWNED_FIXTURE_REQUIRED$"):
            adapter.fill_mock_fixture_fields(page, {"status": "PASS", "fields": []}, {"email": "x"})
        with self.assertRaisesRegex(ValueError, "^SMARTRECRUITERS_OWNED_FIXTURE_REQUIRED$"):
            adapter.upload_mock_fixture_documents(page, {"status": "PASS", "fields": []}, [])
        with self.assertRaisesRegex(ValueError, "^SMARTRECRUITERS_OWNED_FIXTURE_REQUIRED$"):
            adapter.detect_mock_fixture_confirmation(page)

    def test_hidden_file_control_without_visible_evidence_requires_review(self):
        adapter = SmartRecruitersApplicationAdapter()
        form = '''<!doctype html><html><body><form method="post"
          action="/ats/native/smartrecruiters/H/confirmation">
          <input id="full_name" name="full_name" aria-label="Full name" required>
          <input id="email" name="email" aria-label="Email" type="email" required>
          <input id="resume_upload" name="resume" aria-label="Resume" type="file" required
            style="display:none">
          <button type="submit">Submit fixture</button></form></body></html>'''

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()

                def serve(route):
                    if route.request.url == "http://127.0.0.1:8772/ats/native/smartrecruiters/H":
                        route.fulfill(status=200, content_type="text/html", body=form)
                    else:
                        raise AssertionError("fixture attempted a non-owned browser request")

                page.route("**/*", serve)
                page.goto("http://127.0.0.1:8772/ats/native/smartrecruiters/H")
                analysis = adapter.analyze_page(page)
                self.assertTrue(adapter._review_required_for_page(page, analysis))
                self.assertFalse(file_controls_browser_visible(page, analysis))
            finally:
                browser.close()
