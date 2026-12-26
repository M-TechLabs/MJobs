"""Controlled mock-ATS integration coverage for reviewed answer slot binding."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import httpx

from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.answers.review import assess_answer_review
from services.applications import mock_adapter
from services.applications.errors import ApplicationValidationError
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import latest_preflight
from services.discovery.pipeline import discover, MockClient
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    fixture_approvals,
)
from tests.integration.test_spine import PROFILE


class MockAnswerBindingFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-mock-answer-bindings-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile_with_exact_country_marked_ordinary(self.store, PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def prepared(self, origin, profile=None):
        if profile is not None:
            profile_with_exact_country_marked_ordinary(self.store, profile)
        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        application_id = prepare(self.store, job["id"], "fixture", self.root)
        return application_id

    @staticmethod
    def reviewed_answers():
        return [
            {"id": "ui-country-answer-1", "question": "Country", "text": "United States",
             "source": "User-reviewed fixture", "verified": True,
             "user_approved": True, "confidence": 95},
            {"id": "ui-remote-answer-2", "question": "Phone", "text": "2025550123",
             "source": "User-reviewed fixture", "verified": True,
             "user_approved": True, "confidence": 95},
            {"id": "ui-fixture-answer-3", "question": "Email",
             "text": "alex@example.test",
             "source": "User-reviewed fixture", "verified": True,
             "user_approved": True, "confidence": 95},
        ]

    def assert_review_before_browser(self, origin, profile):
        app_id = self.prepared(origin, profile)
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            result = apply_mock(self.store, app_id, origin, self.root)
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        browser.assert_not_called()
        self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                         {"status": "not_found"})
        self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})
        report = latest_preflight(self.store, app_id)
        self.assertNotIn("answer text", json.dumps(report).casefold())
        self.assert_all_held(report)
        return app_id, report

    def assert_all_held(self, report):
        self.assertEqual(report["result"], "UNKNOWN")
        self.assertEqual(report["reason"], "ANSWER_REVIEW_UNKNOWN_QUESTION")
        expected = {"name": "Name", "email": "Email", "country": "Country",
                    "remote": "Phone", "fixture_question": "Email"}
        self.assertCountEqual([(row["question_id"], row["question"])
                               for row in report["missing"]], expected.items())
        self.assertCountEqual([row["question_id"] for row in report["answer_review"]], expected)
        for row in report["answer_review"]:
            self.assertTrue(row["review_required"])
            self.assertEqual(row["reason"], "UNKNOWN_QUESTION")

    def test_dry_run_uses_only_current_confirmations_despite_saved_random_ids(self):
        profile = dict(PROFILE, answers=self.reviewed_answers())
        with fixture_server() as origin:
            app_id, _ = self.assert_review_before_browser(origin, profile)
            approvals = fixture_approvals(self.store, app_id, origin, values={
                "name": "One Use Fixture", "email": "once-only@example.test",
            })
            result = apply_mock(self.store, app_id, origin, self.root, owner_approval=approvals)
            receipt = httpx.get(origin + "/ats/receipts/" + app_id).json()
            counts = httpx.get(origin + "/_test/request-counts").json()

        self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
        self.assertIsNone(result["confirmation"])
        self.assertEqual(receipt, {"status": "not_found"})
        self.assertEqual(counts, {"review": 1, "submit": 0})
        self.assertEqual(self.store.profile("fixture")["answers"], profile["answers"])
        report = latest_preflight(self.store, app_id)
        mapped = {row["question_id"]: row["answer_ids"] for row in report["mappings"]}
        self.assertEqual(mapped["country"], ["country"])
        self.assertEqual(mapped["remote"], ["remote"])
        self.assertEqual(mapped["fixture_question"], ["fixture_question"])
        self.assertNotIn("alex@example.test", json.dumps(report))
        self.assertNotIn("once-only@example.test", json.dumps(report))
        for saved in profile["answers"]:
            self.assertNotIn(saved["id"], json.dumps(report))

    def test_unapproved_sponsorship_added_after_validation_never_reaches_review(self):
        original = mock_adapter._prepared_identity_matches

        def append_unapproved_field(page, answer, controls):
            matched = original(page, answer, controls)
            page.evaluate("""() => document.querySelector("form").addEventListener(
                "formdata", event => event.formData.append("sponsorship", "not-approved"))""")
            return matched

        with fixture_server() as origin:
            app_id, _ = self.assert_review_before_browser(origin, None)
            approvals = fixture_approvals(self.store, app_id, origin)
            with patch.object(mock_adapter, "_prepared_identity_matches", append_unapproved_field):
                with self.assertRaisesRegex(ApplicationValidationError, "payload validation failed"):
                    apply_mock(self.store, app_id, origin, self.root, owner_approval=approvals)
            self.assertEqual(self.store.application(app_id)["state"], "REVIEW_REQUIRED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            self.assertNotIn("not-approved", json.dumps(latest_preflight(self.store, app_id)))

    def test_late_changed_confirmation_answer_never_reaches_submit(self):
        original = mock_adapter._visible_form_controls

        def change_confirmation(page):
            controls = original(page)
            if "/ats/review/" in page.url:
                page.evaluate("""() => document.querySelector("form").addEventListener(
                    "formdata", event => event.formData.set("answer", "unapproved@example.test"))""")
            return controls

        with fixture_server() as origin:
            app_id, _ = self.assert_review_before_browser(origin, None)
            approvals = fixture_approvals(self.store, app_id, origin, submit=True)
            with patch.object(mock_adapter, "_visible_form_controls", change_confirmation):
                with self.assertRaisesRegex(ApplicationValidationError, "payload validation failed"):
                    apply_mock(self.store, app_id, origin, self.root, submit=True,
                               owner_approval=approvals)
            self.assertEqual(self.store.application(app_id)["state"], "SUBMISSION_UNCONFIRMED")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 1, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            self.assertNotIn("unapproved@example.test", json.dumps(latest_preflight(self.store, app_id)))

    def test_ambiguous_duplicate_question_binding_stops_before_browser(self):
        answers = [*PROFILE["answers"],
                   {**self.reviewed_answers()[0],
                    "id": "ui-country-answer-duplicate", "text": "Canada"}]
        with fixture_server() as origin:
            _, report = self.assert_review_before_browser(origin, dict(PROFILE, answers=answers))
        self.assertEqual(report["result"], "UNKNOWN")
        conflict = assess_answer_review("Country", answers)
        self.assertEqual(conflict["reason"], "CONFLICTING_ANSWERS")
        self.assertEqual(conflict["matches"], [])
        self.assertNotIn("Canada", json.dumps(report))

    def test_unapproved_exact_question_binding_stops_before_browser(self):
        answers = [row for row in PROFILE["answers"] if row["id"] != "remote"]
        answers.append({**self.reviewed_answers()[1], "user_approved": False})
        with fixture_server() as origin:
            _, report = self.assert_review_before_browser(origin, dict(PROFILE, answers=answers))
        self.assertFalse(answers[-1]["user_approved"])
        self.assertIn("remote", {row["question_id"] for row in report["missing"]})
        self.assertNotIn("2025550123", json.dumps(report))

    def test_edit_invalidated_question_answer_does_not_bind(self):
        edited = [
            {**PROFILE["answers"][0], "question": "Country",
             "text": "Changed after approval"},
            *PROFILE["answers"][1:],
        ]
        with fixture_server() as origin:
            app_id = self.prepared(origin, dict(PROFILE, answers=edited))
            saved = self.store.profile("fixture")
            self.assertFalse(saved["answers"][0]["verified"])
            with patch("services.applications.mock_adapter.sync_playwright") as browser:
                result = apply_mock(self.store, app_id, origin, self.root)
            report = latest_preflight(self.store, app_id)
            browser.assert_not_called()
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assert_all_held(report)
        self.assertNotIn("Changed after approval", json.dumps(report))

    def test_wrong_question_on_legacy_slot_id_does_not_fall_back_to_id(self):
        wrong_question = [
            {**PROFILE["answers"][0], "question": "What is your preferred shift?"},
            *PROFILE["answers"][1:],
        ]
        with fixture_server() as origin:
            profile_with_exact_country_marked_ordinary(
                self.store, dict(PROFILE, answers=wrong_question))
            reviewed = self.store.profile("fixture")
            reviewed["answers"][0]["verified"] = True
            reviewed["answers"][0]["user_approved"] = True
            self.store.save_profile(reviewed)
            _, report = self.assert_review_before_browser(origin, None)
        self.assertNotIn("United States", json.dumps(report))

    def test_optional_sensitive_question_never_binds_even_when_saved_answer_exists(self):
        sensitive_text = "SYNTHETIC_LEGAL_ANSWER_MUST_NOT_LEAK"
        profile = dict(PROFILE, answers=[*PROFILE["answers"], {
            "id": "ui-legal-answer", "question": "Are you eligible to work?",
            "text": sensitive_text, "source": "User-reviewed fixture",
            "verified": True, "user_approved": True, "confidence": 100,
        }])
        with fixture_server() as origin:
            app_id = self.prepared(origin, profile)
            original_get = MockClient.get

            def add_optional_sensitive_question(client, url):
                response = original_get(client, url)
                if "/ats/questions/" not in url:
                    return response
                questionnaire = response.json()
                questionnaire["questions"].append({
                    "id": "legal-optional", "label": "Are you eligible to work?",
                    "required": False,
                    "requirements": {"answer_ids": ["ui-legal-answer"]},
                })
                return httpx.Response(response.status_code, json=questionnaire,
                                      request=response.request)

            with patch.object(MockClient, "get", add_optional_sensitive_question), \
                    patch("services.applications.mock_adapter.sync_playwright") as browser:
                held = apply_mock(self.store, app_id, origin, self.root)
                self.assertEqual(held["state"], "REVIEW_REQUIRED")
                self.assert_all_held(latest_preflight(self.store, app_id))
                approvals = fixture_approvals(self.store, app_id, origin)
                result = apply_mock(self.store, app_id, origin, self.root, owner_approval=approvals)
            receipt = httpx.get(origin + "/ats/receipts/" + app_id).json()
            counts = httpx.get(origin + "/_test/request-counts").json()
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        browser.assert_not_called()
        report = latest_preflight(self.store, app_id)
        self.assertEqual(report["result"], "UNKNOWN")
        self.assertEqual(report["reason"], "FORM_ANALYSIS_REQUIRES_REVIEW")
        self.assertNotIn(sensitive_text, json.dumps(report))
        self.assertEqual(receipt, {"status": "not_found"})
        self.assertEqual(counts, {"review": 0, "submit": 0})

    def test_malformed_known_slot_question_label_fails_closed_before_browser(self):
        with fixture_server() as origin:
            app_id = self.prepared(origin, dict(PROFILE, answers=self.reviewed_answers()))
            original_get = MockClient.get

            def remove_country_label(client, url):
                response = original_get(client, url)
                if "/ats/questions/" not in url:
                    return response
                questionnaire = response.json()
                next(question for question in questionnaire["questions"]
                     if question["id"] == "country")["label"] = None
                return httpx.Response(response.status_code, json=questionnaire,
                                      request=response.request)

            with patch.object(MockClient, "get", remove_country_label), \
                    patch("services.applications.mock_adapter.sync_playwright") as browser:
                result = apply_mock(self.store, app_id, origin, self.root)
            receipt = httpx.get(origin + "/ats/receipts/" + app_id).json()
            counts = httpx.get(origin + "/_test/request-counts").json()

        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        browser.assert_not_called()
        report = latest_preflight(self.store, app_id)
        self.assertEqual(report["result"], "UNKNOWN")
        self.assertEqual(receipt, {"status": "not_found"})
        self.assertEqual(counts, {"review": 0, "submit": 0})


if __name__ == "__main__":
    unittest.main()
