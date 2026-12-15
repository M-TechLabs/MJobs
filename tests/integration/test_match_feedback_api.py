"""Profile/job-scoped match feedback persistence contract."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.match_feedback import create_match_feedback_router
from packages.persistence import models as m
from packages.persistence.store import Store


PROFILE = {
    "id": "fixture", "name": "Synthetic User", "email": "user@example.test",
    "facts": [], "answers": [],
    "preferences": {
        "work_arrangements": ["REMOTE"],
        "salary_expectations": "$65,000+",
        "avoid_terms": ["unpaid"],
    },
}
FEEDBACK_CATEGORIES = (
    "GOOD_MATCH", "BAD_MATCH", "TOO_SENIOR", "WRONG_TECHNOLOGY",
    "WRONG_LOCATION", "BAD_SALARY", "BAD_COMPANY", "NOT_INTERESTED",
)


class MatchFeedbackApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-match-feedback-api-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'feedback.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "other", "email": "other@example.test",
        })
        self._seed_job_and_match()

        app = FastAPI()
        app.include_router(create_match_feedback_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _seed_job_and_match(self):
        profile = self.store.profile("fixture")
        other = self.store.profile("other")
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company", name="Synthetic Employer", domain="employer.example",
            ))
            connection.execute(m.jobs.insert().values(
                id="job", company_id="company", requisition="req-job",
                title="Systems Administrator", description="Synthetic description",
                skills=["linux", "networking"], location="Remote", remote_type="REMOTE",
                attributes={"hard_eligibility": {"remote_only": True}},
            ))
            connection.execute(m.jobs.insert().values(
                id="other-job", company_id="company", requisition="req-other-job",
                title="Network Administrator", description="Another synthetic description",
                skills=["networking"], location="Remote", remote_type="REMOTE",
                attributes={"hard_eligibility": {"remote_only": True}},
            ))
            connection.execute(m.matches.insert().values(
                id="fixture-job-match", job_id="job", profile_id="fixture",
                profile_version=profile["version"], score=81.5, missing=[],
                components={"hard_eligibility": {"eligible": True}},
            ))
            connection.execute(m.matches.insert().values(
                id="other-job-match", job_id="other-job", profile_id="other",
                profile_version=other["version"], score=61.0, missing=[],
                components={"hard_eligibility": {"eligible": True}},
            ))

    def _url(self, profile_id="fixture", job_id="job"):
        return f"/profiles/{profile_id}/jobs/{job_id}/match-feedback"

    def _post(self, *, category="GOOD_MATCH", request_id="request-1",
              profile_id="fixture", job_id="job"):
        return self.client.post(self._url(profile_id, job_id), json={
            "category": category,
            "request_id": request_id,
        })

    def _table_rows(self, table):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(table).order_by(table.c.id),
            ).mappings()]

    def _hard_rule_snapshot(self):
        return {
            "profile_version": self.store.profile("fixture")["version"],
            "preferences": self.store.profile("fixture")["preferences"],
            "matches": self._table_rows(m.matches),
            "applications": self._table_rows(m.applications),
            "operations": self._table_rows(m.operations),
        }

    def test_feedback_is_persisted_scoped_and_replayed_by_request_id(self):
        before = self._hard_rule_snapshot()

        first = self._post()
        retry = self._post()

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(retry.status_code, 200, retry.text)
        created = first.json()
        replay = retry.json()
        self.assertEqual(set(created), {
            "profile_id", "job_id", "feedback", "replayed", "preference_proposal",
        })
        self.assertEqual(created["profile_id"], "fixture")
        self.assertEqual(created["job_id"], "job")
        self.assertFalse(created["replayed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(created["feedback"]["category"], "GOOD_MATCH")
        self.assertTrue(created["feedback"]["id"])
        self.assertTrue(created["feedback"]["created_at"])
        self.assertEqual(replay["feedback"], created["feedback"])
        self.assertEqual(replay["preference_proposal"], created["preference_proposal"])
        proposal = created["preference_proposal"]
        if proposal is not None:
            self.assertEqual(set(proposal), {
                "dimension", "direction", "explanation", "review_required",
            })
            self.assertTrue(proposal["dimension"])
            self.assertTrue(proposal["direction"])
            self.assertTrue(proposal["explanation"])
            self.assertIs(proposal["review_required"], True)
        self.assertEqual(self._hard_rule_snapshot(), before)

    def test_all_feedback_categories_are_accepted_without_hard_rule_changes(self):
        before = self._hard_rule_snapshot()

        for index, category in enumerate(FEEDBACK_CATEGORIES):
            with self.subTest(category=category):
                response = self._post(category=category, request_id=f"category-{index}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["feedback"]["category"], category)
                self.assertIn("replayed", response.json())

        self.assertEqual(self._hard_rule_snapshot(), before)

    def test_preference_proposals_are_deterministic_and_history_is_read_only(self):
        first = self._post(category="WRONG_LOCATION", request_id="location-feedback-1")
        second = self._post(category="WRONG_LOCATION", request_id="location-feedback-2")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertIsNotNone(first.json()["preference_proposal"])
        self.assertEqual(
            first.json()["preference_proposal"],
            second.json()["preference_proposal"],
        )
        self.assertIs(first.json()["preference_proposal"]["review_required"], True)

        before_read = self._table_rows(m.audit)
        history = self.client.get(self._url())

        self.assertEqual(history.status_code, 200, history.text)
        body = history.json()
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(body["job_id"], "job")
        self.assertEqual(len(body["items"]), 2)
        self.assertEqual({item["category"] for item in body["items"]}, {"WRONG_LOCATION"})
        self.assertIn(body["latest"], body["items"])
        self.assertEqual(self._table_rows(m.audit), before_read)

    def test_reviewed_preference_is_explicit_persistent_idempotent_and_profile_scoped(self):
        feedback = self._post(category="BAD_SALARY", request_id="review-salary")
        self.assertEqual(feedback.status_code, 200, feedback.text)
        feedback_id = feedback.json()["feedback"]["id"]
        body = {
            "feedback_id": feedback_id,
            "dimension": "salary",
            "direction": "decrease",
            "request_id": "apply-salary-once",
        }
        path = "/profiles/fixture/match-preferences"
        before = self._hard_rule_snapshot()

        first = self.client.post(path, json=body)
        replay = self.client.post(path, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertFalse(first.json()["replayed"])
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(first.json()["preference"], replay.json()["preference"])
        self.assertEqual(self._hard_rule_snapshot(), before)

        readback = self.client.get(path)
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["profile_id"], "fixture")
        self.assertEqual(readback.json()["by_dimension"]["salary"]["direction"], "DECREASE")
        self.assertNotIn("request_id", readback.text)

    def test_preference_apply_rejects_unknown_feedback_and_review_only_direction(self):
        self.assertEqual(self.client.post("/profiles/fixture/match-preferences", json={
            "feedback_id": "invented", "dimension": "salary",
            "direction": "decrease", "request_id": "not-found",
        }).status_code, 404)
        feedback = self._post(category="BAD_SALARY", request_id="review-only")
        path = "/profiles/fixture/match-preferences"
        response = self.client.post(path, json={
            "feedback_id": feedback.json()["feedback"]["id"],
            "dimension": "salary", "direction": "review", "request_id": "no-change",
        })
        self.assertEqual(response.status_code, 422, response.text)

    def test_reusing_request_id_for_another_category_conflicts_without_mutating_rules(self):
        first = self._post(category="BAD_MATCH", request_id="same-request")
        self.assertEqual(first.status_code, 200, first.text)
        before_conflict = self._hard_rule_snapshot()

        conflict = self._post(category="GOOD_MATCH", request_id="same-request")

        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertIn("code", conflict.json().get("detail", {}))
        self.assertTrue(conflict.json()["detail"]["code"].startswith("MATCH_FEEDBACK_"))
        self.assertNotIn("same-request", conflict.text)
        self.assertEqual(self._hard_rule_snapshot(), before_conflict)

    def test_missing_and_cross_profile_objects_return_sanitized_not_found(self):
        before = self._hard_rule_snapshot()
        responses = [
            self._post(profile_id="missing-profile", request_id="private-request"),
            self._post(profile_id="other", request_id="private-request"),
            self._post(job_id="missing-job", request_id="private-request"),
        ]

        for response in responses:
            with self.subTest(status=response.status_code, body=response.text):
                self.assertEqual(response.status_code, 404)
                self.assertIn("code", response.json().get("detail", {}))
                self.assertTrue(response.json()["detail"]["code"].startswith("MATCH_FEEDBACK_"))
                self.assertNotIn("private-request", response.text)
        self.assertEqual(self._hard_rule_snapshot(), before)

    def test_invalid_payload_never_creates_feedback_or_changes_hard_rules(self):
        before = self._hard_rule_snapshot()
        invalid_payloads = [
            {},
            {"category": "INFERRED", "request_id": "invalid-1"},
            {"category": "GOOD_MATCH", "request_id": "  "},
            {"category": "GOOD_MATCH", "request_id": "invalid-2", "extra": True},
        ]

        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.client.post(self._url(), json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("invalid-", response.text)
        self.assertEqual(self._hard_rule_snapshot(), before)

    def test_saved_feedback_and_applied_preference_survive_reopen_and_stay_profile_scoped(self):
        feedback = self._post(category="BAD_SALARY", request_id="reopen-salary")
        self.assertEqual(feedback.status_code, 200, feedback.text)
        feedback_id = feedback.json()["feedback"]["id"]
        path = "/profiles/fixture/match-preferences"
        applied = self.client.post(path, json={
            "feedback_id": feedback_id, "dimension": "salary",
            "direction": "decrease", "request_id": "reopen-apply",
        })
        self.assertEqual(applied.status_code, 200, applied.text)
        preference_id = applied.json()["preference"]["id"]

        # Reopen the same database through a fresh Store and a fresh app.
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{(self.root / 'feedback.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        app = FastAPI()
        app.include_router(create_match_feedback_router(self.store))
        self.client.close()
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

        history = self.client.get(self._url())
        self.assertEqual(history.status_code, 200, history.text)
        self.assertEqual([item["id"] for item in history.json()["items"]], [feedback_id])
        self.assertEqual(history.json()["items"][0]["category"], "BAD_SALARY")
        self.assertEqual(history.json()["latest"]["id"], feedback_id)

        readback = self.client.get(path)
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["profile_id"], "fixture")
        self.assertEqual([item["id"] for item in readback.json()["items"]], [preference_id])
        self.assertEqual(readback.json()["by_dimension"]["salary"]["id"], preference_id)
        self.assertEqual(readback.json()["by_dimension"]["salary"]["direction"], "DECREASE")
        self.assertEqual(readback.json()["by_dimension"]["salary"]["feedback_id"], feedback_id)

        # A distinct, existing second profile must not be able to apply the first profile's feedback.
        audit_before = self._table_rows(m.audit)
        cross = self.client.post("/profiles/other/match-preferences", json={
            "feedback_id": feedback_id, "dimension": "salary",
            "direction": "decrease", "request_id": "cross-profile-apply",
        })
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(cross.json()["detail"]["code"], "MATCH_FEEDBACK_SCOPE_NOT_FOUND")
        self.assertNotIn("cross-profile-apply", cross.text)
        self.assertEqual(self._table_rows(m.audit), audit_before)

        other_readback = self.client.get("/profiles/other/match-preferences")
        self.assertEqual(other_readback.status_code, 200, other_readback.text)
        self.assertEqual(other_readback.json(), {
            "profile_id": "other", "items": [], "by_dimension": {},
        })
        # The original profile's applied preference is unchanged after the rejected attempt.
        self.assertEqual(self.client.get(path).json(), readback.json())


if __name__ == "__main__":
    unittest.main()
