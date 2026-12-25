"""Owned-loopback Recruitee field-fill and fixture confirmation contract."""
from __future__ import annotations

import hashlib
import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.greenhouse import file_controls_browser_visible
from services.applications.adapters.recruitee import RecruiteeApplicationAdapter
from services.applications.upload_integrity import snapshot_bytes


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

    def test_stale_reviewed_form_is_rejected_before_any_value_is_filled(self):
        adapter = RecruiteeApplicationAdapter()
        form = '''<!doctype html><html><body><form>
          <input id="full_name" name="full_name" aria-label="Full name" required>
          <input id="email" name="email" aria-label="Email" type="email" required>
        </form></body></html>'''

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()

                def serve_fixture(route):
                    if route.request.url != "http://127.0.0.1:8766/ats/native/recruitee/stale":
                        raise AssertionError("fixture attempted a non-owned browser request")
                    route.fulfill(status=200, content_type="text/html", body=form)

                page.route("**/*", serve_fixture)
                page.goto("http://127.0.0.1:8766/ats/native/recruitee/stale")
                analysis = adapter.analyze_page(page)
                self.assertFalse(adapter.requires_human_review(analysis))

                # A changed form invalidates the review snapshot before filling.
                page.locator("#email").evaluate(
                    "element => element.setAttribute('aria-label', 'Custom question')",
                )
                with self.assertRaisesRegex(
                        ValueError, "^RECRUITEE_FORM_REQUIRES_HUMAN_REVIEW$"):
                    adapter.fill_mock_fixture_fields(page, analysis, {
                        "full_name": "Synthetic Applicant",
                        "email": "synthetic@example.invalid",
                    })
                self.assertEqual(page.locator("#full_name").input_value(), "")
                self.assertEqual(page.locator("#email").input_value(), "")
            finally:
                browser.close()

    def test_fixture_confirmation_is_unknown_when_marker_is_missing_or_invalid(self):
        adapter = RecruiteeApplicationAdapter()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                fixture = "http://127.0.0.1:8766/ats/native/recruitee/receipt/confirmation"
                body = {"html": "<!doctype html><html><body><p>Still processing.</p></body></html>"}

                def serve_fixture(route):
                    if route.request.url not in {fixture, fixture.removesuffix("/confirmation")}:
                        raise AssertionError("fixture attempted a non-owned browser request")
                    route.fulfill(status=200, content_type="text/html", body=body["html"])

                page.route("**/*", serve_fixture)
                page.goto(fixture)
                self.assertEqual(adapter.detect_mock_fixture_confirmation(page), {
                    "status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_UNAVAILABLE",
                })
                body["html"] = '''<!doctype html><html><body>
                  <p data-recruitee-fixture-confirmation="true"
                     data-confirmation-reference="receipt-1">Received</p>
                </body></html>'''
                page.goto(fixture.removesuffix("/confirmation"))
                self.assertEqual(adapter.detect_mock_fixture_confirmation(page), {
                    "status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_NOT_RECEIPT_PATH",
                })
                page.goto(fixture)

                body["html"] = '''<!doctype html><html><body>
                  <p data-recruitee-fixture-confirmation="true"
                     data-confirmation-reference="https://public.example/receipt">Received</p>
                </body></html>'''
                page.reload()
                self.assertEqual(adapter.detect_mock_fixture_confirmation(page), {
                    "status": "UNKNOWN", "reason": "FIXTURE_CONFIRMATION_INVALID",
                })
            finally:
                browser.close()

    def test_owned_fixture_document_upload_attaches_verified_files_only(self):
        adapter = RecruiteeApplicationAdapter()
        form = '''<!doctype html><html><body><form method="post"
          action="/ats/native/recruitee/C/confirmation">
          <input id="full_name" name="full_name" aria-label="Full name" required>
          <input id="email" name="email" aria-label="Email" type="email" required>
          <input id="resume_upload" name="resume" aria-label="Resume" type="file" required>
          <input id="cover_letter_upload" name="cover_letter" aria-label="Cover letter" type="file">
          <button type="submit">Submit fixture</button>
        </form></body></html>'''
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
                    if route.request.url == "http://127.0.0.1:8770/ats/native/recruitee/C":
                        route.fulfill(status=200, content_type="text/html", body=form)
                    else:
                        raise AssertionError("fixture attempted a non-owned browser request")

                page.route("**/*", serve)
                page.goto("http://127.0.0.1:8770/ats/native/recruitee/C")
                analysis = adapter.analyze_page(page)
                self.assertEqual(analysis["status"], "PASS", analysis)
                # The public review gate still asks for review of document fields;
                # only the owned fixture page may clear them for attachment.
                self.assertTrue(adapter.requires_human_review(analysis))
                self.assertFalse(adapter._review_required_for_page(page, analysis))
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
            finally:
                browser.close()

    def test_public_recruitee_upload_is_rejected_before_any_inspection(self):
        class PublicPage:
            url = "https://acme.recruitee.com/o/software-engineer"

            def locator(self, _selector):
                raise AssertionError("public Recruitee page must not be inspected")

        adapter = RecruiteeApplicationAdapter()
        with self.assertRaisesRegex(ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$"):
            adapter.upload_mock_fixture_documents(PublicPage(), {"status": "PASS", "fields": []}, [])

    def test_hidden_file_control_without_visible_evidence_requires_review(self):
        adapter = RecruiteeApplicationAdapter()
        form = '''<!doctype html><html><body><form method="post"
          action="/ats/native/recruitee/H/confirmation">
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
                    if route.request.url == "http://127.0.0.1:8771/ats/native/recruitee/H":
                        route.fulfill(status=200, content_type="text/html", body=form)
                    else:
                        raise AssertionError("fixture attempted a non-owned browser request")

                page.route("**/*", serve)
                page.goto("http://127.0.0.1:8771/ats/native/recruitee/H")
                analysis = adapter.analyze_page(page)
                self.assertTrue(adapter._review_required_for_page(page, analysis))
                self.assertFalse(file_controls_browser_visible(page, analysis))
            finally:
                browser.close()
