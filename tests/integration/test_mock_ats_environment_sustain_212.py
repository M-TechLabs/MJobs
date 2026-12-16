"""Public local contracts for the fictional mock ATS environment.

The mock receipt below belongs only to ``fixtures.mock_server``. The MJobs API
is separately asserted to keep external submission disabled, and the
multipage progress API remains a review-only state transition.
"""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class MockAtsEnvironmentPublicFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mock-ats-211-")
        self.root = Path(self.temp.name)
        self.database = self.root / "mock-ats.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))

        # Setup discovers only the fictional fixture board and prepares a
        # local application; the feature oracle itself uses in-process clients.
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        job = next(row for row in self.store.jobs("fixture")
                   if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    @staticmethod
    def _multipart_files(include_cover=True):
        files = {
            "resume": ("fixture-resume.pdf", b"%PDF-1.7 synthetic resume", "application/pdf"),
        }
        if include_cover:
            files["cover"] = (
                "fixture-cover.pdf", b"%PDF-1.7 synthetic cover letter", "application/pdf",
            )
        return files

    @staticmethod
    def _required_form_data():
        return {
            "name": "Alex Fixture",
            "email": "alex@example.test",
            "country": "United States",
            "remote": "yes",
            "reviewed": "on",
        }

    def test_simple_form_requires_both_uploads_and_mock_receipt_is_review_gated(self):
        with TestClient(create_mock_app()) as client:
            page = client.get("/ats/apply/B")
            self.assertEqual(page.status_code, 200, page.text)
            html = page.text
            self.assertIn('enctype="multipart/form-data"', html)
            self.assertIn('name="resume" type="file"', html)
            self.assertIn('name="cover" type="file"', html)
            self.assertIn('name="country"', html)  # select control
            self.assertIn('type="radio" name="remote"', html)
            self.assertIn('type="checkbox" required>Documents reviewed', html)

            questions = client.get("/ats/questions/B")
            self.assertEqual(questions.status_code, 200, questions.text)
            question_ids = {question["id"] for question in questions.json()["questions"]}
            self.assertIn("fixture_question", question_ids)  # custom question

            # A missing cover file is rejected at the public review endpoint;
            # it does not create a mock receipt or pass the review gate.
            incomplete = client.post(
                "/ats/review/B",
                data=self._required_form_data(),
                files=self._multipart_files(include_cover=False),
            )
            self.assertEqual(incomplete.status_code, 422, incomplete.text)
            application_id = "fixture-application-211-simple"
            self.assertEqual(
                client.get(f"/ats/receipts/{application_id}").json(),
                {"status": "not_found"},
            )

            reviewed = client.post(
                "/ats/review/B",
                data=self._required_form_data(),
                files=self._multipart_files(),
            )
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            self.assertIn("Documents validated", reviewed.text)
            self.assertIn("/ats/submit/B", reviewed.text)
            self.assertEqual(
                client.get(f"/ats/receipts/{application_id}").json(),
                {"status": "not_found"},
                "review must not create a receipt before the explicit mock submit step",
            )

            rejected = client.post("/ats/submit/B", data={
                "application_id": application_id,
                "answer": "unapproved answer",
                "confirmed": "on",
            })
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(
                client.get(f"/ats/receipts/{application_id}").json(),
                {"status": "not_found"},
            )

            confirmation = client.post("/ats/submit/B", data={
                "application_id": application_id,
                "answer": "Controlled fictional test application.",
                "confirmed": "on",
            })
            self.assertEqual(confirmation.status_code, 200, confirmation.text)
            expected_reference = "MOCK-" + application_id[:16]
            self.assertIn(f'data-confirmation="{expected_reference}"', confirmation.text)
            self.assertIn("Application received.", confirmation.text)
            receipt = client.get(f"/ats/receipts/{application_id}")
            self.assertEqual(receipt.status_code, 200, receipt.text)
            self.assertEqual(receipt.json()["application_id"], application_id)
            self.assertEqual(receipt.json()["requisition"], "B")
            self.assertEqual(receipt.json()["submission_count"], 1)
            self.assertEqual(receipt.json()["reference_number"], expected_reference)
            self.assertEqual(client.get("/_test/request-counts").json(), {
                "review": 2, "submit": 2,
            })

    def test_conditional_question_blocks_review_until_answered(self):
        with TestClient(create_mock_app()) as client:
            page = client.get("/ats/apply/A?dynamic=known")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn('id="conditional-field" hidden', page.text)
            self.assertIn('name="region" data-mjobs-dynamic-field', page.text)

            questions = client.get("/ats/questions/A").json()["questions"]
            region = next(question for question in questions if question["id"] == "region")
            self.assertEqual(region["condition"], {
                "question_id": "country", "equals": "United States",
            })
            self.assertEqual(region["tag"], "select")

            application_id = "fixture-application-211-conditional"
            missing = client.post(
                "/ats/review/A?dynamic=known",
                data=self._required_form_data(),
                files=self._multipart_files(),
            )
            self.assertEqual(missing.status_code, 422, missing.text)
            self.assertIn("Dependent field validation failed", missing.text)
            self.assertEqual(
                client.get(f"/ats/receipts/{application_id}").json(),
                {"status": "not_found"},
            )

            answered = client.post(
                "/ats/review/A?dynamic=known",
                data={**self._required_form_data(), "region": "Oklahoma"},
                files=self._multipart_files(),
            )
            self.assertEqual(answered.status_code, 200, answered.text)
            self.assertIn("Review mock application", answered.text)
            self.assertEqual(client.get("/_test/request-counts").json(), {
                "review": 2, "submit": 0,
            }, "conditional answer may reach review but must not submit automatically")

    def test_literal_multipage_progress_is_durable_and_never_submits(self):
        path = f"/profiles/fixture/applications/{self.application_id}/multipage-state"
        progress = {
            "identity": {"full_name": "Synthetic Applicant"},
            "experience": {"question_answer": "Fictional response"},
        }

        with TestClient(create_app(
                self.store, "http://127.0.0.1:1", self.root,
                operation_mode="FIXTURE")) as client:
            settings = client.get("/settings")
            self.assertEqual(settings.status_code, 200, settings.text)
            self.assertIs(settings.json()["external_submission_enabled"], False)

            saved = client.post(path, json={
                "request_id": "identity-page-save",
                "action": "SAVE_PROGRESS",
                "expected_version": 0,
                "page_id": "identity",
                "page_order": ["identity", "experience"],
                "progress": {"identity": progress["identity"]},
            })
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["current_page_id"], "identity")

            advanced = client.post(path, json={
                "request_id": "advance-to-experience",
                "action": "NEXT",
                "expected_version": 1,
                "page_id": "identity",
                "next_page_id": "experience",
                "progress": {"identity": progress["identity"]},
            })
            self.assertEqual(advanced.status_code, 200, advanced.text)
            self.assertEqual(advanced.json()["current_page_id"], "experience")

            returned = client.post(path, json={
                "request_id": "return-to-identity",
                "action": "PREVIOUS",
                "expected_version": 2,
                "page_id": "experience",
                "previous_page_id": "identity",
                "progress": {"identity": progress["identity"]},
            })
            self.assertEqual(returned.status_code, 200, returned.text)
            self.assertEqual(returned.json()["current_page_id"], "identity")

            # Non-current answers are fenced before persistence (c7554cb4a, #133 / MJ-REQ-132).
            cross_page = client.post(path, json={
                "request_id": "advance-with-non-current-answers",
                "action": "NEXT",
                "expected_version": 3,
                "page_id": "identity",
                "next_page_id": "experience",
                "progress": progress,
            })
            self.assertEqual(cross_page.status_code, 422, cross_page.text)
            self.assertEqual(cross_page.json()["detail"]["code"], "INVALID_PROGRESS")
            unchanged = client.get(path)
            self.assertEqual(unchanged.json()["version"], 3)
            self.assertEqual(unchanged.json()["current_page_id"], "identity")

            advanced_again = client.post(path, json={
                "request_id": "advance-to-experience-again",
                "action": "NEXT",
                "expected_version": 3,
                "page_id": "identity",
                "next_page_id": "experience",
                "progress": {"identity": progress["identity"]},
            })
            self.assertEqual(advanced_again.status_code, 200, advanced_again.text)
            self.assertEqual(advanced_again.json()["current_page_id"], "experience")

            reviewed = client.post(path, json={
                "request_id": "review-multipage-progress",
                "action": "REVIEW",
                "expected_version": 4,
                "page_id": "experience",
                "progress": progress,
            })
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            self.assertEqual(reviewed.json()["status"], "REVIEW")
            self.assertEqual(reviewed.json()["current_page_id"], "review")
            self.assertNotIn("submit", reviewed.json())

        application = self.store.application(self.application_id)
        self.assertEqual(application["state"], "PREPARED")
        self.assertIsNone(application["confirmation"])

        self.store.engine.dispose()
        reopened = Store(f"sqlite:///{self.database.as_posix()}")
        try:
            reopened.migrate()
            reopened.bind_workspace_mode("FIXTURE")
            with TestClient(create_app(
                    reopened, "http://127.0.0.1:1", self.root,
                    operation_mode="FIXTURE")) as client:
                readback = client.get(path)
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["current_page_id"], "review")
                self.assertEqual(readback.json()["status"], "REVIEW")
                self.assertEqual(readback.json()["progress"], progress)
                self.assertEqual(readback.json()["version"], 5)
            self.assertEqual(reopened.application(self.application_id)["state"], "PREPARED")
            self.assertIsNone(reopened.application(self.application_id)["confirmation"])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
