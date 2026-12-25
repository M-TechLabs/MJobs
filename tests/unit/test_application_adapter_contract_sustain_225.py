"""Offline synthetic contracts for every registered review-first ATS adapter."""
import json
import unittest
from unittest.mock import patch

from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import capabilities, get_provider, providers
from services.applications.mock_adapter import _receipt


ROUTES = {
    "ashby": "https://jobs.ashbyhq.com/example/engineering-123",
    "bamboohr": "https://acme.bamboohr.com/careers/12345",
    "breezy": "https://acme.breezy.hr/p/123e4567-e89b-12d3-a456-426614174000-software-engineer",
    "dayforce": "https://us.dayforcehcm.com/CandidatePortal/en-US/acme",
    "generic_html": "https://careers.example/jobs/42",
    "greenhouse": "https://job-boards.greenhouse.io/example/jobs/1234",
    "icims": "https://careers-example.icims.com/jobs/6534/hr-it--project-manager/job",
    "jobvite": "https://jobs.jobvite.com/example/job/oJxQhfwh",
    "lever": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000",
    "oracle_taleo": "https://acme.taleo.net/careersection/ex/jobdetail.ftl?job=12345",
    "recruitee": "https://example.recruitee.com/o/software-engineer",
    "smartrecruiters": "https://jobs.smartrecruiters.com/acmesoft/743999123456789-Engineer",
    "successfactors": "https://career4.successfactors.com/career?company=Acme&career_job_req_id=12345",
    "teamtailor": "https://acme.teamtailor.com/jobs/Senior-Engineer",
    "workable": "https://apply.workable.com/ExampleCo/j/ABC123DEF/",
    "workday": "https://example.wd5.myworkdayjobs.com/en-US/Careers/job/Engineer_R123",
}
EXPECTED_PROVIDERS = frozenset(ROUTES)
MOCK_UPLOAD_PROVIDERS = frozenset({
    "ashby", "breezy", "greenhouse", "lever", "recruitee", "smartrecruiters", "workable",
})
FIELDS_HTML = """
<form>
  <label for="full-name">Full name</label>
  <input id="full-name" name="full_name" type="text" required value="PRIVATE_NAME">
  <label for="email">Email address</label>
  <input id="email" name="email" type="email" required value="PRIVATE_EMAIL">
  <label for="resume">Resume</label>
  <input id="resume" name="resume" type="file">
  <label for="cover">Cover letter</label>
  <input id="cover" name="cover_letter" type="file">
  <label for="remote">Remote preference</label>
  <input id="remote" name="remote" type="radio" value="yes">
  <label for="terms">Confirm documents reviewed</label>
  <input id="terms" name="reviewed" type="checkbox">
  <label for="custom">What should we know about you?</label>
  <textarea id="custom" name="custom_q">PRIVATE_ANSWER</textarea>
  <label for="country">Country</label>
  <select id="country" name="country" data-workday-conditional="false"
          data-workday-repeatable="false">
    <option value="PRIVATE_OPTION">United States</option>
  </select>
  <label for="region">Region</label>
  <select id="region" name="region" data-workday-conditional="true"
          data-workday-conditional-on="country" data-workday-repeatable="false">
    <option>Texas</option>
  </select>
</form>
"""
AUTH_CHALLENGE_HTML = """
<form>
  <div class="cf-turnstile">PRIVATE_CHALLENGE</div>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" value="PRIVATE_PASSWORD">
</form>
"""


