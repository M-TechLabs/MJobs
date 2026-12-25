"""Per-application answer review gate proof tests (MJ-REQ-105 fallback / #106).

Proves that saved profile answers never auto-fill into an application without
an explicit per-application review matching all six bound fields:
  application, route, form fingerprint, question id, question, and answer.
"""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.answer_review_gate import (
    ACTION,
    active_application_answer_reviews,
    build_review_record,
    record_application_answer_review,
    review_matches_question,
)
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    questionnaire_fingerprint,
)
from services.applications.rehearsal import build_rehearsal
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE


class AnswerNoAutoFillTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-no-autofill-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'jobs.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = copy.deepcopy(PROFILE)
        profile["answers"].append({
            "id": "weekends",
            "question": "Can you work weekends?",
            "text": "Yes, by prior arrangement.",
            "source": "fictional-test-profile",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        })
        self.profile = profile
        self.store.save_profile(profile)
        with fixture_server() as origin:
            self.origin = origin
            discover(self.store, origin, "fixture")
            job_b = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
            self.application_id = prepare(self.store, job_b["id"], "fixture", self.root)
        self.application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == self.application["route_id"],
            )).mappings().one())
        self.form_fingerprint = "a" * 64

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _base_review(self, **overrides):
        answer = next(row for row in self.profile["answers"] if row["id"] == "weekends")
        params = dict(
            profile_id="fixture",
            application_id=self.application_id,
            route=self.route,
            form_fingerprint=self.form_fingerprint,
            question_id="weekends",
            question="Can you work weekends?",
            answer=answer,
        )
        params.update(overrides)
        return build_review_record(**params)

    def test_preflight_blocks_saved_answers_without_per_application_review(self):
        questionnaire = {
            "provider": "mock-ats", "tenant": "example", "requisition": "B", "revision": 1,
            "questions": [
                {"id": "country", "label": "Country", "required": True,
                 "requirements": {"answer_ids": ["country"]}},
                {"id": "weekends", "label": "Can you work weekends?", "required": True,
                 "requirements": {"answer_ids": ["weekends"]}},
            ],
        }
        result = build_preflight_result(
            self.profile, self.route, questionnaire, {"resume", "cover-letter"},
            application_id=self.application_id,
        )
        self.assertEqual(result["result"], "UNKNOWN")
        self.assertEqual(result["reason"], "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED")
        self.assertEqual({row["question_id"] for row in result["answer_review"]}, {"country", "weekends"})
        self.assertTrue(all(row["review_required"] is True for row in result["answer_review"]))
        self.assertTrue(all(row["reason"] == "APPLICATION_REVIEW_REQUIRED" for row in result["answer_review"]))
        self.assertNotIn("United States", str(result))
        self.assertNotIn("Yes, by prior arrangement.", str(result))

    def test_preflight_passes_only_with_exact_matching_per_application_reviews(self):
        questionnaire = {
            "provider": "mock-ats", "tenant": "example", "requisition": "B", "revision": 1,
            "questions": [
                {"id": "country", "label": "Country", "required": True,
                 "requirements": {"answer_ids": ["country"]}},
                {"id": "weekends", "label": "Can you work weekends?", "required": True,
                 "requirements": {"answer_ids": ["weekends"]}},
            ],
        }
        fp = questionnaire_fingerprint(questionnaire)
        reviews = [
            build_review_record(
                profile_id="fixture", application_id=self.application_id, route=self.route,
                form_fingerprint=fp, question_id="country", question="Country",
                answer=next(row for row in self.profile["answers"] if row["id"] == "country"),
            ),
            build_review_record(
                profile_id="fixture", application_id=self.application_id, route=self.route,
                form_fingerprint=fp, question_id="weekends", question="Can you work weekends?",
                answer=next(row for row in self.profile["answers"] if row["id"] == "weekends"),
            ),
        ]
        result = build_preflight_result(
            self.profile, self.route, questionnaire, {"resume", "cover-letter"},
            application_id=self.application_id, reviewed_answers=reviews,
        )
        self.assertEqual(result["result"], "PASS")
        self.assertIsNone(result["reason"])

    def test_review_mismatch_on_any_of_six_bound_fields_is_rejected(self):
        answer = next(row for row in self.profile["answers"] if row["id"] == "weekends")
        review = self._base_review()
        self.assertTrue(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends",
            question_label="Can you work weekends?", mapping_ids=["weekends"],
        ))
        # 1. Application mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id="different-app", route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends",
            question_label="Can you work weekends?", mapping_ids=["weekends"],
        ))
        # 2. Route mismatch (url, id, requisition)
        for mutation in ({"url": self.route["url"] + "?v=2"}, {"id": "other-route"}, {"requisition": "A"}):
            self.assertFalse(review_matches_question(
                review, self.profile,
                application_id=self.application_id, route={**self.route, **mutation},
                form_fingerprint=self.form_fingerprint, question_id="weekends",
                question_label="Can you work weekends?", mapping_ids=["weekends"],
            ))
        # 3. Form fingerprint mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint="b" * 64, question_id="weekends",
            question_label="Can you work weekends?", mapping_ids=["weekends"],
        ))
        # 4. Question id mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends_alt",
            question_label="Can you work weekends?", mapping_ids=["weekends"],
        ))
        # 5. Question text mismatch (wording, case, punctuation)
        for other_question in (
            "Are you available to work weekends?",
            "can you work weekends?",
            "Can you work weekends",
        ):
            self.assertFalse(review_matches_question(
                review, self.profile,
                application_id=self.application_id, route=self.route,
                form_fingerprint=self.form_fingerprint, question_id="weekends",
                question_label=other_question, mapping_ids=["weekends"],
            ))
        # 6. Answer mismatch (text, source, confidence, verified, user_approved, question, id)
        for mutation in (
            {"text": "No, never."},
            {"source": "different-source"},
            {"confidence": 99},
            {"question": "Are you available to work weekends?"},
            {"verified": False},
            {"user_approved": False},
        ):
            mutated_profile = copy.deepcopy(self.profile)
            for row in mutated_profile["answers"]:
                if row["id"] == "weekends":
                    row.update(mutation)
            self.assertFalse(review_matches_question(
                review, mutated_profile,
                application_id=self.application_id, route=self.route,
                form_fingerprint=self.form_fingerprint, question_id="weekends",
                question_label="Can you work weekends?", mapping_ids=["weekends"],
            ))
        self.assertNotEqual(answer["text"], "")

    def test_mock_adapter_stops_for_review_without_filling_until_reviewed(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-no-autofill-mock-") as tmp:
            root = Path(tmp)
            store = Store(f"sqlite:///{(root / 'jobs.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(self.profile)
                with fixture_server() as origin:
                    discover(store, origin, "fixture")
                    job_b = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
                    app_id = prepare(store, job_b["id"], "fixture", root)
                    paused = apply_mock(store, app_id, origin, root, submit=False)
                    self.assertEqual(paused["state"], "REVIEW_REQUIRED")
                    preflight = latest_preflight(store, app_id)
                    self.assertEqual(
                        preflight["reason"],
                        "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED",
                    )
                    self.assertNotIn("FILL_LOCATION", paused.get("trace") or [])
                    self.assertNotIn("ANSWER_STANDARD", paused.get("trace") or [])

                    record_mock_slot_reviews(store, app_id, origin)
                    dry_run = apply_mock(store, app_id, origin, root, submit=False)
                    self.assertEqual(dry_run["state"], "DRY_RUN_COMPLETE")
                    self.assertEqual(latest_preflight(store, app_id)["result"], "PASS")
            finally:
                store.engine.dispose()

    def test_review_api_is_value_free_rejects_sensitive_and_scopes_to_profile(self):
        client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        try:
            url = f"/profiles/fixture/applications/{self.application_id}/answers/review"
            created = client.post(url, json={
                "question_id": "weekends",
                "question": "Can you work weekends?",
                "answer_id": "weekends",
                "form_fingerprint": self.form_fingerprint,
            })
            self.assertEqual(created.status_code, 201, created.text)
            self.assertNotIn("Yes, by prior arrangement.", created.text)

            with self.store.engine.connect() as connection:
                audit_rows = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == ACTION,
                )).scalars().all()
            self.assertEqual(len(audit_rows), 1)
            self.assertNotIn("Yes, by prior arrangement.", str(audit_rows[0]))

            listed = client.get(f"/profiles/fixture/applications/{self.application_id}/answers/reviews")
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(len(listed.json()["reviews"]), 1)

            cross_profile = client.post(
                f"/profiles/other/applications/{self.application_id}/answers/review",
                json={
                    "question_id": "weekends",
                    "question": "Can you work weekends?",
                    "answer_id": "weekends",
                    "form_fingerprint": self.form_fingerprint,
                },
            )
            self.assertEqual(cross_profile.status_code, 404, cross_profile.text)

            sensitive = client.post(url, json={
                "question_id": "gender",
                "question": "What is your gender?",
                "answer_id": "weekends",
                "form_fingerprint": self.form_fingerprint,
            })
            self.assertEqual(sensitive.status_code, 422, sensitive.text)
        finally:
            client.close()

    def test_rehearsal_requires_per_application_review_for_saved_answers(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"],
            ).values(provider="greenhouse", tenant="example", requisition="12345",
                     url="https://boards.greenhouse.io/example/jobs/12345"))
            connection.execute(m.audit.insert().values(
                id="rehearsal-review-test",
                entity_id=self.application_id,
                action="APPLICATION_FORM_REVIEW",
                payload={
                    "operation_id": "synthetic-rehearsal-op",
                    "request_id": "synthetic-rehearsal-req",
                    "input_fingerprint": "c" * 64,
                    "profile_id": "fixture",
                    "route_id": self.application["route_id"],
                    "provider": "greenhouse",
                    "analysis": {"status": "ANALYZED", "reason": None, "fields": [
                        {"id": "weekend_availability", "name": "weekend_availability",
                         "type": "text", "required": True, "review_reason": None},
                    ]},
                },
                timestamp="2026-12-25T00:00:00+00:00",
            ))

        unreviewed = build_rehearsal(self.store, "fixture", self.application_id)
        field = unreviewed["fields"][0]
        self.assertIsNone(field["value"])
        self.assertEqual(field["source"], "UNRESOLVED")
        self.assertEqual(field["reason_code"], "APPLICATION_REVIEW_REQUIRED")
        self.assertIn("REQUIRED_FIELD_UNRESOLVED", unreviewed["blockers"])

        record_application_answer_review(
            self.store, "fixture", self.application_id,
            question_id="weekend_availability",
            question="Can you work weekends?",
            answer_id="weekends",
            form_fingerprint=unreviewed["fingerprint"],
        )
        reviewed = build_rehearsal(self.store, "fixture", self.application_id)
        self.assertEqual(reviewed["fields"][0]["value"], "Yes, by prior arrangement.")
        self.assertEqual(reviewed["fields"][0]["source"], "VERIFIED_ANSWER")
        self.assertIsNone(reviewed["fields"][0]["reason_code"])

    def test_stored_review_is_invalidated_when_route_url_changes(self):
        record_application_answer_review(
            self.store, "fixture", self.application_id,
            question_id="weekends",
            question="Can you work weekends?",
            answer_id="weekends",
            form_fingerprint=self.form_fingerprint,
            route=self.route,
        )
        self.assertEqual(len(active_application_answer_reviews(
            self.store, "fixture", self.application_id,
            route=self.route, form_fingerprint=self.form_fingerprint,
        )), 1)
        changed_route = {**self.route, "url": self.route["url"] + "/changed"}
        self.assertEqual(active_application_answer_reviews(
            self.store, "fixture", self.application_id,
            route=changed_route, form_fingerprint=self.form_fingerprint,
        ), [])


if __name__ == "__main__":
    unittest.main()
