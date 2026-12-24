import json
import unittest
from unittest.mock import patch

from services.applications.adapters.recruitee import RecruiteeApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from workers.operations import (
    OperationCancelled, OperationControlUnavailable, OperationTimedOut,
)


class RecruiteeApplicationAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = RecruiteeApplicationAdapter()

    def test_normalizes_tenant_job_route_and_discards_tracking_query(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "Recruitee",
            "url": "https://Example.recruitee.com/o/software-engineer?utm_source=fixture",
        }), {
            "provider": "recruitee",
            "tenant": "example",
            "requisition": "software-engineer",
            "url": "https://example.recruitee.com/o/software-engineer",
        })

    def test_rejects_untrusted_hosts_and_malformed_routes(self):
        invalid = (
            {"provider": "lever", "url": "https://example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "http://example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com.attacker.test/o/job"},
            {"provider": "recruitee", "url": "https://recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://a.b.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://user@example.recruitee.com/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com:8443/o/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job/extra"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job%2fother"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/jobs/job"},
            {"provider": "recruitee", "url": "https://example.recruitee.com/o/job#apply"},
        )
        for route in invalid:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))
        for url in (
                "https://stra\u00dfe.recruitee.com/o/job",
                "https://\u017ftrasse.recruitee.com/o/job"):
            with self.subTest(unicode_authority=url):
                self.assertIsNone(self.adapter.normalize_route({
                    "provider": "recruitee", "url": url,
                }))
                self.assertIsNone(normalize_application_route("recruitee", url))

    def test_rejects_conflicting_route_metadata(self):
        url = "https://example.recruitee.com/o/software-engineer"
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "recruitee", "url": url, "tenant": "another",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "recruitee", "url": url, "requisition": "different-job",
        }))

    def test_capabilities_advertise_only_owned_fixture_upload_not_public_interaction(self):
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

    def test_fixture_upload_rejects_non_fixture_pages_before_inspection(self):
        class PublicPage:
            url = "https://example.recruitee.com/o/software-engineer"

            def locator(self, _selector):
                raise AssertionError("public Recruitee page must not be inspected")

        with self.assertRaisesRegex(
                ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$"):
            self.adapter.upload_mock_fixture_documents(PublicPage(), None, None)
        with self.assertRaisesRegex(
                ValueError, "^RECRUITEE_OWNED_FIXTURE_REQUIRED$"):
            self.adapter.upload_mock_fixture_documents(None, None, None)

    def test_fixture_upload_rejects_stale_review_before_any_document_is_selected(self):
        class OwnedPage:
            url = "http://127.0.0.1:8766/ats/native/recruitee/B"

            def locator(self, _selector):
                raise AssertionError("stale review must not reach file controls")

        reviewed = {"status": "PASS", "fields": [{"tag": "input", "input_type": "file"}]}
        with patch.object(self.adapter, "analyze_page",
                          return_value={"status": "PASS", "fields": []}):
            with self.assertRaisesRegex(
                    ValueError, "^RECRUITEE_FORM_REQUIRES_HUMAN_REVIEW$"):
                self.adapter.upload_mock_fixture_documents(
                    OwnedPage(), reviewed, [], check=lambda: None,
                )

    def test_known_standard_contact_fields_pass_review_gate(self):
        analysis = {"status": "PASS", "fields": [
            {"tag": "input", "name": "first_name", "labels": ["First Name"],
             "sensitivity": "STANDARD", "ambiguous": False},
            {"tag": "input", "name": "email", "labels": ["Email address"],
             "sensitivity": "STANDARD", "ambiguous": False},
        ]}
        self.assertFalse(self.adapter.requires_human_review(analysis))

    def test_unknown_sensitive_ambiguous_and_challenge_fields_require_review(self):
        base = {"tag": "input", "sensitivity": "STANDARD", "ambiguous": False}
        for analysis in (
            {"status": "UNKNOWN", "fields": []},
            None,
            {"status": "PASS", "fields": [{**base, "name": "custom_q_42"}]},
            {"status": "PASS", "fields": [{**base, "name": "first_name", "sensitivity": "SENSITIVE"}]},
            {"status": "PASS", "fields": [{**base, "name": "email", "ambiguous": True}]},
            {"status": "PASS", "fields": [{**base, "name": "recaptcha_response"}]},
            {"status": "PASS", "fields": [{**base, "tag": "textarea", "name": "first_name"}]},
        ):
            with self.subTest(analysis=analysis):
                self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_normal_review_function_projects_recruitee_html_without_authorizing_actions(self):
        route = "https://example.recruitee.com/o/software-engineer"
        contact_html = """<form>
          <label for="first_name">First Name</label>
          <input id="first_name" name="first_name" value="SYNTHETIC_RECRUITEE_NAME">
          <label for="email">Email address</label>
          <input id="email" name="email" type="email" value="synthetic@example.invalid">
        </form>"""
        custom_html = """<form>
          <label for="question_1">What should we know about you?</label>
          <textarea id="question_1" name="question_1">SYNTHETIC_RECRUITEE_ANSWER</textarea>
        </form>"""
        challenged_html = """<form>
          <div class="cf-turnstile">SYNTHETIC_RECRUITEE_CHALLENGE</div>
          <label for="email">Email address</label>
          <input id="email" name="email" type="email">
        </form>"""

        # The public review entry point normalizes routes and analyzes supplied
        # markup locally; these guards make any accidental network use fail.
        with patch("socket.create_connection", side_effect=AssertionError("network forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network forbidden")):
            contact = analyze_application_form("recruitee", contact_html, route_url=route)
            wrong_provider = analyze_application_form("lever", contact_html, route_url=route)
            blocked_route = analyze_application_form(
                "recruitee", contact_html, route_url=route.replace("https://", "http://", 1),
            )
            custom = analyze_application_form("recruitee", custom_html, route_url=route)
            challenged = analyze_application_form("recruitee", challenged_html, route_url=route)

        self.assertEqual(contact["status"], "ANALYZED")
        self.assertIsNone(contact["reason"])
        self.assertEqual(
            [field["name"] for field in contact["fields"]], ["first_name", "email"],
        )
        self.assertTrue(all(field["review_reason"] is None for field in contact["fields"]))
        self.assertEqual(wrong_provider, {
            "status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": [],
        })
        self.assertEqual(blocked_route, {
            "status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": [],
        })
        self.assertEqual(custom["status"], "REVIEW_REQUIRED")
        self.assertEqual(custom["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
        self.assertEqual(custom["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertEqual(challenged, {
            "status": "REVIEW_REQUIRED", "reason": "CHALLENGE_PROTECTED", "fields": [],
        })
        serialized = json.dumps([contact, custom, challenged])
        for private_value in (
                "SYNTHETIC_RECRUITEE_NAME", "synthetic@example.invalid",
                "SYNTHETIC_RECRUITEE_ANSWER", "SYNTHETIC_RECRUITEE_CHALLENGE"):
            self.assertNotIn(private_value, serialized)
        self.assertNotIn("submission", contact)
        self.assertNotIn("confirmation", contact)

    @patch("services.applications.adapters.greenhouse.analyze_form_page")
    def test_page_analysis_uses_shared_value_free_analyzer(self, analyzer):
        analyzer.return_value = {"status": "UNKNOWN", "reason": "NO_FORM", "fields": []}
        class ChallengeLocator:
            def count(self):
                return 0
        class Page:
            def locator(self, selector):
                self.selector = selector
                return ChallengeLocator()
        page = Page()
        self.assertEqual(self.adapter.analyze_page(page), analyzer.return_value)
        analyzer.assert_called_once_with(page)

    @patch("services.applications.adapters.greenhouse.analyze_form_page")
    def test_challenge_widget_fails_closed_without_returning_page_data(self, analyzer):
        analyzer.return_value = {"status": "PASS", "fields": [{
            "tag": "input", "name": "email", "labels": ["Email"],
            "sensitivity": "STANDARD", "ambiguous": False,
        }]}
        class ChallengeLocator:
            def count(self):
                return 1
        class Page:
            def locator(self, selector):
                return ChallengeLocator()
        self.assertEqual(self.adapter.analyze_page(Page()), {
            "status": "UNKNOWN", "reason": "CHALLENGE_PRESENT", "fields": [],
        })


    @patch("services.applications.adapters.greenhouse.analyze_form_page")
    def test_challenge_probe_preserves_direct_operation_control_failures(self, analyzer):
        analyzer.return_value = {"status": "PASS", "fields": []}
        for error in (
            OperationCancelled("synthetic cancellation"),
            OperationTimedOut("synthetic timeout"),
            OperationControlUnavailable(),
        ):
            class FailingChallengeLocator:
                def count(self):
                    raise error

            class MockPage:
                def locator(self, selector):
                    return FailingChallengeLocator()

            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    self.adapter.analyze_page(MockPage(), check=lambda: None)
                self.assertIs(caught.exception, error)

    @patch("services.applications.adapters.greenhouse.analyze_form_page")
    def test_challenge_probe_returns_opaque_error_for_ordinary_failure(self, analyzer):
        analyzer.return_value = {"status": "PASS", "fields": []}
        class FailingChallengeLocator:
            def count(self):
                raise RuntimeError("PRIVATE_FORM_VALUE_MUST_NOT_LEAK")

        class MockPage:
            def locator(self, selector):
                return FailingChallengeLocator()

        self.assertEqual(
            self.adapter.analyze_page(MockPage(), check=lambda: None),
            {"status": "UNKNOWN", "reason": "CHALLENGE_CHECK_UNAVAILABLE", "fields": []},
        )

if __name__ == "__main__":
    unittest.main()