class ApplicationAdapterContractTests(unittest.TestCase):
    def test_registry_routes_capabilities_and_review_gates_cover_every_adapter_offline(self):
        self.assertEqual(frozenset(providers()), EXPECTED_PROVIDERS)
        self.assertEqual(len(providers()), len(EXPECTED_PROVIDERS))

        # No adapter route check is allowed to resolve or contact its example host.
        with patch("socket.create_connection", side_effect=AssertionError("network is forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network is forbidden")):
            for provider in providers():
                with self.subTest(provider=provider):
                    adapter = get_provider(provider)
                    self.assertIsNotNone(adapter)
                    normalized = normalize_application_route(provider, ROUTES[provider])
                    self.assertIsNotNone(normalized)
                    self.assertEqual(normalized["provider"], provider)
                    self.assertTrue(normalized["url"].startswith("https://"))

                    # Provider mismatch and insecure route schemes fail closed.
                    other = next(name for name in providers() if name != provider)
                    self.assertIsNone(normalize_application_route(other, ROUTES[provider]))
                    self.assertIsNone(normalize_application_route(
                        provider, ROUTES[provider].replace("https://", "http://", 1)))
                    self.assertEqual(analyze_application_form(
                        provider, FIELDS_HTML, route_url="http://invalid.example/apply"), {
                            "status": "REVIEW_REQUIRED", "reason": "ROUTE_UNSUPPORTED", "fields": [],
                        })

                    declared = capabilities(provider)
                    self.assertIsInstance(declared, dict)
                    self.assertTrue(declared["route_normalization"])
                    self.assertFalse(declared["submission"])
                    self.assertFalse(declared["live_form_interaction"])
                    self.assertFalse(declared["document_upload"])
                    self.assertEqual(declared.get("mock_fixture_upload", False),
                                     provider in MOCK_UPLOAD_PROVIDERS)
                    self.assertTrue(
                        declared.get("human_review_for_uncertainty", False)
                        or declared.get("human_review_for_unknown_fields", False))

                    review = getattr(adapter, "requires_human_review", None)
                    if callable(review):
                        self.assertTrue(review({"status": "UNKNOWN", "fields": []}))
                        self.assertTrue(review(None))

    def test_synthetic_field_upload_and_question_metadata_is_deterministic_and_review_gated(self):
        with patch("socket.create_connection", side_effect=AssertionError("network is forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network is forbidden")):
            for provider in providers():
                with self.subTest(provider=provider):
                    first = analyze_application_form(
                        provider, FIELDS_HTML, route_url=ROUTES[provider])
                    second = analyze_application_form(
                        provider, FIELDS_HTML, route_url=ROUTES[provider])
                    self.assertEqual(first, second, "synthetic analysis must be deterministic")
                    self.assertIn(first["status"], {"ANALYZED", "REVIEW_REQUIRED"})
                    self.assertIsInstance(first["fields"], list)
                    serialized = json.dumps(first)
                    for private_value in (
                            "PRIVATE_NAME", "PRIVATE_EMAIL", "PRIVATE_ANSWER", "PRIVATE_OPTION"):
                        self.assertNotIn(private_value, serialized)

                    # Every returned field is an allowlisted, value-free map;
                    # unsupported providers may correctly expose no fields.
                    for field in first["fields"]:
                        self.assertLessEqual(set(field), {
                            "id", "name", "type", "required", "review_reason",
                        })
                    if provider == "greenhouse":
                        mapped = {field["name"]: field for field in first["fields"]}
                        self.assertEqual(mapped["email"]["type"], "email")
                        self.assertEqual(mapped["resume"]["type"], "file")
                        self.assertEqual(mapped["cover_letter"]["type"], "file")

                    # Custom and conditional controls never authorize fill or
                    # upload. Adapters with a review predicate must reject the
                    # projected report; others must already report REVIEW_REQUIRED.
                    adapter = get_provider(provider)
                    review = getattr(adapter, "requires_human_review", None)
                    if callable(review):
                        self.assertTrue(review(first))
                    else:
                        self.assertEqual(first["status"], "REVIEW_REQUIRED")

    def test_auth_captcha_and_malformed_questions_pause_every_provider(self):
        malformed = "<form><input"
        with patch("socket.create_connection", side_effect=AssertionError("network is forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network is forbidden")):
            for provider in providers():
                with self.subTest(provider=provider):
                    for markup in (AUTH_CHALLENGE_HTML, malformed):
                        first = analyze_application_form(
                            provider, markup, route_url=ROUTES[provider])
                        second = analyze_application_form(
                            provider, markup, route_url=ROUTES[provider])
                        self.assertEqual(first, second)
                        if provider == "generic_html":
                            # PR #1544 (issue #123, MJ-REQ-122.A10): the metadata-only
                            # analyzer pins each markup to one exact outcome. Challenge
                            # markup pauses for review; markup it cannot prove fails closed.
                            if markup is AUTH_CHALLENGE_HTML:
                                self.assertEqual(first["status"], "REVIEW_REQUIRED")
                                self.assertEqual(first["reason"], "FORM_REQUIRES_HUMAN_REVIEW")
                            else:
                                self.assertEqual(first["status"], "UNKNOWN")
                                self.assertEqual(first["reason"], "FORM_STRUCTURE_UNSUPPORTED")
                                self.assertEqual(first["fields"], [])
                            for field in first["fields"]:
                                self.assertTrue(field["review_reason"])
                                self.assertNotIn("value", field)
                        else:
                            self.assertEqual(first["status"], "REVIEW_REQUIRED")
                        serialized = json.dumps(first)
                        self.assertNotIn("PRIVATE_CHALLENGE", serialized)
                        self.assertNotIn("PRIVATE_PASSWORD", serialized)

    def test_mock_receipt_confirmation_is_checked_using_only_a_synthetic_client(self):
        application_id = "synthetic-adapter-contract-225"
        requisition = "FIXTURE-REQ-225"
        origin = "https://mock.invalid"
        confirmation_url = f"{origin}/ats/submit/{requisition}"
        confirmation_text = (
            "Thank you for applying. Application received. "
            "Application reference: MOCK-RECEIPT-225"
        )
        receipt = {
            "application_id": application_id,
            "requisition": requisition,
            "receipt": "MOCK-RECEIPT-225",
            "reference_number": "MOCK-RECEIPT-225",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "confirmation_url": confirmation_url,
            "confirmation_text": confirmation_text,
            "submission_count": 1,
        }

        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def json(self):
                return self.payload

        class FakeMockClient:
            def __init__(self, payload):
                self.origin = origin
                self.payload = payload
                self.calls = []

            def get(self, url):
                self.calls.append(url)
                return FakeResponse(self.payload)

            def allowed(self, url):
                return url.startswith(self.origin + "/ats/")

            def check(self):
                raise AssertionError("synthetic receipt read must not need network checks")

        application = {"id": application_id}
        client = FakeMockClient(receipt)
        with patch("socket.create_connection", side_effect=AssertionError("network is forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network is forbidden")):
            confirmed = _receipt(
                client, application, requisition,
                observed_url=confirmation_url,
                observed_text=confirmation_text,
                observed_reference="MOCK-RECEIPT-225",
            )
            self.assertEqual(confirmed, receipt)
            self.assertEqual(client.calls, [f"{origin}/ats/receipts/{application_id}"])

            forged_variants = (
                {**receipt, "application_id": "other-application"},
                {**receipt, "requisition": "OTHER-REQ"},
                {**receipt, "receipt": "LIVE-RECEIPT-225"},
                {**receipt, "reference_number": "OTHER-REFERENCE"},
                {**receipt, "confirmation_url": "https://external.example/submit"},
                {**receipt, "timestamp": "malformed timestamp"},
            )
            for altered in forged_variants:
                with self.subTest(altered=altered):
                    self.assertIsNone(_receipt(
                        FakeMockClient(altered), application, requisition))


if __name__ == "__main__":
    unittest.main()
