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
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update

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
from services.applications import controlled_dry_run, mock_adapter
from services.applications.answer_resume import admit_resume, read_review
from services.applications.mock_adapter import apply_mock
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
    questionnaire_fingerprint,
)
from services.applications.rehearsal_store import acknowledge_application_rehearsal
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import (
    record_ordinary_mock_slot_reviews,
    record_mock_slot_reviews,
)
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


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
            "question": "Name?",
            "text": "Alex Fixture",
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
            verify_discovered_jobs(self.store)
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

    @staticmethod
    def _attempts(store, application_id):
        with store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.attempts).where(
                m.attempts.c.application_id == application_id)).scalar_one()

    def _base_review(self, **overrides):
        answer = next(row for row in self.profile["answers"] if row["id"] == "weekends")
        params = dict(
            profile_id="fixture",
            application_id=self.application_id,
            route=self.route,
            form_fingerprint=self.form_fingerprint,
            question_id="weekends",
            question="Name?",
            answer=answer,
        )
        params.update(overrides)
        return build_review_record(**params)

    def test_preflight_blocks_saved_answers_without_per_application_review(self):
        questionnaire = {
            "provider": "mock-ats", "tenant": "example", "requisition": "B", "revision": 1,
            "questions": [
                {"id": "weekends", "label": "Name?", "required": True,
                 "requirements": {"answer_ids": ["weekends"]}},
                {"id": "country", "label": "Country", "required": True,
                 "requirements": {"answer_ids": ["country"]}},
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
        review_by_id = {row["question_id"]: row for row in result["answer_review"]}
        self.assertEqual(review_by_id["weekends"]["reason"], "APPLICATION_REVIEW_REQUIRED")
        self.assertEqual(review_by_id["country"]["reason"], "APPLICATION_REVIEW_REQUIRED")
        self.assertNotIn("United States", str(result))
        self.assertNotIn("Alex Fixture", str(result))

    def test_preflight_passes_only_with_exact_matching_per_application_reviews(self):
        questionnaire = {
            "provider": "mock-ats", "tenant": "example", "requisition": "B", "revision": 1,
            "questions": [
                {"id": "weekends", "label": "Name?", "required": True,
                 "requirements": {"answer_ids": ["weekends"]}},
                {"id": "country", "label": "Country", "required": True,
                 "requirements": {"answer_ids": ["country"]}},
            ],
        }
        fp = questionnaire_fingerprint(questionnaire)
        reviews = [
            build_review_record(
                profile_id="fixture", application_id=self.application_id, route=self.route,
                form_fingerprint=fp, question_id="weekends", question="Name?",
                answer=next(row for row in self.profile["answers"] if row["id"] == "weekends"),
            ),
        ]
        result = build_preflight_result(
            self.profile, self.route, questionnaire, {"resume", "cover-letter"},
            application_id=self.application_id, reviewed_answers=reviews,
        )
        self.assertEqual(result["result"], "UNKNOWN")
        self.assertEqual(result["reason"], "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED")
        self.assertEqual(result["missing"][0]["question"], "Country")

    def test_review_mismatch_on_any_of_six_bound_fields_is_rejected(self):
        answer = next(row for row in self.profile["answers"] if row["id"] == "weekends")
        review = self._base_review()
        self.assertTrue(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends",
            question_label="Name?", mapping_ids=["weekends"],
        ))
        # 1. Application mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id="different-app", route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends",
            question_label="Name?", mapping_ids=["weekends"],
        ))
        # 2. Route mismatch (url, id, requisition)
        for mutation in ({"url": self.route["url"] + "?v=2"}, {"id": "other-route"}, {"requisition": "A"}):
            self.assertFalse(review_matches_question(
                review, self.profile,
                application_id=self.application_id, route={**self.route, **mutation},
                form_fingerprint=self.form_fingerprint, question_id="weekends",
                question_label="Name?", mapping_ids=["weekends"],
            ))
        # 3. Form fingerprint mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint="b" * 64, question_id="weekends",
            question_label="Name?", mapping_ids=["weekends"],
        ))
        # 4. Question id mismatch
        self.assertFalse(review_matches_question(
            review, self.profile,
            application_id=self.application_id, route=self.route,
            form_fingerprint=self.form_fingerprint, question_id="weekends_alt",
            question_label="Name?", mapping_ids=["weekends"],
        ))
        # 5. Question text mismatch (wording, case, punctuation)
        for other_question in (
            "Are you available to work weekends?",
            "name?",
            "Name",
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
                question_label="Name?", mapping_ids=["weekends"],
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
                    verify_discovered_jobs(store)
                    job_b = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
                    app_id = prepare(store, job_b["id"], "fixture", root)
                    paused = apply_mock(store, app_id, origin, root, submit=False)
                    self.assertEqual(paused["state"], "REVIEW_REQUIRED")
                    preflight = latest_preflight(store, app_id)
                    self.assertEqual(preflight["reason"],
                                     "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED")
                    # Nothing was opened or filled: no attempt exists and the trace
                    # never reached the browser.
                    self.assertEqual(self._attempts(store, app_id), 0)
                    self.assertNotIn("NAVIGATE", paused.get("trace") or [])

                    record_ordinary_mock_slot_reviews(store, app_id, origin)
                    self.assertEqual(apply_mock(store, app_id, origin, root)["state"], "REVIEW_REQUIRED")
                    self.assertEqual(self._attempts(store, app_id), 0)
                    self.assertEqual(latest_preflight(store, app_id)["missing"][0]["question"], "Country")
                    record_mock_slot_reviews(store, app_id, origin, slots={"country": "Country"})
                    approved = apply_mock(
                        store, app_id, origin, root, submit=False,
                    )
                    self.assertEqual(approved["state"], "DRY_RUN_COMPLETE",
                                     latest_preflight(store, app_id))
                    self.assertEqual(latest_preflight(store, app_id)["result"], "PASS")
                    self.assertEqual(self._attempts(store, app_id), 1)
            finally:
                store.engine.dispose()

    def test_review_removed_after_preflight_still_stops_before_the_browser(self):
        with fixture_server() as origin:
            with self.store.engine.begin() as connection:
                path = self.route["url"].split("/ats/", 1)[1]
                connection.execute(update(m.routes).where(
                    m.routes.c.id == self.route["id"]).values(url=f"{origin}/ats/{path}"))
            record_ordinary_mock_slot_reviews(self.store, self.application_id, origin)
            held = apply_mock(self.store, self.application_id, origin, self.root,
                              submit=False)
            self.assertEqual(held["state"], "REVIEW_REQUIRED")
            record_mock_slot_reviews(self.store, self.application_id, origin, slots={"country": "Country"})
            original = mock_adapter._preflight

            def preflight_then_lose_reviews(*args, **kwargs):
                result = original(*args, **kwargs)
                self.assertEqual(result["result"], "PASS", result)
                with self.store.engine.begin() as connection:
                    connection.execute(delete(m.audit).where(m.audit.c.action == ACTION))
                return result

            with patch.object(mock_adapter, "_preflight", preflight_then_lose_reviews), \
                    patch.object(mock_adapter, "sync_playwright",
                                 side_effect=AssertionError("browser must not open")):
                stopped = apply_mock(
                    self.store, self.application_id, origin, self.root, submit=False,
                )
        self.assertEqual(stopped["state"], "REVIEW_REQUIRED")
        self.assertEqual(latest_preflight(self.store, self.application_id)["reason"],
                         "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED")

    def test_continuing_a_reviewed_question_records_exactly_that_review(self):
        persist_preflight(self.store, self.application_id, {
            "result": "UNKNOWN", "reason": "ANSWER_REVIEW_APPLICATION_REVIEW_REQUIRED",
            "observed_at": "2026-12-25T00:00:00Z",
            "profile_version": self.application["profile_version"],
            "document_version": self.application["document_version"],
            "route_id": self.application["route_id"],
            "metadata_fingerprint": self.form_fingerprint, "mappings": [],
            "missing": [{"question_id": "weekends", "question": "Name?"}],
        })
        review = read_review(self.store, "fixture", self.application_id, "weekends")
        self.assertEqual(active_application_answer_reviews(
            self.store, "fixture", self.application_id,
            form_fingerprint=self.form_fingerprint), [])
        value = {
            "request_id": "continue-1", "question_id": "weekends",
            "question_fingerprint": review["question"]["fingerprint"],
            "form_fingerprint": review["form_fingerprint"], "answer_id": "weekends",
            "expected_profile_version": review["profile_version"],
        }
        admit_resume(self.store, "fixture", self.application_id, value)
        admit_resume(self.store, "fixture", self.application_id, value)
        recorded = active_application_answer_reviews(
            self.store, "fixture", self.application_id,
            form_fingerprint=self.form_fingerprint)
        self.assertEqual([(row["application_id"], row["route_id"], row["form_fingerprint"],
                           row["question_id"], row["question"], row["answer_id"])
                          for row in recorded],
                         [(self.application_id, self.route["id"], self.form_fingerprint,
                           "weekends", "Name?", "weekends")])

    def test_review_api_is_value_free_rejects_sensitive_and_scopes_to_profile(self):
        client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        try:
            url = f"/profiles/fixture/applications/{self.application_id}/answers/review"
            created = client.post(url, json={
                "question_id": "weekends",
                "question": "Name?",
                "answer_id": "weekends",
                "form_fingerprint": self.form_fingerprint,
            })
            self.assertEqual(created.status_code, 201, created.text)
            self.assertNotIn("Alex Fixture", created.text)

            with self.store.engine.connect() as connection:
                audit_rows = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == self.application_id,
                    m.audit.c.action == ACTION,
                )).scalars().all()
            self.assertEqual(len(audit_rows), 1)
            self.assertNotIn("Alex Fixture", str(audit_rows[0]))

            listed = client.get(f"/profiles/fixture/applications/{self.application_id}/answers/reviews")
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(len(listed.json()["reviews"]), 1)

            cross_profile = client.post(
                f"/profiles/other/applications/{self.application_id}/answers/review",
                json={
                    "question_id": "weekends",
                    "question": "Name?",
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

    def test_practice_run_holds_weekend_availability_even_with_a_saved_answer(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == self.application["route_id"],
            ).values(provider="greenhouse", tenant="example", requisition="12345",
                     url="https://boards.greenhouse.io/example/jobs/12345"))
        practice = copy.deepcopy(self.profile)
        practice["answers"][-1].update(question="Can you work weekends?", text="Yes, by prior arrangement.")
        self.store.save_profile(practice)
        preview = controlled_dry_run.reviewed_preview(self.store, "fixture", self.application_id)
        shown = next(field for field in preview["fields"]
                     if field["key"] == "weekend_availability")
        self.assertIsNone(shown["value"])
        self.assertEqual(shown["source"], "UNRESOLVED")
        self.assertIsNone(preview["latest_review"])
        with self.assertRaises(controlled_dry_run.ControlledDryRunError) as refused:
            controlled_dry_run.queue(self.store, "fixture", self.application_id,
                                     "unreviewed-practice-run", preview["fingerprint"])
        self.assertEqual(refused.exception.code, "CONTROLLED_DRY_RUN_REVIEW_REQUIRED")
        self.assertEqual(self._attempts(self.store, self.application_id), 0)

        # An existing review stops applying as soon as the saved answer changes.
        acknowledge_application_rehearsal(
            self.store, "fixture", self.application_id, "practice-review",
            preview["fingerprint"], True, preview_builder=controlled_dry_run.preview)
        changed = copy.deepcopy(practice)
        next(row for row in changed["answers"] if row["id"] == "weekends")["text"] = "No."
        self.store.save_profile(changed)
        self.assertNotEqual(
            controlled_dry_run.preview(self.store, "fixture", self.application_id)["fingerprint"],
            preview["fingerprint"])

    def test_stored_review_is_invalidated_when_route_url_changes(self):
        record_application_answer_review(
            self.store, "fixture", self.application_id,
            question_id="weekends",
            question="Name?",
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
