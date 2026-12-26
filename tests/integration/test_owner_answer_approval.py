from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.preflight import latest_preflight, persist_preflight
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import fixture_approvals


class OwnerAnswerApprovalApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-owner-answer-approval-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'approval.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.fixture = fixture_server(scenario="held-country")
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.other_job = next(row for row in self.store.jobs("fixture")
                              if row["requisition"] == "A")
        self.other_application_id = prepare(
            self.store, self.other_job["id"], "fixture", self.root,
        )
        self.form_fingerprint = "a" * 64
        self.persist_country_hold(self.application_id, "Country of residence")
        self.client = TestClient(create_app(
            self.store, self.origin, self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.headers = {
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
            "X-MJobs-Owner-Screen-Action": "confirm-held-answer",
        }

    def tearDown(self):
        self.client.close()
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def persist_country_hold(self, application_id, wording, form_fingerprint=None):
        application = self.store.application(application_id)
        persist_preflight(self.store, application_id, {
            "result": "UNKNOWN",
            "reason": "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            "observed_at": "2026-12-25T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "metadata_fingerprint": form_fingerprint or self.form_fingerprint,
            "mappings": [],
            "missing": [{"question_id": "country", "question": wording}],
        })

    def paths(self, application_id=None):
        application_id = application_id or self.application_id
        base = f"/profiles/fixture/applications/{application_id}"
        return base + "/owner-answer-challenges", base + "/owner-answer-approvals"

    def challenge(self, application_id=None, *, wording="Country of residence",
                  answer="United States", headers=None):
        application_id = application_id or self.application_id
        application = self.store.application(application_id)
        profile = self.store.profile("fixture")
        challenge_path, _ = self.paths(application_id)
        response = self.client.post(challenge_path, headers=headers or self.headers, json={
            "question_id": "country", "question": wording,
            "form_fingerprint": self.form_fingerprint,
            "expected_profile_version": profile["version"],
            "answer": answer,
        })
        return response

    def test_only_screen_context_can_create_challenge_and_queue_endpoint_rejects_approval(self):
        review = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/answer-review-resumes/questions/country")
        self.assertEqual(review.status_code, 200, review.text)
        self.assertEqual(review.json()["answer_bank"], [])
        challenge_path, _ = self.paths()
        direct = self.client.post(challenge_path, json={
            "question_id": "country", "question": "Country of residence",
            "form_fingerprint": self.form_fingerprint,
            "expected_profile_version": self.store.profile("fixture")["version"],
                "answer": "United States",
        })
        self.assertEqual(direct.status_code, 403, direct.text)
        self.assertEqual(direct.json()["detail"]["code"], "OWNER_SCREEN_ACTION_REQUIRED")

        for actor in ("agent", "worker", "automation"):
            with self.subTest(actor=actor):
                non_screen = self.client.post(challenge_path, headers={
                    "X-MJobs-Actor": actor,
                }, json={
                    "question_id": "country", "question": "Country of residence",
                    "form_fingerprint": self.form_fingerprint,
                    "expected_profile_version": self.store.profile("fixture")["version"],
                    "answer": "United States",
                })
                self.assertEqual(non_screen.status_code, 403, non_screen.text)
                self.assertEqual(
                    non_screen.json()["detail"]["code"], "OWNER_SCREEN_ACTION_REQUIRED",
                )

        queued = self.client.post(
            self.paths()[1].replace("owner-answer-approvals", "answer-review-resumes"),
            json={"request_id": "worker-approval", "question_id": "country",
                  "question_fingerprint": "b" * 64,
                  "form_fingerprint": self.form_fingerprint,
                  "answer_id": "country",
                  "expected_profile_version": self.store.profile("fixture")["version"],
                  "confirm_held_question": True},
        )
        self.assertEqual(queued.status_code, 422, queued.text)

    def test_exact_country_saved_review_and_queue_cannot_authorize_a_fill(self):
        self.persist_country_hold(self.application_id, "Country")
        path = f"/profiles/fixture/applications/{self.application_id}"
        review = self.client.get(path + "/answer-review-resumes/questions/country")
        self.assertEqual(review.status_code, 200, review.text)
        self.assertEqual(review.json()["answer_bank"], [])
        reviewed = self.client.post(path + "/answers/review", json={
            "question_id": "country", "answer_id": "country", "question": "Country",
            "form_fingerprint": self.form_fingerprint,
        })
        self.assertEqual(reviewed.status_code, 422, reviewed.text)
        queued = self.client.post(path + "/answer-review-resumes", json={
            "request_id": "held-country", "question_id": "country", "answer_id": "country",
            "question_fingerprint": review.json()["question"]["fingerprint"],
            "form_fingerprint": self.form_fingerprint,
            "expected_profile_version": review.json()["profile_version"],
        })
        self.assertEqual(queued.status_code, 409, queued.text)
        self.assertEqual(queued.json()["detail"]["code"], "APPLICATION_ANSWER_NOT_APPROVED")
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.id)).all(), [])
            self.assertEqual(connection.execute(select(m.attempts.c.id)).all(), [])

    def test_owner_screen_approval_is_exact_one_use_and_never_updates_answer_bank(self):
        initial_answers = deepcopy(self.store.profile("fixture")["answers"])
        created = self.challenge()
        self.assertEqual(created.status_code, 201, created.text)
        _, approval_path = self.paths()
        with patch("services.applications.mock_adapter.apply_mock",
                   return_value={"state": "DRY_RUN_COMPLETE"}) as apply:
            confirmed = self.client.post(approval_path, headers=self.headers, json={
                "challenge_id": created.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
            replay = self.client.post(approval_path, headers=self.headers, json={
                "challenge_id": created.json()["challenge_id"],
                "answer": "Canada", "submit": False,
            })
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(replay.status_code, 409, replay.text)
        self.assertEqual(replay.json()["detail"]["code"], "OWNER_APPROVAL_USED_OR_EXPIRED")
        self.assertEqual(apply.call_count, 1)
        approval, = apply.call_args.kwargs["owner_approval"]
        self.assertTrue(approval.matches(
            profile_id="fixture", application_id=self.application_id,
            route_id=self.store.application(self.application_id)["route_id"],
            profile_version=self.store.profile("fixture")["version"],
            form_fingerprint=self.form_fingerprint, question_id="country",
            question="Country of residence", answer="United States",
        ))
        self.assertEqual(self.store.profile("fixture")["answers"], initial_answers)
        with self.store.engine.connect() as connection:
            audit = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
            )).scalars().all()
        self.assertNotIn("United States", str(audit))

    def test_changed_application_or_question_consumes_and_voids_challenge(self):
        created = self.challenge()
        _, other_approval_path = self.paths(self.other_application_id)
        with patch("services.applications.mock_adapter.apply_mock") as apply:
            wrong_application = self.client.post(other_approval_path, headers=self.headers, json={
                "challenge_id": created.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
        self.assertEqual(wrong_application.status_code, 409, wrong_application.text)
        self.assertEqual(apply.call_count, 0)

        changed = self.challenge()
        self.persist_country_hold(self.application_id, "Country of citizenship")
        _, approval_path = self.paths()
        with patch("services.applications.mock_adapter.apply_mock") as apply:
            wrong_wording = self.client.post(approval_path, headers=self.headers, json={
                "challenge_id": changed.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
        self.assertEqual(wrong_wording.status_code, 409, wrong_wording.text)
        self.assertEqual(apply.call_count, 0)

        self.persist_country_hold(self.application_id, "Country of residence")
        changed_answer = self.challenge(self.application_id, wording="Country of residence")
        with patch("services.applications.mock_adapter.apply_mock") as apply:
            wrong_answer = self.client.post(approval_path, headers=self.headers, json={
                "challenge_id": changed_answer.json()["challenge_id"],
                "answer": "Canada", "submit": False,
            })
        self.assertEqual(wrong_answer.status_code, 409, wrong_answer.text)
        self.assertEqual(wrong_answer.json()["detail"]["code"], "OWNER_APPROVAL_VOID_OR_USED")
        self.assertEqual(apply.call_count, 0)

        changed_form = self.challenge(self.application_id, wording="Country of residence")
        self.persist_country_hold(
            self.application_id, "Country of residence", form_fingerprint="b" * 64,
        )
        with patch("services.applications.mock_adapter.apply_mock") as apply:
            wrong_form = self.client.post(approval_path, headers=self.headers, json={
                "challenge_id": changed_form.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
        self.assertEqual(wrong_form.status_code, 409, wrong_form.text)
        self.assertEqual(apply.call_count, 0)

    def test_a_pending_held_application_does_not_block_another_application(self):
        first = self.challenge(self.application_id)
        self.persist_country_hold(self.other_application_id, "Country of residence")
        second = self.challenge(self.other_application_id)
        _, other_path = self.paths(self.other_application_id)
        with patch("services.applications.mock_adapter.apply_mock",
                   return_value={"state": "DRY_RUN_COMPLETE"}) as apply:
            result = self.client.post(other_path, headers=self.headers, json={
                "challenge_id": second.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
            _, first_path = self.paths(self.application_id)
            first_result = self.client.post(first_path, headers=self.headers, json={
                "challenge_id": first.json()["challenge_id"],
                "answer": "United States", "submit": False,
            })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(first_result.status_code, 200, first_result.text)
        self.assertEqual(apply.call_count, 2)

    def test_screen_confirmation_runs_one_current_mock_attempt_without_saving_answer(self):
        initial_answers = deepcopy(self.store.profile("fixture")["answers"])
        apply_mock(
            self.store, self.application_id, self.origin, self.root, submit=False,
        )
        preflight = latest_preflight(self.store, self.application_id)
        self.assertIsNotNone(preflight)
        self.assertTrue(preflight["is_current"])
        held = [row for row in preflight["missing"] if row["question_id"] == "country"]
        self.assertEqual(len(held), 1)
        self.assertEqual({row["question_id"] for row in preflight["missing"]},
                         {"name", "email", "country", "remote", "fixture_question"})
        before = {row["question_id"]: row["fingerprint"] for row in preflight["answer_review"]}
        from services.applications.owner_answer_approval import answer_fingerprint
        values = {"name": "One Use Fixture", "email": "once-only@example.test",
                  "country": "United States"}
        approvals = fixture_approvals(self.store, self.application_id, self.origin,
                                     submit=True, values=values)
        result = apply_mock(self.store, self.application_id, self.origin, self.root,
                            submit=True, owner_approval=approvals)
        self.assertEqual(result["state"], "CONFIRMED")
        reopened = Store(str(self.store.engine.url))
        try:
            self.assertEqual(reopened.profile("fixture")["answers"], initial_answers)
            with reopened.engine.connect() as connection:
                audit = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                )).scalars().all()
                records = [row for table in m.metadata.sorted_tables
                           for row in connection.execute(select(table)).mappings()]
            self.assertTrue(audit)
            for event in audit:
                if not isinstance(event, dict):
                    continue
                for gate in event.get("answer_review", []):
                    self.assertEqual(gate["fingerprint"], before[gate["question_id"]])
            for value in values.values():
                self.assertNotIn(value, str(audit))
                self.assertNotIn(answer_fingerprint(value), str(records))
            for value in (values["name"], values["email"]):
                self.assertNotIn(value, str(records))
            after = latest_preflight(reopened, self.application_id)
            self.assertEqual(after["result"], "PASS")
            self.assertEqual(before, {row["question_id"]: row["fingerprint"]
                                      for row in after["answer_review"]})
            self.assertTrue(all(not row["review_required"] for row in after["answer_review"]))
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
