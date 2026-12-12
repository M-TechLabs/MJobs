"""Controlled, local-only Greenhouse adapter flow contract for MJ-REQ-224."""
import hashlib
import unittest

from playwright.sync_api import sync_playwright

from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.form_review_providers import normalize_application_route
from services.applications.upload_integrity import snapshot_bytes


class GreenhouseControlledFlow225Tests(unittest.TestCase):
    def test_supported_fixture_flow_and_unknown_question_review_gate(self):
        public_url = "https://boards.greenhouse.io/example/jobs/1234?gh_src=fixture"
        route = normalize_application_route("greenhouse", public_url)
        self.assertEqual(
            (route["provider"], route["tenant"], route["requisition"]),
            ("greenhouse", "example", "1234"),
        )
        adapter = GreenhouseApplicationAdapter()
        capabilities = adapter.capabilities()
        self.assertFalse(capabilities["submission"])
        self.assertFalse(capabilities.get("confirmation", False))

        unsupported_question = '''<!doctype html><form id="application">
          <label for="email">Email</label>
          <input id="email" name="email" type="email" required>
          <label for="question">Why are you interested?</label>
          <textarea id="question" name="question" required></textarea>
          <input id="resume" name="resume" type="file" required>
        </form>'''
        supported_form = '''<!doctype html><html><body><form id="application">
          <input id="candidate-name" name="name" aria-label="Name" required>
          <input id="resume-file" name="resume" aria-label="Resume" type="file" required>
          <input id="cover-letter-file" name="cover_letter" aria-label="Cover letter" type="file">
          <button type="submit">Submit application</button>
        </form><script>
          window.mjobsSubmissions = 0;
          document.querySelector('#application').addEventListener('submit', event => {
            event.preventDefault(); window.mjobsSubmissions++;
          });
        </script></body></html>'''
        resume = b"%PDF-1.4\nsynthetic resume\n"
        letter = b"%PDF-1.4\nsynthetic cover letter\n"
        resume_digest = hashlib.sha256(resume).hexdigest()
        letter_digest = hashlib.sha256(letter).hexdigest()
        snapshots = [
            snapshot_bytes(
                "resume", "fixture-resume", "resume.pdf", "application/pdf",
                resume, resume_digest,
            ),
            snapshot_bytes(
                "cover-letter", "fixture-letter", "letter.pdf", "application/pdf",
                letter, letter_digest,
            ),
        ]

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.route("http://127.0.0.1:8765/**", lambda request: request.fulfill(
                    status=200, content_type="text/html", body=unsupported_question,
                ))
                page.goto("http://127.0.0.1:8765/question-fixture")
                blocked = adapter.analyze_page(page)
                self.assertEqual(blocked["status"], "UNKNOWN")
                self.assertTrue(adapter.requires_human_review(blocked))
                self.assertEqual(adapter.validate_page(page, blocked), {
                    "status": "REVIEW_REQUIRED", "reason": "FORM_REQUIRES_HUMAN_REVIEW",
                })
                with self.assertRaisesRegex(
                        ValueError, "GREENHOUSE_FORM_REQUIRES_HUMAN_REVIEW"):
                    adapter.upload_mock_fixture_documents(page, blocked, snapshots)
                self.assertEqual(page.locator('input[type="file"]').evaluate_all(
                    "nodes => nodes.map(node => node.files.length)"), [0])

                page.route("http://127.0.0.1:8765/supported", lambda request: request.fulfill(
                    status=200, content_type="text/html", body=supported_form,
                ))
                page.goto("http://127.0.0.1:8765/supported")
                supported = adapter.analyze_page(page)
                self.assertEqual(
                    supported["status"], "PASS",
                    f"Greenhouse analyzer result: status={supported.get('status')!r}, "
                    f"reason={supported.get('reason')!r}, "
                    f"field_reasons={[field.get('review_reason') for field in supported.get('fields', [])]!r}",
                )
                self.assertEqual(adapter.validate_page(page, supported), {
                    "status": "REVIEW_REQUIRED", "reason": "FORM_FIELDS_INVALID",
                })
                page.get_by_label("Name", exact=True).fill("Synthetic Applicant")
                supported = adapter.analyze_page(page)
                self.assertEqual(adapter.validate_page(page, supported), {
                    "status": "PASS", "reason": None,
                })
                uploaded = adapter.upload_mock_fixture_documents(page, supported, snapshots)
                self.assertEqual(uploaded, [{
                    "kind": "resume", "document_id": "fixture-resume",
                    "size_bytes": len(resume), "sha256": resume_digest,
                }, {
                    "kind": "cover-letter", "document_id": "fixture-letter",
                    "size_bytes": len(letter), "sha256": letter_digest,
                }])
                self.assertEqual(page.locator('input[type="file"]').evaluate_all(
                    "nodes => nodes.map(node => Array.from(node.files).map(file => file.name))"),
                    [["resume.pdf"], ["letter.pdf"]])
                self.assertEqual(page.evaluate("window.mjobsSubmissions"), 0)
            finally:
                browser.close()
