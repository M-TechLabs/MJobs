"""Answer-review resume admission always requires review, never automatic reuse."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.preflight import latest_preflight, persist_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
import pytest

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


QUESTION_ID = "manual-azure-review"
QUESTION = "How many years of experience do you have with Azure?"
ANSWER = {
    "id": "approved-azure-answer",
    "question": QUESTION,
    "text": "I managed synthetic Azure subscriptions.",
    "source": "User reviewed application answer",
    "confidence": 100,
    "verified": True,
    "user_approved": True,
}
FORM_FINGERPRINT = "a" * 64


class ApplicationAnswerResumeApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-answer-resume-api-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'resume.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["answers"] = [*profile.get("answers", []), ANSWER]
        self.store.save_profile(profile)
        other = deepcopy(PROFILE)
        other.update(id="other-profile", email="other@example.invalid", answers=[])
        self.store.save_profile(other)
        self.fixture_context = fixture_server()
        self.origin = self.fixture_context.__enter__()
        discover(self.store, self.origin, "fixture")
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        application = self.store.application(self.application_id)
        persist_preflight(self.store, self.application_id, {
            "result": "FAIL",
            "reason": "UNRESOLVED_REQUIRED_QUESTIONS",
            "observed_at": "2026-10-29T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "B",
            "metadata_fingerprint": FORM_FINGERPRINT,
            "mappings": [],
            "missing": [{"question_id": QUESTION_ID, "question": QUESTION}],
        })
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.base = (
            f"/profiles/fixture/applications/{self.application_id}"
            f"/answer-review-resumes"
        )

    def tearDown(self):
        self.client.close()
        self.fixture_context.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def review(self):
        response = self.client.get(self.base + f"/questions/{QUESTION_ID}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def payload(self, request_id="resume-1", **changes):
        review = self.review()
        return {
            "request_id": request_id,
            "question_id": QUESTION_ID,
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"],
            "answer_id": ANSWER["id"],
            "expected_profile_version": review["profile_version"],
            **changes,
        }

    def apply_mock_operation_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.operations).where(
                m.operations.c.kind == "APPLY_MOCK",
            )).scalar_one()

    def test_scoped_review_readback_is_advisory_and_writes_nothing(self):
        before = self.store.application(self.application_id)
        review = self.review()
        self.assertEqual(review["profile_id"], "fixture")
        self.assertEqual(review["application_id"], self.application_id)
        self.assertEqual(review["form_fingerprint"], FORM_FINGERPRINT)
        self.assertEqual(review["question"]["question_id"], QUESTION_ID)
        self.assertRegex(review["question"]["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertEqual(review["answer_bank"][-1]["id"], ANSWER["id"])
        self.assertEqual(self.store.application(self.application_id), before)
        self.assertEqual(self.apply_mock_operation_count(), 0)

    def test_valid_saved_answer_resume_is_always_review_required(self):
        before = self.store.application(self.application_id)
        admitted = self.client.post(self.base, json=self.payload())
        self.assertEqual(admitted.status_code, 409, admitted.text)
        self.assertEqual(admitted.json()["detail"]["code"],
                         "APPLICATION_ANSWER_REVIEW_REQUIRED")
        self.assertEqual(self.apply_mock_operation_count(), 0)
        self.assertEqual(self.store.application(self.application_id), before)
        # Retrying the same explicit request still never auto-reuses the answer.
        retried = self.client.post(self.base, json=self.payload())
        self.assertEqual(retried.status_code, 409, retried.text)
        self.assertEqual(retried.json()["detail"]["code"],
                         "APPLICATION_ANSWER_REVIEW_REQUIRED")

    def test_stale_unknown_cross_scope_and_unapproved_inputs_never_admit(self):
        valid = self.payload()
        changes = [
            {"question_fingerprint": "b" * 64},
            {"form_fingerprint": "b" * 64},
            {"answer_id": "other-answer"},
            {"expected_profile_version": "b" * 64},
        ]
        for index, change in enumerate(changes):
            with self.subTest(change=change):
                response = self.client.post(self.base, json={
                    **valid, "request_id": f"rejected-{index}", **change,
                })
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.apply_mock_operation_count(), 0)

        foreign = self.client.post(self.base.replace("/fixture/", "/other-profile/"), json=valid)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(self.apply_mock_operation_count(), 0)

        other_job = next(row for row in self.store.jobs("fixture")
                         if row["requisition"] != "B")
        other_application_id = prepare(
            self.store, other_job["id"], "fixture", self.root,
        )
        other_application = self.store.application(other_application_id)
        persist_preflight(self.store, other_application_id, {
            "result": "FAIL", "reason": "UNRESOLVED_REQUIRED_QUESTIONS",
            "observed_at": "2026-10-29T00:00:30Z",
            "profile_version": other_application["profile_version"],
            "document_version": other_application["document_version"],
            "route_id": other_application["route_id"],
            "metadata_fingerprint": FORM_FINGERPRINT,
            "mappings": [],
            "missing": [{"question_id": QUESTION_ID, "question": QUESTION}],
        })
        cross_application = self.client.post(
            f"/profiles/fixture/applications/{other_application_id}"
            "/answer-review-resumes",
            json={**valid, "request_id": "cross-application"},
        )
        self.assertEqual(cross_application.status_code, 409, cross_application.text)
        self.assertEqual(self.apply_mock_operation_count(), 0)

        profile = self.store.profile("fixture")
        profile["answers"][-1]["user_approved"] = False
        self.store.save_profile(profile)
        unapproved = self.client.post(self.base, json={
            **valid, "request_id": "unapproved"})
        self.assertEqual(unapproved.status_code, 409, unapproved.text)
        self.assertEqual(self.apply_mock_operation_count(), 0)

    def test_reprepared_documents_reject_cached_answer_review_before_admission(self):
        cached_payload = self.payload("stale-document-review")
        before = self.store.application(self.application_id)
        before_preflight = latest_preflight(self.store, self.application_id)
        self.assertTrue(before_preflight["is_current"])

        prepared_id = prepare(
            self.store, before["job_id"], "fixture", self.root,
            cover_letter_style="technical",
        )
        self.assertEqual(prepared_id, self.application_id)
        current = self.store.application(self.application_id)
        self.assertEqual(current["document_version"], before["document_version"] + 1)
        stale_preflight = latest_preflight(self.store, self.application_id)
        self.assertFalse(stale_preflight["is_current"])
        self.assertEqual(stale_preflight["event_id"], before_preflight["event_id"])

        refused = self.client.post(self.base, json=cached_payload)
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"]["code"],
                         "APPLICATION_ANSWER_REVIEW_STALE")
        self.assertEqual(self.apply_mock_operation_count(), 0)

        persist_preflight(self.store, self.application_id, {
            **before_preflight,
            "document_version": current["document_version"],
            "observed_at": "2026-10-29T00:01:00Z",
        })
        refreshed = self.payload("current-document-review")
        self.assertEqual(refreshed["answer_id"], cached_payload["answer_id"])
        still_review_required = self.client.post(self.base, json=refreshed)
        self.assertEqual(still_review_required.status_code, 409,
                         still_review_required.text)
        self.assertEqual(still_review_required.json()["detail"]["code"],
                         "APPLICATION_ANSWER_REVIEW_REQUIRED")
        self.assertEqual(self.apply_mock_operation_count(), 0)

    def test_openapi_documents_pending_and_completed_resume_read_statuses(self):
        path = (
            "/profiles/{profile_id}/applications/{application_id}"
            "/answer-review-resumes/{request_id}"
        )
        operations = self.client.app.openapi()["paths"][path]["get"]
        self.assertIn("200", operations["responses"])
        self.assertIn("202", operations["responses"])


if __name__ == "__main__":
    unittest.main()
