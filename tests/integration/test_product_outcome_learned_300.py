"""Activity readback tracks learned match feedback without exposing payloads."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.matching.user_match_feedback import (
    apply_feedback_preference,
    list_feedback,
    list_feedback_preferences,
    record_feedback,
)
from tests.integration.test_spine import PROFILE


class LearnedProductOutcomeReadbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-learned-300-")
        self.root = Path(self.directory.name)
        self.database = self.root / "learned.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "other", "name": "Other Synthetic Applicant",
            "email": "other@example.invalid",
        })
        self.job = capture_manual_job(self.store, {
            "request_id": "learned-300-job",
            "title": "Backend Engineer",
            "company": "Example One",
            "description": "Build synthetic Python services.",
            "reference_url": "https://jobs.example.invalid/learned-300",
            "profile_id": "fixture",
        })["job"]
        recalculate(self.store, "fixture")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))

    def tearDown(self):
        if self.client is not None:
            self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_feedback_and_reviewed_preference_survive_reopen_in_activity_history(self):
        feedback = self.client.post(
            f"/profiles/fixture/jobs/{self.job['id']}/match-feedback",
            json={"category": "BAD_SALARY", "request_id": "private-feedback-request-300"},
        )
        self.assertEqual(feedback.status_code, 200, feedback.text)
        feedback_id = feedback.json()["feedback"]["id"]
        preference = self.client.post("/profiles/fixture/match-preferences", json={
            "feedback_id": feedback_id, "dimension": "salary",
            "direction": "decrease", "request_id": "private-preference-request-300",
        })
        self.assertEqual(preference.status_code, 200, preference.text)

        history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        body = history.json()
        feedback_event = next(
            event for event in body["events"] if event["type"] == "MATCH_FEEDBACK")
        preference_event = next(
            event for event in body["events"] if event["type"] == "MATCH_PREFERENCE_APPLIED")
        self.assertEqual(feedback_event["summary"], "Match feedback recorded: bad salary")
        self.assertEqual(feedback_event["subject"], "Backend Engineer")
        self.assertEqual(feedback_event["company"], "Example One")
        self.assertEqual(preference_event["summary"],
                         "Reviewed preference applied: less weight on salary")
        self.assertEqual(preference_event["subject"], "Backend Engineer")
        self.assertEqual(preference_event["company"], "Example One")
        self.assertNotIn("private-feedback-request-300", history.text)
        self.assertNotIn("private-preference-request-300", history.text)
        self.assertNotIn("preference_proposal", history.text)
        other = self.client.get("/profiles/other/audit-history")
        self.assertEqual(other.status_code, 200, other.text)
        self.assertFalse(any(
            event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}
            for event in other.json()["events"]))

        self.client.close()
        self.client = None
        self.store.engine.dispose()
        reopened = Store(f"sqlite:///{self.database.as_posix()}")
        reopened_client = TestClient(create_app(
            reopened, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        try:
            after_reopen = reopened_client.get("/profiles/fixture/audit-history")
            self.assertEqual(after_reopen.status_code, 200, after_reopen.text)
            self.assertEqual(after_reopen.json(), body)
        finally:
            reopened_client.close()
            reopened.engine.dispose()

    def test_legacy_and_malformed_learning_events_keep_labels_and_payloads_bounded(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="legacy-feedback-300", entity_id="fixture", action="MATCH_FEEDBACK",
                payload={"job_id": self.job["id"], "category": "GOOD_MATCH",
                         "request_id": "legacy-private-request"},
                timestamp="2026-12-28T00:00:00+00:00"))
            connection.execute(m.audit.insert().values(
                id="private-label-feedback-300", entity_id="fixture",
                action="MATCH_FEEDBACK",
                payload={
                    "job_id": self.job["id"], "category": "TOO_SENIOR",
                    "request_id": "private-label-request",
                    "subject_snapshot": {
                        "subject": "Bearer private-secret-value",
                        "company": "https://private.example/company",
                    },
                },
                timestamp="2026-12-28T00:01:00+00:00"))
            connection.execute(m.audit.insert().values(
                id="malformed-feedback-300", entity_id="fixture", action="MATCH_FEEDBACK",
                payload={"job_id": self.job["id"], "category": "PRIVATE_CATEGORY",
                         "request_id": "malformed-private-request"},
                timestamp="2026-12-28T00:02:00+00:00"))
            connection.execute(m.audit.insert().values(
                id="malformed-preference-300", entity_id="fixture",
                action="MATCH_PREFERENCE_APPLIED",
                payload={"job_id": self.job["id"], "dimension": "private-dimension",
                         "direction": "INCREASE", "request_id": "private-dimension-request"},
                timestamp="2026-12-28T00:03:00+00:00"))

        history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        events = {event["id"]: event for event in history.json()["events"]}
        legacy = events["legacy-feedback-300"]
        self.assertEqual(legacy["summary"], "Match feedback recorded: good match")
        self.assertEqual(legacy["subject"], "Historical details not recorded")
        self.assertEqual(legacy["company"], "")
        private = events["private-label-feedback-300"]
        self.assertEqual(private["summary"], "Match feedback recorded: too senior")
        self.assertEqual(private["subject"], "Details withheld")
        self.assertEqual(private["company"], "")
        self.assertNotIn("malformed-feedback-300", events)
        self.assertNotIn("malformed-preference-300", events)
        for secret in (
            "private-secret-value", "private.example", "PRIVATE_CATEGORY",
            "private-dimension", "legacy-private-request", "private-label-request",
        ):
            self.assertNotIn(secret, history.text)

    def test_service_feedback_and_preference_capture_labels_for_readback(self):
        feedback = record_feedback(
            self.store, "fixture", self.job["id"], "WRONG_LOCATION",
            "service-feedback-300")
        apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "location", "increase", "service-preference-300")
        replay = record_feedback(
            self.store, "fixture", self.job["id"], "WRONG_LOCATION",
            "service-feedback-300")
        self.assertTrue(replay["replayed"])
        history = self.client.get("/profiles/fixture/audit-history").json()["events"]
        self.assertCountEqual(
            [event["summary"] for event in history
             if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}],
            ["Reviewed preference applied: more weight on location",
             "Match feedback recorded: wrong location"],
        )

    def test_feedback_snapshot_write_path_filters_private_labels_and_replay_is_stable(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == self.job["id"]).values(
                title="Bearer private-title-token "))
            connection.execute(m.companies.update().where(
                m.companies.c.id == self.job["company_id"]).values(
                name="https://private.example/company"))
        feedback = record_feedback(
            self.store, "fixture", self.job["id"], "BAD_COMPANY",
            "private-label-feedback-write")
        first = apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "company", "decrease", "private-label-preference-write")
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == self.job["id"]).values(title="Renamed safely"))
        replay_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "BAD_COMPANY",
            "private-label-feedback-write")
        replay_preference = apply_feedback_preference(
            self.store, "fixture", feedback["feedback"]["id"],
            "company", "decrease", "private-label-preference-write")
        self.assertTrue(replay_feedback["replayed"])
        self.assertTrue(replay_preference["replayed"])
        self.assertEqual(replay_preference["preference"], first["preference"])

        history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        events = [event for event in history.json()["events"]
                  if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        self.assertEqual(len(events), 2)
        for event in events:
            self.assertEqual(event["subject"], "Details withheld")
            self.assertEqual(event["company"], "")
        for secret in (
            "private-title-token", "private.example", "private-label-feedback-write",
            "private-label-preference-write",
        ):
            self.assertNotIn(secret, history.text)

    def test_stale_feedback_replay_keeps_events_and_other_profile_history(self):
        recalculate(self.store, "other")
        fixture_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "GOOD_MATCH",
            "shared-feedback-request")
        other_feedback = record_feedback(
            self.store, "other", self.job["id"], "BAD_SALARY",
            "shared-feedback-request")
        self.assertNotEqual(
            fixture_feedback["feedback"]["id"], other_feedback["feedback"]["id"])

        # Adding an approved fact changes the fixture profile version and leaves
        # its persisted match rows stale until matching runs again.
        changed = deepcopy(self.store.profile("fixture"))
        changed["facts"] = [*changed["facts"], {
            "id": "go", "text": "Go", "kind": "skill",
            "source": "fictional-test-profile", "verified": True,
            "user_approved": True, "confidence": 100,
        }]
        self.store.save_profile(changed)
        other_history_before = self.client.get("/profiles/other/audit-history").json()
        fixture_history_before = self.client.get(
            "/profiles/fixture/audit-history").json()

        replay = record_feedback(
            self.store, "fixture", self.job["id"], "GOOD_MATCH",
            "shared-feedback-request")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["feedback"], fixture_feedback["feedback"])
        self.assertEqual(
            self.client.get("/profiles/fixture/audit-history").json(),
            fixture_history_before)
        self.assertEqual(
            self.client.get("/profiles/other/audit-history").json(),
            other_history_before)
        other_events = [event["summary"] for event in other_history_before["events"]
                        if event["type"] == "MATCH_FEEDBACK"]
        fixture_events = [event["summary"] for event in fixture_history_before["events"]
                          if event["type"] == "MATCH_FEEDBACK"]
        self.assertEqual(fixture_events, ["Match feedback recorded: good match"])
        self.assertEqual(other_events, ["Match feedback recorded: bad salary"])

        self.client.close()
        self.client = None
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        self.assertEqual(
            self.client.get("/profiles/fixture/audit-history").json(),
            fixture_history_before)
        self.assertEqual(
            self.client.get("/profiles/other/audit-history").json(),
            other_history_before)

    def test_stale_preference_replay_keeps_saved_seniority_and_other_history(self):
        recalculate(self.store, "other")
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == self.job["id"])).mappings().one()
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == self.job["id"]).values(
                attributes={**row["attributes"], "experience_level": "SENIOR"}))
        fixture_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "TOO_SENIOR",
            "shared-feedback-request")
        applied = apply_feedback_preference(
            self.store, "fixture", fixture_feedback["feedback"]["id"],
            "seniority", "increase", "shared-preference-request")
        other_feedback = record_feedback(
            self.store, "other", self.job["id"], "BAD_SALARY",
            "shared-feedback-request")
        apply_feedback_preference(
            self.store, "other", other_feedback["feedback"]["id"],
            "salary", "decrease", "shared-preference-request")
        self.assertEqual(applied["preference"]["seniority_level"], "SENIOR")
        other_history_before = self.client.get("/profiles/other/audit-history").json()
        fixture_history_before = self.client.get(
            "/profiles/fixture/audit-history").json()

        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == self.job["id"])).mappings().one()
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == self.job["id"]).values(
                attributes={**row["attributes"], "experience_level": "UNVERIFIED"}))

        replay = apply_feedback_preference(
            self.store, "fixture", fixture_feedback["feedback"]["id"],
            "seniority", "increase", "shared-preference-request")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["preference"], applied["preference"])
        self.assertEqual(replay["preference"]["seniority_level"], "SENIOR")
        self.assertEqual(
            self.client.get("/profiles/fixture/audit-history").json(),
            fixture_history_before)
        self.assertEqual(
            self.client.get("/profiles/other/audit-history").json(),
            other_history_before)
        other_events = [event["summary"] for event in other_history_before["events"]
                        if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        fixture_events = [event["summary"] for event in fixture_history_before["events"]
                          if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        self.assertCountEqual(fixture_events, [
            "Match feedback recorded: too senior",
            "Reviewed preference applied: more weight on seniority"])
        self.assertCountEqual(other_events, [
            "Match feedback recorded: bad salary",
            "Reviewed preference applied: less weight on salary"])

    def test_retried_earlier_events_keep_latest_and_reclassified_history(self):
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == self.job["id"])).mappings().one()
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == self.job["id"]).values(
                attributes={**row["attributes"], "experience_level": "SENIOR"}))
        earlier_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "TOO_SENIOR",
            "reclassified-earlier-feedback")
        earlier_preference = apply_feedback_preference(
            self.store, "fixture", earlier_feedback["feedback"]["id"],
            "seniority", "increase", "reclassified-earlier-preference")
        earlier_company = earlier_preference["preference"]["company_id"]
        self.assertEqual(earlier_preference["preference"]["seniority_level"], "SENIOR")

        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company-reclassified",
                "name": "Reclassified Employer",
                "domain": "reclassified.example.test",
            })
            row = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == self.job["id"])).mappings().one()
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == self.job["id"]).values(
                company_id="company-reclassified",
                title="Backend Engineer Reclassified",
                attributes={**row["attributes"], "experience_level": "UNVERIFIED"}))

        newer_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "TOO_SENIOR",
            "reclassified-newer-feedback")
        newer_preference = apply_feedback_preference(
            self.store, "fixture", newer_feedback["feedback"]["id"],
            "seniority", "decrease", "reclassified-newer-preference")
        self.assertEqual(
            newer_preference["preference"]["company_id"], "company-reclassified")
        self.assertIsNone(newer_preference["preference"]["seniority_level"])

        retried_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "TOO_SENIOR",
            "reclassified-earlier-feedback")
        retried_preference = apply_feedback_preference(
            self.store, "fixture", earlier_feedback["feedback"]["id"],
            "seniority", "increase", "reclassified-earlier-preference")
        self.assertTrue(retried_feedback["replayed"])
        self.assertEqual(retried_feedback["feedback"], earlier_feedback["feedback"])
        self.assertTrue(retried_preference["replayed"])
        self.assertEqual(
            retried_preference["preference"], earlier_preference["preference"])
        self.assertEqual(retried_preference["preference"]["company_id"], earlier_company)
        self.assertEqual(retried_preference["preference"]["seniority_level"], "SENIOR")

        preferences = list_feedback_preferences(self.store, "fixture")
        preference_ids = [item["id"] for item in preferences["items"]]
        self.assertEqual(len(preference_ids), 2)
        self.assertEqual(preference_ids.count(earlier_preference["preference"]["id"]), 1)
        self.assertEqual(preference_ids.count(newer_preference["preference"]["id"]), 1)
        latest_preference = preferences["by_dimension"]["seniority"]
        self.assertEqual(latest_preference["id"], newer_preference["preference"]["id"])
        self.assertEqual(latest_preference["direction"], "DECREASE")
        feedback_history = list_feedback(self.store, "fixture", self.job["id"])
        feedback_ids = [item["id"] for item in feedback_history["items"]]
        self.assertEqual(len(feedback_ids), 2)
        self.assertEqual(feedback_ids.count(earlier_feedback["feedback"]["id"]), 1)
        self.assertEqual(feedback_ids.count(newer_feedback["feedback"]["id"]), 1)
        self.assertEqual(
            feedback_history["latest"]["id"], newer_feedback["feedback"]["id"])

        history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(history.status_code, 200, history.text)
        learned = [event for event in history.json()["events"]
                   if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        self.assertEqual(len(learned), 4)
        summaries = [event["summary"] for event in learned]
        self.assertEqual(summaries.count("Match feedback recorded: too senior"), 2)
        self.assertEqual(
            summaries.count("Reviewed preference applied: more weight on seniority"), 1)
        self.assertEqual(
            summaries.count("Reviewed preference applied: less weight on seniority"), 1)
        self.assertEqual(
            {(event["subject"], event["company"]) for event in learned},
            {("Backend Engineer", "Example One"),
             ("Backend Engineer Reclassified", "Reclassified Employer")})

        self.client.close()
        self.client = None
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        reopened = self.client.get("/profiles/fixture/match-preferences")
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            reopened.json()["by_dimension"]["seniority"]["id"],
            newer_preference["preference"]["id"])
        reopened_history = self.client.get("/profiles/fixture/audit-history")
        self.assertEqual(reopened_history.status_code, 200, reopened_history.text)
        reopened_learned = [
            event for event in reopened_history.json()["events"]
            if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        self.assertEqual(reopened_learned, learned)


if __name__ == "__main__":
    unittest.main()
