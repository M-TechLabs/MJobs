"""Activity readback tracks learned match feedback without exposing payloads."""
from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.audit_history import record_job_merged
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.matching.user_match_feedback import (
    apply_feedback_preference,
    list_feedback,
    list_feedback_preferences,
    record_feedback,
)
from tests.integration import test_lever_form_review_flow as postgres_fixture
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

    def _audit_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]

    def _delete_job_rows(self, job_id):
        with self.store.engine.begin() as connection:
            posting_ids = [row[0] for row in connection.execute(
                select(m.postings.c.id).where(m.postings.c.job_id == job_id))]
            if posting_ids:
                connection.execute(delete(m.posting_snapshots).where(
                    m.posting_snapshots.c.posting_id.in_(posting_ids)))
                connection.execute(delete(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.posting_id.in_(posting_ids)))
            for table in (
                m.matches, m.source_candidate_observations,
                m.job_description_revisions, m.job_lifecycle_observations,
                m.postings, m.routes,
            ):
                connection.execute(delete(table).where(table.c.job_id == job_id))
            connection.execute(delete(m.jobs).where(m.jobs.c.id == job_id))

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

    def test_disabled_target_and_cross_profile_retry_ids_preserve_learned_history(self):
        recalculate(self.store, "other")
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "uninvolved",
            "name": "Uninvolved Synthetic Applicant",
            "email": "uninvolved@example.invalid",
        })
        earlier_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "GOOD_MATCH",
            "retry-feedback-before-disable")
        earlier_preference = apply_feedback_preference(
            self.store, "fixture", earlier_feedback["feedback"]["id"],
            "overall", "increase", "retry-preference-before-disable")
        newer_feedback = record_feedback(
            self.store, "fixture", self.job["id"], "BAD_MATCH",
            "newer-feedback-before-disable")
        newer_preference = apply_feedback_preference(
            self.store, "fixture", newer_feedback["feedback"]["id"],
            "overall", "decrease", "newer-preference-before-disable")
        other_feedback = record_feedback(
            self.store, "other", self.job["id"], "BAD_SALARY",
            "other-profile-feedback")
        apply_feedback_preference(
            self.store, "other", other_feedback["feedback"]["id"],
            "salary", "decrease", "other-profile-preference")
        fixture_history_before = self.client.get(
            "/profiles/fixture/audit-history").json()
        other_history_before = self.client.get(
            "/profiles/other/audit-history").json()

        # Disable the learned target by removing the canonical job row after its
        # dependent postings, matches and route rows; audit events stay durable.
        job_id = self.job["id"]
        with self.store.engine.begin() as connection:
            posting_ids = [row[0] for row in connection.execute(
                select(m.postings.c.id).where(m.postings.c.job_id == job_id))]
            if posting_ids:
                connection.execute(delete(m.posting_snapshots).where(
                    m.posting_snapshots.c.posting_id.in_(posting_ids)))
                connection.execute(delete(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.posting_id.in_(posting_ids)))
            for table in (
                m.matches, m.source_candidate_observations,
                m.job_description_revisions, m.job_lifecycle_observations,
                m.postings, m.routes,
            ):
                connection.execute(delete(table).where(table.c.job_id == job_id))
            connection.execute(delete(m.jobs).where(m.jobs.c.id == job_id))

        self.client.close()
        self.client = None
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        with self.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.id == job_id)).scalar_one_or_none())

        # Another profile cannot reuse the stored request ID, feedback id or
        # read another profile's learned history once the target is disabled.
        audit_before = self._audit_rows()
        cross_feedback = self.client.post(
            f"/profiles/other/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "retry-feedback-before-disable"})
        self.assertEqual(cross_feedback.status_code, 404, cross_feedback.text)
        self.assertEqual(cross_feedback.json()["detail"]["code"],
                         "MATCH_FEEDBACK_SCOPE_NOT_FOUND")
        cross_preference = self.client.post(
            "/profiles/other/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "cross-profile-retry-preference",
            })
        self.assertEqual(cross_preference.status_code, 404, cross_preference.text)
        self.assertEqual(cross_preference.json()["detail"]["code"],
                         "MATCH_FEEDBACK_SCOPE_NOT_FOUND")
        self.assertEqual(self._audit_rows(), audit_before)
        other_history = self.client.get(
            f"/profiles/other/jobs/{job_id}/match-feedback")
        self.assertEqual(other_history.status_code, 200, other_history.text)
        self.assertEqual(
            [item["id"] for item in other_history.json()["items"]],
            [other_feedback["feedback"]["id"]])
        uninvolved = self.client.get(
            f"/profiles/uninvolved/jobs/{job_id}/match-feedback")
        self.assertEqual(uninvolved.status_code, 404, uninvolved.text)

        # Historic retries under the owning profile stay exact and do not
        # replace the newer authoritative preference or duplicate history.
        retried_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "retry-feedback-before-disable"})
        self.assertEqual(retried_feedback.status_code, 200, retried_feedback.text)
        self.assertTrue(retried_feedback.json()["replayed"])
        self.assertEqual(retried_feedback.json()["feedback"]["id"],
                         earlier_feedback["feedback"]["id"])
        retried_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "retry-preference-before-disable",
            })
        self.assertEqual(retried_preference.status_code, 200, retried_preference.text)
        self.assertTrue(retried_preference.json()["replayed"])
        self.assertEqual(retried_preference.json()["preference"],
                         earlier_preference["preference"])
        self.assertEqual(retried_preference.json()["preference"]["id"],
                         earlier_preference["preference"]["id"])
        self.assertEqual(self._audit_rows(), audit_before)

        # Durable learned history remains readable without the disabled target.
        history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(history.status_code, 200, history.text)
        items = history.json()["items"]
        self.assertEqual(
            [item["id"] for item in items],
            [earlier_feedback["feedback"]["id"],
             newer_feedback["feedback"]["id"]])
        self.assertEqual(history.json()["latest"]["id"],
                         newer_feedback["feedback"]["id"])
        self.assertEqual(list_feedback(self.store, "fixture", job_id)["items"], items)
        preferences = self.client.get("/profiles/fixture/match-preferences")
        self.assertEqual(preferences.status_code, 200, preferences.text)
        self.assertEqual(
            [item["id"] for item in preferences.json()["items"]],
            [earlier_preference["preference"]["id"],
             newer_preference["preference"]["id"]])
        latest = preferences.json()["by_dimension"]["overall"]
        self.assertEqual(latest["id"], newer_preference["preference"]["id"])
        self.assertEqual(latest["direction"], "DECREASE")
        self.assertEqual(latest["category"], "BAD_MATCH")

        self.assertEqual(
            self.client.get("/profiles/fixture/audit-history").json(),
            fixture_history_before)
        self.assertEqual(
            self.client.get("/profiles/other/audit-history").json(),
            other_history_before)
        fixture_learned = [
            event for event in fixture_history_before["events"]
            if event["type"] in {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
        self.assertEqual(len(fixture_learned), 4)
        self.assertEqual({event["subject"] for event in fixture_learned},
                         {"Backend Engineer"})
        self.assertEqual({event["company"] for event in fixture_learned},
                         {"Example One"})

        # A second reopen keeps the preserved latest preference and history.
        self.client.close()
        self.client = None
        self.store.engine.dispose()
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        reopened_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(reopened_history.status_code, 200, reopened_history.text)
        self.assertEqual(reopened_history.json(), history.json())
        reopened_preferences = self.client.get(
            "/profiles/fixture/match-preferences")
        self.assertEqual(reopened_preferences.status_code, 200,
                         reopened_preferences.text)
        self.assertEqual(
            reopened_preferences.json()["by_dimension"]["overall"]["id"],
            newer_preference["preference"]["id"])

    def test_legacy_timestamp_history_preserves_truthful_order_after_removed_merge_and_reopen(self):
        recalculate(self.store, "other")
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "uninvolved",
            "name": "Uninvolved Synthetic Applicant",
            "email": "uninvolved@example.invalid",
        })
        job_id = self.job["id"]
        with self.store.engine.begin() as connection:
            record_job_merged(connection, "fixture", job_id, "merged-posting-300")
            record_job_merged(connection, "other", job_id, "merged-posting-300")
        legacy_timestamp = "2026-12-28T12:00:00Z"
        newer_timestamp = "2026-12-28T12:00:00.500000+00:00"
        with patch("services.matching.user_match_feedback.now",
                   return_value=legacy_timestamp):
            older_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "shared-history-request")
            older_preference = apply_feedback_preference(
                self.store, "fixture", older_feedback["feedback"]["id"],
                "overall", "increase", "shared-history-preference")
            other_feedback = record_feedback(
                self.store, "other", job_id, "BAD_SALARY",
                "shared-history-request")
            other_preference = apply_feedback_preference(
                self.store, "other", other_feedback["feedback"]["id"],
                "salary", "decrease", "shared-history-preference")
        with patch("services.matching.user_match_feedback.now",
                   return_value=newer_timestamp):
            newer_feedback = record_feedback(
                self.store, "fixture", job_id, "BAD_MATCH",
                "newer-history-request")
            newer_preference = apply_feedback_preference(
                self.store, "fixture", newer_feedback["feedback"]["id"],
                "overall", "decrease", "newer-history-preference")
        fixture_history_before = self.client.get(
            "/profiles/fixture/audit-history").json()
        other_history_before = self.client.get(
            "/profiles/other/audit-history").json()

        # Keep the pre-reopen page client so its later request is a stale page
        # request issued after the merged target was removed and SQLite reopened.
        stale_client = self.client
        self._delete_job_rows(job_id)
        self.store.engine.dispose()
        reopened_store = Store(f"sqlite:///{self.database.as_posix()}")
        reopened_client = TestClient(create_app(
            reopened_store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        try:
            for page, client in (("stale page", stale_client),
                                 ("reopened page", reopened_client)):
                with self.subTest(page=page):
                    fixture_history = client.get(
                        f"/profiles/fixture/jobs/{job_id}/match-feedback")
                    self.assertEqual(fixture_history.status_code, 200,
                                     fixture_history.text)
                    self.assertEqual(
                        [item["id"] for item in fixture_history.json()["items"]],
                        [older_feedback["feedback"]["id"],
                         newer_feedback["feedback"]["id"]])
                    self.assertEqual(
                        fixture_history.json()["latest"]["id"],
                        newer_feedback["feedback"]["id"])
                    other_history = client.get(
                        f"/profiles/other/jobs/{job_id}/match-feedback")
                    self.assertEqual(other_history.status_code, 200, other_history.text)
                    self.assertEqual(
                        [item["id"] for item in other_history.json()["items"]],
                        [other_feedback["feedback"]["id"]])
                    self.assertEqual(
                        other_history.json()["latest"]["id"],
                        other_feedback["feedback"]["id"])
                    fixture_preferences = client.get(
                        "/profiles/fixture/match-preferences")
                    self.assertEqual(fixture_preferences.status_code, 200,
                                     fixture_preferences.text)
                    self.assertEqual(
                        [item["id"] for item in fixture_preferences.json()["items"]],
                        [older_preference["preference"]["id"],
                         newer_preference["preference"]["id"]])
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["id"],
                        newer_preference["preference"]["id"])
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["direction"],
                        "DECREASE")
                    other_preferences = client.get("/profiles/other/match-preferences")
                    self.assertEqual(other_preferences.status_code, 200,
                                     other_preferences.text)
                    self.assertEqual(
                        [item["id"] for item in other_preferences.json()["items"]],
                        [other_preference["preference"]["id"]])
                    self.assertEqual(
                        client.get(
                            f"/profiles/uninvolved/jobs/{job_id}/match-feedback"
                        ).status_code,
                        404)
                    self.assertEqual(
                        client.get("/profiles/fixture/audit-history").json(),
                        fixture_history_before)
                    self.assertEqual(
                        client.get("/profiles/other/audit-history").json(),
                        other_history_before)

            fixture_direct = list_feedback(reopened_store, "fixture", job_id)
            self.assertEqual(
                [item["id"] for item in fixture_direct["items"]],
                [older_feedback["feedback"]["id"],
                 newer_feedback["feedback"]["id"]])
            self.assertEqual(
                fixture_direct["latest"]["id"], newer_feedback["feedback"]["id"])
            other_direct = list_feedback_preferences(reopened_store, "other")
            self.assertEqual(
                [item["id"] for item in other_direct["items"]],
                [other_preference["preference"]["id"]])
        finally:
            reopened_client.close()
            reopened_store.engine.dispose()

    def test_bounded_latest_activity_reads_preserve_parsed_order_ties_owner_scope_and_replay(self):
        recalculate(self.store, "other")
        job_id = self.job["id"]
        snapshot = {
            "subject": "Original Snapshot Role",
            "company": "Original Snapshot Co",
        }
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id.in_(["fixture", "other"])))
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                title=snapshot["subject"]))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name=snapshot["company"]))
        earlier_timestamp = "2026-12-28T11:59:59Z"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "bounded-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "bounded-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("profile-tie-b", "2026-12-28T12:00:01.000000+00:00", "GOOD_MATCH"),
                ("profile-tie-a", "2026-12-28T12:00:01Z", "BAD_MATCH"),
                ("profile-valid-new", "2026-12-28T12:00:00.500000+00:00", "BAD_SALARY"),
                ("profile-offset-new", "2026-12-28T14:00:00.500000+02:00", "WRONG_LOCATION"),
                ("profile-valid-old", "2026-12-28T12:00:00Z", "BAD_COMPANY"),
                ("profile-undated-missing", "", "NOT_INTERESTED"),
                ("profile-undated-malformed", "zzz-not-a-time", "WRONG_TECHNOLOGY"),
                ("profile-invalid-newer-a", "2026-12-28T13:00:01Z", "PRIVATE_CATEGORY"),
                ("profile-invalid-newer-b", "2026-12-28T13:00:00Z", "PRIVATE_CATEGORY"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"seeded-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other", action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "other-profile-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-01-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                title="Renamed Bounded Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Bounded Co"))

        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "profile-tie-b",
            "profile-tie-a",
            "profile-valid-new",
            "profile-offset-new",
            "profile-valid-old",
            *earlier_pair,
            "profile-undated-missing",
            "profile-undated-malformed",
        ]
        expected_feedback_ascending = [
            "profile-undated-malformed",
            "profile-undated-missing",
            earlier_feedback["feedback"]["id"],
            "profile-valid-old",
            "profile-offset-new",
            "profile-valid-new",
            "profile-tie-a",
            "profile-tie-b",
        ]

        audit_statements = []

        def capture_audit_sql(_connection, _cursor, statement, _parameters, _context,
                              _executemany):
            if "audit_events" in statement.lower():
                audit_statements.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", capture_audit_sql)
        try:
            bounded = self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 3})
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture_audit_sql)
        self.assertEqual(bounded.status_code, 200, bounded.text)
        self.assertEqual(
            [item["id"] for item in bounded.json()["events"]], expected_ids[:3])
        self.assertTrue(audit_statements)
        for statement in audit_statements:
            self.assertIn("LIMIT", statement.upper(), statement)
        for item in bounded.json()["events"]:
            self.assertEqual(
                (item["subject"], item["company"]),
                (snapshot["subject"], snapshot["company"]))

        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertNotIn("other-profile-newest",
                         [item["id"] for item in full_events])
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_PREFERENCE_APPLIED"],
            [earlier_preference["preference"]["id"]])

        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "profile-tie-b")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(other_activity.status_code, 200, other_activity.text)
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        other_feedback = self.client.get(
            f"/profiles/other/jobs/{job_id}/match-feedback")
        self.assertEqual(
            [item["id"] for item in other_feedback.json()["items"]],
            ["other-profile-newest"])

        audit_before = self._audit_rows()
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "bounded-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "bounded-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200,
                         replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        self.assertEqual(self._audit_rows(), audit_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(),
            full_activity.json(),
        )
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback"
            ).json(),
            feedback_history.json(),
        )

    def test_legacy_timestamp_ties_and_unknown_timestamps_stay_consistent_across_entry_points(self):
        recalculate(self.store, "other")
        job_id = self.job["id"]
        with self.store.engine.begin() as connection:
            record_job_merged(connection, "fixture", job_id, "tie-merged-posting")
            record_job_merged(connection, "other", job_id, "tie-merged-posting")
        tie_timestamp = "2026-12-28T12:00:00Z"
        with patch("services.matching.user_match_feedback.now",
                   return_value=tie_timestamp):
            tie_feedback_a = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH", "tie-feedback-request-a")
            tie_preference_a = apply_feedback_preference(
                self.store, "fixture", tie_feedback_a["feedback"]["id"],
                "overall", "increase", "tie-preference-request-a")
            tie_feedback_b = record_feedback(
                self.store, "fixture", job_id, "BAD_MATCH", "tie-feedback-request-b")
            tie_preference_b = apply_feedback_preference(
                self.store, "fixture", tie_feedback_b["feedback"]["id"],
                "overall", "decrease", "tie-preference-request-b")
            other_feedback = record_feedback(
                self.store, "other", job_id, "BAD_SALARY", "other-feedback-request")
            other_preference = apply_feedback_preference(
                self.store, "other", other_feedback["feedback"]["id"],
                "salary", "decrease", "other-preference-request")
        with patch("services.matching.user_match_feedback.now",
                   return_value="2026-12-28T13:00:00+00:00"):
            unknown_feedback_a = record_feedback(
                self.store, "fixture", job_id, "BAD_SALARY",
                "unknown-feedback-request-a")
            unknown_preference_a = apply_feedback_preference(
                self.store, "fixture", unknown_feedback_a["feedback"]["id"],
                "salary", "decrease", "unknown-preference-request-a")
        with patch("services.matching.user_match_feedback.now",
                   return_value="2026-12-28T14:00:00+00:00"):
            unknown_feedback_b = record_feedback(
                self.store, "fixture", job_id, "WRONG_LOCATION",
                "unknown-feedback-request-b")
            unknown_preference_b = apply_feedback_preference(
                self.store, "fixture", unknown_feedback_b["feedback"]["id"],
                "location", "increase", "unknown-preference-request-b")
        unknown_feedback_by_id = {
            unknown_feedback_a["feedback"]["id"]: (
                unknown_feedback_a, "BAD_SALARY", "unknown-feedback-request-a"),
            unknown_feedback_b["feedback"]["id"]: (
                unknown_feedback_b, "WRONG_LOCATION", "unknown-feedback-request-b"),
        }
        unknown_preference_by_id = {
            unknown_preference_a["preference"]["id"]: (
                unknown_preference_a, unknown_feedback_a["feedback"]["id"],
                "salary", "decrease", "unknown-preference-request-a"),
            unknown_preference_b["preference"]["id"]: (
                unknown_preference_b, unknown_feedback_b["feedback"]["id"],
                "location", "increase", "unknown-preference-request-b"),
        }
        unknown_feedback_ids = sorted(unknown_feedback_by_id)
        unknown_preference_ids = sorted(unknown_preference_by_id)
        malformed_timestamp = "zzz-malformed-timestamp"
        with self.store.engine.begin() as connection:
            # Give unknown-timestamp events raw text in reverse event-ID order so
            # only parsed-instant plus stable-ID ordering is deterministic.
            connection.execute(update(m.audit).where(
                m.audit.c.id == unknown_feedback_ids[0]).values(
                timestamp=malformed_timestamp))
            connection.execute(update(m.audit).where(
                m.audit.c.id == unknown_feedback_ids[1]).values(timestamp=""))
            connection.execute(update(m.audit).where(
                m.audit.c.id == unknown_preference_ids[0]).values(
                timestamp=malformed_timestamp))
            connection.execute(update(m.audit).where(
                m.audit.c.id == unknown_preference_ids[1]).values(timestamp=""))
            connection.execute(update(m.jobs).where(m.jobs.c.id == job_id).values(
                title="Renamed After Legacy Learning"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Employer"))
        tie_feedback_ids = sorted([
            tie_feedback_a["feedback"]["id"], tie_feedback_b["feedback"]["id"]])
        tie_preference_ids = sorted([
            tie_preference_a["preference"]["id"], tie_preference_b["preference"]["id"]])
        expected_feedback_order = unknown_feedback_ids + tie_feedback_ids
        expected_preference_order = unknown_preference_ids + tie_preference_ids
        expected_latest_preference = (
            tie_preference_b
            if tie_preference_b["preference"]["id"] == tie_preference_ids[-1]
            else tie_preference_a)
        valid_learning_ids = sorted(tie_feedback_ids + tie_preference_ids)
        unknown_learning_ids = sorted(unknown_feedback_ids + unknown_preference_ids)
        expected_activity_learning_ids = (
            sorted(valid_learning_ids, reverse=True)
            + sorted(unknown_learning_ids, reverse=True))

        stale_client = self.client
        self.store.engine.dispose()
        reopened_store = Store(f"sqlite:///{self.database.as_posix()}")
        reopened_client = TestClient(create_app(
            reopened_store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        try:
            for page, client in (("stale page", stale_client),
                                 ("reopened page", reopened_client)):
                with self.subTest(page=page):
                    fixture_history = client.get(
                        f"/profiles/fixture/jobs/{job_id}/match-feedback")
                    self.assertEqual(fixture_history.status_code, 200,
                                     fixture_history.text)
                    items = fixture_history.json()["items"]
                    self.assertEqual([item["id"] for item in items],
                                     expected_feedback_order)
                    self.assertEqual(
                        {item["id"]: item["created_at"] for item in items},
                        {unknown_feedback_ids[0]: malformed_timestamp,
                         unknown_feedback_ids[1]: "",
                         tie_feedback_a["feedback"]["id"]: tie_timestamp,
                         tie_feedback_b["feedback"]["id"]: tie_timestamp})
                    self.assertEqual(
                        fixture_history.json()["latest"]["id"], tie_feedback_ids[-1])
                    fixture_preferences = client.get(
                        "/profiles/fixture/match-preferences")
                    self.assertEqual(fixture_preferences.status_code, 200,
                                     fixture_preferences.text)
                    preference_items = fixture_preferences.json()["items"]
                    self.assertEqual([item["id"] for item in preference_items],
                                     expected_preference_order)
                    self.assertEqual(
                        {item["id"]: item["created_at"] for item in preference_items},
                        {unknown_preference_ids[0]: malformed_timestamp,
                         unknown_preference_ids[1]: "",
                         tie_preference_a["preference"]["id"]: tie_timestamp,
                         tie_preference_b["preference"]["id"]: tie_timestamp})
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["id"],
                        tie_preference_ids[-1])
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["direction"],
                        expected_latest_preference["preference"]["direction"])
                    other_history = client.get(
                        f"/profiles/other/jobs/{job_id}/match-feedback")
                    self.assertEqual(other_history.status_code, 200, other_history.text)
                    self.assertEqual(
                        [item["id"] for item in other_history.json()["items"]],
                        [other_feedback["feedback"]["id"]])
                    other_preferences = client.get("/profiles/other/match-preferences")
                    self.assertEqual(
                        [item["id"] for item in other_preferences.json()["items"]],
                        [other_preference["preference"]["id"]])
                    activity = client.get("/profiles/fixture/audit-history")
                    self.assertEqual(activity.status_code, 200, activity.text)
                    learned = [
                        event for event in activity.json()["events"]
                        if event["type"] in {
                            "MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
                    self.assertEqual([event["id"] for event in learned],
                                     expected_activity_learning_ids)
                    self.assertEqual(
                        {(event["subject"], event["company"]) for event in learned},
                        {("Backend Engineer", "Example One")})
                    self.assertEqual(
                        {event["id"]: event["timestamp"] for event in learned if
                         event["id"] in {unknown_feedback_ids[0],
                                         unknown_feedback_ids[1],
                                         unknown_preference_ids[0],
                                         unknown_preference_ids[1]}},
                        {unknown_feedback_ids[0]: malformed_timestamp,
                         unknown_feedback_ids[1]: "",
                         unknown_preference_ids[0]: malformed_timestamp,
                         unknown_preference_ids[1]: ""})
                    other_activity = client.get("/profiles/other/audit-history")
                    other_learned = [
                        event for event in other_activity.json()["events"]
                        if event["type"] in {
                            "MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
                    self.assertEqual(
                        [event["id"] for event in other_learned],
                        sorted([other_feedback["feedback"]["id"],
                                other_preference["preference"]["id"]], reverse=True))

            direct_feedback = list_feedback(reopened_store, "fixture", job_id)
            self.assertEqual([item["id"] for item in direct_feedback["items"]],
                             expected_feedback_order)
            self.assertEqual(direct_feedback["latest"]["id"], tie_feedback_ids[-1])
            direct_preferences = list_feedback_preferences(reopened_store, "fixture")
            self.assertEqual([item["id"] for item in direct_preferences["items"]],
                             expected_preference_order)
            self.assertEqual(
                direct_preferences["by_dimension"]["overall"]["id"],
                tie_preference_ids[-1])

            audit_before = self._audit_rows()
            unknown_timestamps = {
                unknown_feedback_ids[0]: malformed_timestamp,
                unknown_feedback_ids[1]: "",
                unknown_preference_ids[0]: malformed_timestamp,
                unknown_preference_ids[1]: "",
            }
            for feedback_id in unknown_feedback_ids:
                _, replay_category, replay_request = unknown_feedback_by_id[
                    feedback_id]
                replay_feedback = reopened_client.post(
                    f"/profiles/fixture/jobs/{job_id}/match-feedback",
                    json={"category": replay_category, "request_id": replay_request})
                self.assertEqual(replay_feedback.status_code, 200,
                                 replay_feedback.text)
                self.assertTrue(replay_feedback.json()["replayed"])
                self.assertEqual(
                    replay_feedback.json()["feedback"]["id"], feedback_id)
                self.assertEqual(
                    replay_feedback.json()["feedback"]["created_at"],
                    unknown_timestamps[feedback_id])
            for preference_id in unknown_preference_ids:
                (_, replay_feedback_id, replay_dimension, replay_direction,
                 replay_request) = unknown_preference_by_id[preference_id]
                replay_preference = reopened_client.post(
                    "/profiles/fixture/match-preferences", json={
                        "feedback_id": replay_feedback_id,
                        "dimension": replay_dimension,
                        "direction": replay_direction,
                        "request_id": replay_request,
                    })
                self.assertEqual(replay_preference.status_code, 200,
                                 replay_preference.text)
                self.assertTrue(replay_preference.json()["replayed"])
                self.assertEqual(
                    replay_preference.json()["preference"]["id"],
                    preference_id)
                self.assertEqual(
                    replay_preference.json()["preference"]["created_at"],
                    unknown_timestamps[preference_id])
            self.assertEqual(self._audit_rows(), audit_before)
        finally:
            reopened_client.close()
            reopened_store.engine.dispose()

    def test_earlier_request_replay_after_canonical_merge_and_reopen_preserves_history(self):
        recalculate(self.store, "other")
        job_id = self.job["id"]
        with self.store.engine.begin() as connection:
            record_job_merged(connection, "fixture", job_id, "merged-canonical-posting")
            record_job_merged(connection, "other", job_id, "merged-canonical-posting")
        older_timestamp = "2026-12-28T12:00:00Z"
        newer_timestamp = "2026-12-28T12:00:00.500000+00:00"
        with patch("services.matching.user_match_feedback.now",
                   return_value=older_timestamp):
            older_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "shared-history-request")
            older_preference = apply_feedback_preference(
                self.store, "fixture", older_feedback["feedback"]["id"],
                "overall", "increase", "shared-history-preference")
            other_feedback = record_feedback(
                self.store, "other", job_id, "BAD_SALARY",
                "shared-history-request")
            other_preference = apply_feedback_preference(
                self.store, "other", other_feedback["feedback"]["id"],
                "salary", "decrease", "shared-history-preference")
        with patch("services.matching.user_match_feedback.now",
                   return_value=newer_timestamp):
            newer_feedback = record_feedback(
                self.store, "fixture", job_id, "BAD_MATCH", "newer-history-request")
            newer_preference = apply_feedback_preference(
                self.store, "fixture", newer_feedback["feedback"]["id"],
                "overall", "decrease", "newer-history-preference")
        fixture_history_before = self.client.get(
            "/profiles/fixture/audit-history").json()
        other_history_before = self.client.get(
            "/profiles/other/audit-history").json()

        stale_client = self.client
        self._delete_job_rows(job_id)
        self.store.engine.dispose()
        reopened_store = Store(f"sqlite:///{self.database.as_posix()}")
        reopened_client = TestClient(create_app(
            reopened_store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        try:
            for page, client in (("stale page", stale_client),
                                 ("reopened page", reopened_client)):
                with self.subTest(page=page):
                    fixture_history = client.get(
                        f"/profiles/fixture/jobs/{job_id}/match-feedback")
                    self.assertEqual(fixture_history.status_code, 200,
                                     fixture_history.text)
                    self.assertEqual(
                        [item["id"] for item in fixture_history.json()["items"]],
                        [older_feedback["feedback"]["id"],
                         newer_feedback["feedback"]["id"]])
                    self.assertEqual(
                        fixture_history.json()["latest"]["id"],
                        newer_feedback["feedback"]["id"])
                    self.assertEqual(
                        [item["created_at"] for item in fixture_history.json()["items"]],
                        [older_timestamp, newer_timestamp])
                    fixture_preferences = client.get(
                        "/profiles/fixture/match-preferences")
                    self.assertEqual(fixture_preferences.status_code, 200,
                                     fixture_preferences.text)
                    self.assertEqual(
                        [item["id"] for item in fixture_preferences.json()["items"]],
                        [older_preference["preference"]["id"],
                         newer_preference["preference"]["id"]])
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["id"],
                        newer_preference["preference"]["id"])
                    self.assertEqual(
                        fixture_preferences.json()["by_dimension"]["overall"]["direction"],
                        "DECREASE")
                    other_history = client.get(
                        f"/profiles/other/jobs/{job_id}/match-feedback")
                    self.assertEqual(
                        [item["id"] for item in other_history.json()["items"]],
                        [other_feedback["feedback"]["id"]])
                    other_preferences = client.get("/profiles/other/match-preferences")
                    self.assertEqual(
                        [item["id"] for item in other_preferences.json()["items"]],
                        [other_preference["preference"]["id"]])
                    activity = client.get("/profiles/fixture/audit-history").json()
                    self.assertEqual(activity, fixture_history_before)
                    other_activity = client.get("/profiles/other/audit-history").json()
                    self.assertEqual(other_activity, other_history_before)
                    learned = [
                        event for event in activity["events"]
                        if event["type"] in {
                            "MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}]
                    self.assertEqual(
                        [event["id"] for event in learned
                         if event["type"] == "MATCH_FEEDBACK"],
                        [newer_feedback["feedback"]["id"],
                         older_feedback["feedback"]["id"]])
                    self.assertEqual(
                        [event["id"] for event in learned
                         if event["type"] == "MATCH_PREFERENCE_APPLIED"],
                        [newer_preference["preference"]["id"],
                         older_preference["preference"]["id"]])
                    self.assertEqual(
                        {(event["subject"], event["company"]) for event in learned},
                        {("Backend Engineer", "Example One")})

            audit_before = self._audit_rows()
            replay_feedback = reopened_client.post(
                f"/profiles/fixture/jobs/{job_id}/match-feedback",
                json={"category": "GOOD_MATCH",
                      "request_id": "shared-history-request"})
            self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
            self.assertTrue(replay_feedback.json()["replayed"])
            self.assertEqual(
                replay_feedback.json()["feedback"]["id"],
                older_feedback["feedback"]["id"])
            self.assertEqual(
                replay_feedback.json()["feedback"]["created_at"], older_timestamp)
            replay_preference = reopened_client.post(
                "/profiles/fixture/match-preferences", json={
                    "feedback_id": older_feedback["feedback"]["id"],
                    "dimension": "overall", "direction": "increase",
                    "request_id": "shared-history-preference",
                })
            self.assertEqual(replay_preference.status_code, 200,
                             replay_preference.text)
            self.assertTrue(replay_preference.json()["replayed"])
            self.assertEqual(
                replay_preference.json()["preference"],
                older_preference["preference"])
            cross_feedback = reopened_client.post(
                f"/profiles/other/jobs/{job_id}/match-feedback",
                json={"category": "GOOD_MATCH",
                      "request_id": "shared-history-request"})
            self.assertEqual(cross_feedback.status_code, 409, cross_feedback.text)
            cross_preference = reopened_client.post(
                "/profiles/other/match-preferences", json={
                    "feedback_id": older_feedback["feedback"]["id"],
                    "dimension": "overall", "direction": "increase",
                    "request_id": "shared-history-preference",
                })
            self.assertEqual(cross_preference.status_code, 404, cross_preference.text)
            self.assertEqual(self._audit_rows(), audit_before)
            final_history = reopened_client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback").json()
            self.assertEqual(
                [item["id"] for item in final_history["items"]],
                [older_feedback["feedback"]["id"],
                 newer_feedback["feedback"]["id"]])
            self.assertEqual(
                final_history["latest"]["id"], newer_feedback["feedback"]["id"])
            final_preferences = reopened_client.get(
                "/profiles/fixture/match-preferences").json()
            self.assertEqual(
                [item["id"] for item in final_preferences["items"]],
                [older_preference["preference"]["id"],
                 newer_preference["preference"]["id"]])
            self.assertEqual(
                final_preferences["by_dimension"]["overall"]["id"],
                newer_preference["preference"]["id"])
        finally:
            reopened_client.close()
            reopened_store.engine.dispose()

    def test_compact_offset_order_stays_shared_between_sqlite_activity_and_feedback(self):
        job_id = self.job["id"]
        snapshot = {"subject": "Compact Restored Role", "company": "Compact Restored Co"}
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id.in_(["fixture", "other"])))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title=snapshot["subject"]))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name=snapshot["company"]))
            for event_id, timestamp, category in (
                ("compact-hour", "2026-12-28T15:00:00+02", "BAD_COMPANY"),
                ("compact-hhmmss", "2026-12-28T15:15:15+023015", "WRONG_LOCATION"),
                ("compact-hhmm", "2026-12-28T15:10:00+0230", "BAD_SALARY"),
                ("compact-no-colon", "2026-12-28T12:30:00+0000", "GOOD_MATCH"),
                ("empty-legacy", "", "NOT_INTERESTED"),
                ("malformed-legacy", "not-a-time", "BAD_MATCH"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"sqlite-compact-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title="Renamed Compact Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Compact Co"))
        expected_desc = [
            "compact-hour",
            "compact-hhmmss",
            "compact-hhmm",
            "compact-no-colon",
            "malformed-legacy",
            "empty-legacy",
        ]
        expected_asc = list(reversed(expected_desc))
        bounded = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 2})
        self.assertEqual(bounded.status_code, 200, bounded.text)
        self.assertEqual(
            [item["id"] for item in bounded.json()["events"]], expected_desc[:2])
        full = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full.status_code, 200, full.text)
        events = full.json()["events"]
        self.assertEqual([item["id"] for item in events], expected_desc)
        self.assertEqual(
            {(item["subject"], item["company"]) for item in events},
            {(snapshot["subject"], snapshot["company"])})
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in events},
            {"compact-hour": "2026-12-28T15:00:00+02",
             "compact-hhmmss": "2026-12-28T15:15:15+023015",
             "compact-hhmm": "2026-12-28T15:10:00+0230",
             "compact-no-colon": "2026-12-28T12:30:00+0000",
             "malformed-legacy": "not-a-time",
             "empty-legacy": ""})
        feedback = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback.status_code, 200, feedback.text)
        self.assertEqual(
            [item["id"] for item in feedback.json()["items"]], expected_asc)
        self.assertEqual(feedback.json()["latest"]["id"], "compact-hour")

    def test_precision_offset_second_ties_stay_shared_between_sqlite_activity_and_feedback(self):
        job_id = self.job["id"]
        snapshot = {"subject": "Precise Restored Role", "company": "Precise Restored Co"}
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id.in_(["fixture", "other"])))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title=snapshot["subject"]))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name=snapshot["company"]))
            for event_id, timestamp, category in (
                ("precise-newer-offset",
                 "2026-12-28T14:40:00.123457+02:00", "BAD_COMPANY"),
                ("precise-newer",
                 "2026-12-28T12:40:00.1234570+00:00", "WRONG_LOCATION"),
                ("offset-seconds-tie",
                 "2026-12-28T15:10:15.123457+02:30:15", "BAD_SALARY"),
                ("zz-offset-round-up",
                 "2026-12-28T15:10:15.1234567+023015", "TOO_SENIOR"),
                ("z-precise-tie",
                 "2026-12-28T12:40:00.123456Z", "GOOD_MATCH"),
                ("offset-seconds-precise-tie",
                 "2026-12-28T15:10:15.1234564+023015", "BAD_MATCH"),
                ("older-restored",
                 "2026-12-28T13:00:00+02:30:15", "NOT_INTERESTED"),
                ("empty-legacy", "", "WRONG_TECHNOLOGY"),
                ("malformed-legacy", "not-a-time", "BAD_COMPANY"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"sqlite-precision-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title="Renamed Precise Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Precise Co"))
        expected_desc = [
            "precise-newer-offset",
            "precise-newer",
            "offset-seconds-tie",
            "zz-offset-round-up",
            "z-precise-tie",
            "offset-seconds-precise-tie",
            "older-restored",
            "malformed-legacy",
            "empty-legacy",
        ]
        expected_asc = list(reversed(expected_desc))
        for limit in (1, 2, 3, 4, 50):
            with self.subTest(limit=limit):
                bounded = self.client.get(
                    "/profiles/fixture/audit-history", params={"limit": limit})
                self.assertEqual(bounded.status_code, 200, bounded.text)
                self.assertEqual(
                    [item["id"] for item in bounded.json()["events"]],
                    expected_desc[:limit])
        full = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full.status_code, 200, full.text)
        events = full.json()["events"]
        self.assertEqual([item["id"] for item in events], expected_desc)
        self.assertEqual(
            {(item["subject"], item["company"]) for item in events},
            {(snapshot["subject"], snapshot["company"])})
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in events},
            {"precise-newer-offset": "2026-12-28T14:40:00.123457+02:00",
             "precise-newer": "2026-12-28T12:40:00.1234570+00:00",
             "offset-seconds-tie": "2026-12-28T15:10:15.123457+02:30:15",
             "zz-offset-round-up": "2026-12-28T15:10:15.1234567+023015",
             "z-precise-tie": "2026-12-28T12:40:00.123456Z",
             "offset-seconds-precise-tie":
                 "2026-12-28T15:10:15.1234564+023015",
             "older-restored": "2026-12-28T13:00:00+02:30:15",
             "malformed-legacy": "not-a-time",
             "empty-legacy": ""})
        feedback = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback.status_code, 200, feedback.text)
        self.assertEqual(
            [item["id"] for item in feedback.json()["items"]], expected_asc)
        self.assertEqual(
            feedback.json()["latest"]["id"], "precise-newer-offset")

    def test_boundary_offset_overflow_stays_unknown_across_ties_pages_and_replay(self):
        recalculate(self.store, "other")
        job_id = self.job["id"]
        snapshot = {
            "subject": "Boundary Restored Role",
            "company": "Boundary Restored Co",
        }
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id.in_(["fixture", "other"])))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title=snapshot["subject"]))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name=snapshot["company"]))
            route_id = connection.execute(select(m.routes.c.id).where(
                m.routes.c.job_id == job_id)).scalar_one()
            fixture_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == "fixture")).scalar_one()
            other_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == "other")).scalar_one()
            connection.execute(m.applications.insert().values(
                id="owned-application", job_id=job_id, route_id=route_id,
                profile_id="fixture", profile_version=fixture_version,
                state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                document_version=1, created_at="2026-12-30T00:00:00+00:00"))
            connection.execute(m.applications.insert().values(
                id="foreign-application", job_id=job_id, route_id=route_id,
                profile_id="other", profile_version=other_version,
                state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                document_version=1, created_at="2026-12-30T00:00:00+00:00"))
        earlier_timestamp = "2026-12-28T11:30:00.123457+02:30:15"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "boundary-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "boundary-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("tie-offset-z",
                 "2026-12-28T12:40:00.123457+00:00", "BAD_COMPANY"),
                ("tie-offset-plus",
                 "2026-12-28T15:10:15.123457+02:30:15", "BAD_SALARY"),
                ("tie-offset-compact",
                 "2026-12-28T15:10:15.123457+023015", "WRONG_LOCATION"),
                ("tie-offset-min",
                 "2026-12-28T08:09:45.123457-04:30:15", "TOO_SENIOR"),
                ("precision-truncated",
                 "2026-12-28T15:10:15.1234567+023015", "BAD_MATCH"),
                ("precision-truncated-tie",
                 "2026-12-28T12:40:00.1234560Z", "WRONG_TECHNOLOGY"),
                ("older-restored",
                 "2026-12-28T13:00:00+02:30:15", "NOT_INTERESTED"),
                ("zz-earlier-tie",
                 "2026-12-28T08:59:45.123457Z", "BAD_MATCH"),
                ("unknown-boundary-start",
                 "0001-01-01T00:00:00+02:00", "BAD_MATCH"),
                ("unknown-boundary-end",
                 "9999-12-31T23:59:59-02:00", "BAD_SALARY"),
                ("unknown-malformed", "not-a-time", "BAD_COMPANY"),
                ("unknown-empty", "", "NOT_INTERESTED"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"boundary-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            for index in range(1, 5):
                connection.execute(m.audit.insert().values(
                    id=f"invalid-profile-newer-{index}",
                    entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": "PRIVATE_CATEGORY",
                        "request_id": f"boundary-invalid-profile-{index}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2026-12-28T12:40:00.12348{index}Z",
                ))
            for index, timestamp in enumerate((
                "2026-12-28T12:40:00.123457+00:00",
                "2026-12-28T15:10:15.123457+02:30:15",
                "2026-12-28T08:09:45.123457-04:30:15",
            ), 1):
                connection.execute(m.audit.insert().values(
                    id=f"invalid-profile-tie-{index}",
                    entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": "PRIVATE_CATEGORY",
                        "request_id": f"boundary-invalid-tie-{index}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="owned-application-event", entity_id="owned-application",
                action="APPLICATION_SUBMITTED",
                payload={
                    "application_context": {
                        "profile_id": "fixture",
                        "application_id": "owned-application",
                        "target": "MOCK",
                    },
                    "subject_snapshot": snapshot,
                },
                timestamp="2026-12-28T15:10:15.123457+02:30:15",
            ))
            for index in range(1, 5):
                connection.execute(m.audit.insert().values(
                    id=f"foreign-context-newer-{index}",
                    entity_id="foreign-application",
                    action="APPLICATION_SUBMITTED",
                    payload={
                        "application_context": {
                            "profile_id": "fixture",
                            "application_id": "foreign-application",
                            "target": "MOCK",
                        },
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2026-12-28T12:40:00.12347{index}Z",
                ))
            for index, timestamp in enumerate((
                "2026-12-28T12:40:00.123457+00:00",
                "2026-12-28T15:10:15.123457+02:30:15",
                "2026-12-28T08:09:45.123457-04:30:15",
            ), 1):
                connection.execute(m.audit.insert().values(
                    id=f"foreign-context-tie-{index}",
                    entity_id="foreign-application",
                    action="APPLICATION_SUBMITTED",
                    payload={
                        "application_context": {
                            "profile_id": "fixture",
                            "application_id": "foreign-application",
                            "target": "MOCK",
                        },
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="invalid-owned-context-newer",
                entity_id="owned-application",
                action="APPLICATION_NOTE",
                payload={
                    "application_context": {
                        "profile_id": "other",
                        "application_id": "owned-application",
                        "target": "MOCK",
                    },
                    "subject_snapshot": snapshot,
                },
                timestamp="2026-12-28T12:40:00.12349Z",
            ))
            connection.execute(m.audit.insert().values(
                id="malformed-owned-context-newer",
                entity_id="owned-application",
                action="APPLICATION_NOTE",
                payload={
                    "application_context": "not-a-context",
                    "subject_snapshot": snapshot,
                },
                timestamp="2026-12-28T12:40:00.123499Z",
            ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other",
                action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "boundary-other-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-02-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title="Renamed Boundary Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Boundary Co"))
        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "tie-offset-z",
            "tie-offset-plus",
            "tie-offset-min",
            "tie-offset-compact",
            "owned-application-event",
            "precision-truncated-tie",
            "precision-truncated",
            "older-restored",
            "zz-earlier-tie",
            *earlier_pair,
            "unknown-malformed",
            "unknown-empty",
            "unknown-boundary-start",
            "unknown-boundary-end",
        ]
        expected_feedback_ascending = [
            "unknown-boundary-end",
            "unknown-boundary-start",
            "unknown-empty",
            "unknown-malformed",
            earlier_feedback["feedback"]["id"],
            "zz-earlier-tie",
            "older-restored",
            "precision-truncated",
            "precision-truncated-tie",
            "tie-offset-compact",
            "tie-offset-min",
            "tie-offset-plus",
            "tie-offset-z",
        ]
        for limit in (1, 2, 3, 4, 5, 7, 11, 50):
            with self.subTest(limit=limit):
                bounded = self.client.get(
                    "/profiles/fixture/audit-history", params={"limit": limit})
                self.assertEqual(bounded.status_code, 200, bounded.text)
                self.assertEqual(
                    [item["id"] for item in bounded.json()["events"]],
                    expected_ids[:limit])
        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in full_events
             if item["id"] in {
                 "tie-offset-z", "tie-offset-plus", "tie-offset-min",
                 "tie-offset-compact", "owned-application-event",
                 "precision-truncated-tie", "precision-truncated",
                 "older-restored", "zz-earlier-tie",
                 "unknown-boundary-start", "unknown-boundary-end",
                 "unknown-malformed", "unknown-empty"}},
            {"tie-offset-z": "2026-12-28T12:40:00.123457+00:00",
             "tie-offset-plus": "2026-12-28T15:10:15.123457+02:30:15",
             "tie-offset-min": "2026-12-28T08:09:45.123457-04:30:15",
             "tie-offset-compact": "2026-12-28T15:10:15.123457+023015",
             "owned-application-event":
                 "2026-12-28T15:10:15.123457+02:30:15",
             "precision-truncated-tie":
                 "2026-12-28T12:40:00.1234560Z",
             "precision-truncated":
                 "2026-12-28T15:10:15.1234567+023015",
             "older-restored": "2026-12-28T13:00:00+02:30:15",
             "zz-earlier-tie": "2026-12-28T08:59:45.123457Z",
             "unknown-boundary-start": "0001-01-01T00:00:00+02:00",
             "unknown-boundary-end": "9999-12-31T23:59:59-02:00",
             "unknown-malformed": "not-a-time",
             "unknown-empty": ""})
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        full_ids = [item["id"] for item in full_events]
        self.assertNotIn("other-profile-newest", full_ids)
        self.assertNotIn("invalid-owned-context-newer", full_ids)
        self.assertNotIn("malformed-owned-context-newer", full_ids)
        self.assertFalse(any(
            item_id.startswith(("invalid-profile-", "foreign-context-"))
            for item_id in full_ids))
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "tie-offset-z")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(other_activity.status_code, 200, other_activity.text)
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        with self.store.engine.connect() as connection:
            audit_rows_before = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "boundary-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["created_at"], earlier_timestamp)
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "boundary-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200,
                         replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        self.assertEqual(
            replay_preference.json()["preference"]["created_at"], earlier_timestamp)
        with self.store.engine.connect() as connection:
            audit_rows_after = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        self.assertEqual(audit_rows_after, audit_rows_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(), full_activity.json())
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback"
            ).json(), feedback_history.json())


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                     "Requires isolated disposable PostgreSQL")
class LearnedProductOutcomePostgresTests(unittest.TestCase):
    _new_store = postgres_fixture.LeverFormReviewPostgresFlowTests._new_store
    _drop_schema = postgres_fixture.LeverFormReviewPostgresFlowTests._drop_schema

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-learned-pg-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = self._new_store()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE), "id": "other", "name": "Other Synthetic Applicant",
            "email": "other@example.invalid",
        })
        self.job = capture_manual_job(self.store, {
            "request_id": "learned-pg-job",
            "title": "Backend Engineer",
            "company": "Example One",
            "description": "Build synthetic Python services.",
            "reference_url": "https://jobs.example.invalid/learned-pg",
            "profile_id": "fixture",
        })["job"]
        recalculate(self.store, "fixture")
        recalculate(self.store, "other")
        self.snapshot = {
            "subject": "Legacy Pg Role",
            "company": "Legacy Pg Co",
        }
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id.in_(["fixture", "other"])))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == self.job["id"]).values(
                title=self.snapshot["subject"]))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name=self.snapshot["company"]))
            route_id = connection.execute(select(m.routes.c.id).where(
                m.routes.c.job_id == self.job["id"])).scalar_one()
            other_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == "other")).scalar_one()
            connection.execute(m.applications.insert().values(
                id="foreign-application", job_id=self.job["id"], route_id=route_id,
                profile_id="other", profile_version=other_version, state="PREPARED",
                target="MOCK", fact_ids=[], trace=[], document_version=1,
                created_at="2026-12-30T00:00:00+00:00"))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE"))
        self.addCleanup(self.client.close)

    def test_bounded_activity_orders_legacy_precise_offset_empty_and_owner_rows(self):
        job_id = self.job["id"]
        snapshot = self.snapshot
        earlier_timestamp = "2026-12-28T11:00:00Z"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH", "pg-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "pg-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("pg-precise-old", "2026-12-28T12:30:00.123456+00:00", "GOOD_MATCH"),
                ("pg-precise-new", "2026-12-28T12:30:00.123457+00:00", "BAD_MATCH"),
                ("pg-offset-same-instant", "2026-12-28T14:30:00.123457+02:00", "BAD_SALARY"),
                ("pg-offset-no-colon", "2026-12-28T12:45:00+0000", "WRONG_LOCATION"),
                ("pg-offset-hour", "2026-12-28T14:50:00+02", "BAD_COMPANY"),
                ("pg-empty", "", "NOT_INTERESTED"),
                ("pg-malformed", "not-a-time", "WRONG_TECHNOLOGY"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"pg-seeded-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="pg-foreign-owner-newest", entity_id="foreign-application",
                action="APPLICATION_SUBMITTED",
                payload={
                    "application_context": {
                        "profile_id": "fixture",
                        "application_id": "foreign-application",
                        "target": "MOCK",
                    },
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-01-01T00:00:00+00:00",
            ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other", action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "pg-other-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-02-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title="Renamed Pg Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Pg Co"))
        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "pg-offset-hour",
            "pg-offset-no-colon",
            "pg-precise-new",
            "pg-offset-same-instant",
            "pg-precise-old",
            *earlier_pair,
            "pg-malformed",
            "pg-empty",
        ]
        expected_feedback_ascending = [
            "pg-empty",
            "pg-malformed",
            earlier_feedback["feedback"]["id"],
            "pg-precise-old",
            "pg-offset-same-instant",
            "pg-precise-new",
            "pg-offset-no-colon",
            "pg-offset-hour",
        ]
        bounded = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 3})
        self.assertEqual(bounded.status_code, 200, bounded.text)
        self.assertEqual(
            [item["id"] for item in bounded.json()["events"]], expected_ids[:3])
        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in full_events
             if item["id"] in {
                 "pg-precise-old", "pg-precise-new", "pg-offset-same-instant",
                 "pg-offset-no-colon", "pg-offset-hour", "pg-empty", "pg-malformed"}},
            {"pg-precise-old": "2026-12-28T12:30:00.123456+00:00",
             "pg-precise-new": "2026-12-28T12:30:00.123457+00:00",
             "pg-offset-same-instant": "2026-12-28T14:30:00.123457+02:00",
             "pg-offset-no-colon": "2026-12-28T12:45:00+0000",
             "pg-offset-hour": "2026-12-28T14:50:00+02",
             "pg-empty": "",
             "pg-malformed": "not-a-time"})
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        self.assertNotIn("pg-foreign-owner-newest",
                         [item["id"] for item in full_events])
        self.assertNotIn("other-profile-newest",
                         [item["id"] for item in full_events])
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "pg-offset-hour")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(other_activity.status_code, 200, other_activity.text)
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        with self.store.engine.connect() as connection:
            audit_rows_before = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH", "request_id": "pg-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "pg-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200, replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        with self.store.engine.connect() as connection:
            audit_rows_after = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        self.assertEqual(audit_rows_after, audit_rows_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(), full_activity.json())

    def test_multiple_bounded_pages_keep_compact_offset_order_and_skip_foreign_application_context(self):
        job_id = self.job["id"]
        snapshot = self.snapshot
        with self.store.engine.begin() as connection:
            route_id = connection.execute(select(m.routes.c.id).where(
                m.routes.c.job_id == job_id)).scalar_one()
            fixture_version = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == "fixture")).scalar_one()
            connection.execute(m.applications.insert().values(
                id="owned-application", job_id=job_id, route_id=route_id,
                profile_id="fixture", profile_version=fixture_version,
                state="PREPARED", target="MOCK", fact_ids=[], trace=[],
                document_version=1, created_at="2026-12-30T00:00:00+00:00"))
        earlier_timestamp = "2026-12-28T11:00:00+0000"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "pg-multipage-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "pg-multipage-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("compact-hour", "2026-12-28T15:00:00+02", "BAD_COMPANY"),
                ("compact-hhmmss", "2026-12-28T15:15:15+023015", "WRONG_LOCATION"),
                ("compact-hhmm", "2026-12-28T15:10:00+0230", "BAD_SALARY"),
                ("compact-no-colon", "2026-12-28T12:30:00+0000", "GOOD_MATCH"),
                ("precise-offset", "2026-12-28T14:20:00.123456+02:00", "TOO_SENIOR"),
                ("empty-legacy", "", "NOT_INTERESTED"),
                ("malformed-legacy", "not-a-time", "WRONG_TECHNOLOGY"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"pg-multipage-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="owned-application-event", entity_id="owned-application",
                action="APPLICATION_SUBMITTED",
                payload={
                    "application_context": {
                        "profile_id": "fixture",
                        "application_id": "owned-application",
                        "target": "MOCK",
                    },
                    "subject_snapshot": snapshot,
                },
                timestamp="2026-12-28T12:10:00+0000",
            ))
            for index in range(1, 9):
                connection.execute(m.audit.insert().values(
                    id=f"foreign-owner-newest-{index}",
                    entity_id="foreign-application",
                    action="APPLICATION_SUBMITTED",
                    payload={
                        "application_context": {
                            "profile_id": "fixture",
                            "application_id": "foreign-application",
                            "target": "MOCK",
                        },
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2027-01-01T00:00:0{index}+00:00",
                ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other",
                action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "pg-multipage-other-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-02-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(title="Renamed Pg Multi Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Pg Multi Co"))
        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "compact-hour",
            "compact-hhmmss",
            "compact-hhmm",
            "compact-no-colon",
            "precise-offset",
            "owned-application-event",
            *earlier_pair,
            "malformed-legacy",
            "empty-legacy",
        ]
        expected_feedback_ascending = [
            "empty-legacy",
            "malformed-legacy",
            earlier_feedback["feedback"]["id"],
            "precise-offset",
            "compact-no-colon",
            "compact-hhmm",
            "compact-hhmmss",
            "compact-hour",
        ]
        for limit in (2, 6):
            with self.subTest(limit=limit):
                bounded = self.client.get(
                    "/profiles/fixture/audit-history", params={"limit": limit})
                self.assertEqual(bounded.status_code, 200, bounded.text)
                self.assertEqual(
                    [item["id"] for item in bounded.json()["events"]],
                    expected_ids[:limit])
        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in full_events
             if item["id"] in {
                 "compact-hour", "compact-hhmmss", "compact-hhmm",
                 "compact-no-colon", "precise-offset", "owned-application-event",
                 "empty-legacy", "malformed-legacy"}},
            {"compact-hour": "2026-12-28T15:00:00+02",
             "compact-hhmmss": "2026-12-28T15:15:15+023015",
             "compact-hhmm": "2026-12-28T15:10:00+0230",
             "compact-no-colon": "2026-12-28T12:30:00+0000",
             "precise-offset": "2026-12-28T14:20:00.123456+02:00",
             "owned-application-event": "2026-12-28T12:10:00+0000",
             "empty-legacy": "",
             "malformed-legacy": "not-a-time"})
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        full_ids = [item["id"] for item in full_events]
        self.assertNotIn("other-profile-newest", full_ids)
        self.assertFalse(any(item_id.startswith("foreign-owner-newest-")
                             for item_id in full_ids))
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "compact-hour")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        with self.store.engine.connect() as connection:
            audit_rows_before = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "pg-multipage-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["created_at"], earlier_timestamp)
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "pg-multipage-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200,
                         replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        self.assertEqual(
            replay_preference.json()["preference"]["created_at"], earlier_timestamp)
        with self.store.engine.connect() as connection:
            audit_rows_after = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        self.assertEqual(audit_rows_after, audit_rows_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(), full_activity.json())
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback"
            ).json(), feedback_history.json())

    def test_precision_offset_second_ties_and_restored_history_stay_parsed_order(self):
        job_id = self.job["id"]
        snapshot = self.snapshot
        earlier_timestamp = "2026-12-28T09:00:00+02:30:15"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "pg-precision-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "pg-precision-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("precise-newer-offset",
                 "2026-12-28T14:40:00.123457+02:00", "BAD_COMPANY"),
                ("precise-newer",
                 "2026-12-28T12:40:00.1234570+00:00", "WRONG_LOCATION"),
                ("offset-seconds-tie",
                 "2026-12-28T15:10:15.123457+02:30:15", "BAD_SALARY"),
                ("zz-offset-round-up",
                 "2026-12-28T15:10:15.1234567+023015", "TOO_SENIOR"),
                ("z-precise-tie",
                 "2026-12-28T12:40:00.123456Z", "GOOD_MATCH"),
                ("offset-seconds-precise-tie",
                 "2026-12-28T15:10:15.1234564+023015", "BAD_MATCH"),
                ("older-restored",
                 "2026-12-28T13:00:00+02:30:15", "NOT_INTERESTED"),
                ("empty-legacy", "", "WRONG_TECHNOLOGY"),
                ("malformed-legacy", "not-a-time", "BAD_COMPANY"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"pg-precision-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            for index in (1, 2):
                connection.execute(m.audit.insert().values(
                    id=f"invalid-profile-newer-{index}",
                    entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": "PRIVATE_CATEGORY",
                        "request_id": f"pg-precision-invalid-{index}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2026-12-28T12:40:00.12345{7 + index}Z",
                ))
            connection.execute(m.audit.insert().values(
                id="foreign-owner-newest", entity_id="foreign-application",
                action="APPLICATION_SUBMITTED",
                payload={
                    "application_context": {
                        "profile_id": "fixture",
                        "application_id": "foreign-application",
                        "target": "MOCK",
                    },
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-01-01T00:00:00+00:00",
            ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other",
                action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "pg-precision-other-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-02-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(
                title="Renamed Pg Precision Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Pg Precision Co"))
        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "precise-newer-offset",
            "precise-newer",
            "offset-seconds-tie",
            "zz-offset-round-up",
            "z-precise-tie",
            "offset-seconds-precise-tie",
            "older-restored",
            *earlier_pair,
            "malformed-legacy",
            "empty-legacy",
        ]
        expected_feedback_ascending = [
            "empty-legacy",
            "malformed-legacy",
            earlier_feedback["feedback"]["id"],
            "older-restored",
            "offset-seconds-precise-tie",
            "z-precise-tie",
            "zz-offset-round-up",
            "offset-seconds-tie",
            "precise-newer",
            "precise-newer-offset",
        ]
        for limit in (1, 2, 3, 4, 5, 7, 50):
            with self.subTest(limit=limit):
                bounded = self.client.get(
                    "/profiles/fixture/audit-history", params={"limit": limit})
                self.assertEqual(bounded.status_code, 200, bounded.text)
                self.assertEqual(
                    [item["id"] for item in bounded.json()["events"]],
                    expected_ids[:limit])
        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in full_events
             if item["id"] in {
                 "precise-newer-offset", "precise-newer",
                 "offset-seconds-tie", "zz-offset-round-up",
                 "z-precise-tie", "offset-seconds-precise-tie",
                 "older-restored", "empty-legacy", "malformed-legacy"}},
            {"precise-newer-offset": "2026-12-28T14:40:00.123457+02:00",
             "precise-newer": "2026-12-28T12:40:00.1234570+00:00",
             "offset-seconds-tie": "2026-12-28T15:10:15.123457+02:30:15",
             "zz-offset-round-up": "2026-12-28T15:10:15.1234567+023015",
             "z-precise-tie": "2026-12-28T12:40:00.123456Z",
             "offset-seconds-precise-tie":
                 "2026-12-28T15:10:15.1234564+023015",
             "older-restored": "2026-12-28T13:00:00+02:30:15",
             "empty-legacy": "",
             "malformed-legacy": "not-a-time"})
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        full_ids = [item["id"] for item in full_events]
        self.assertNotIn("foreign-owner-newest", full_ids)
        self.assertNotIn("other-profile-newest", full_ids)
        self.assertFalse(any(item_id.startswith("invalid-profile-newer-")
                             for item_id in full_ids))
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "precise-newer-offset")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(other_activity.status_code, 200, other_activity.text)
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        with self.store.engine.connect() as connection:
            audit_rows_before = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "pg-precision-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["created_at"], earlier_timestamp)
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "pg-precision-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200,
                         replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        self.assertEqual(
            replay_preference.json()["preference"]["created_at"], earlier_timestamp)
        with self.store.engine.connect() as connection:
            audit_rows_after = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        self.assertEqual(audit_rows_after, audit_rows_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(), full_activity.json())
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback"
            ).json(), feedback_history.json())

    def test_boundary_offset_overflow_stays_unknown_across_ties_pages_and_replay(self):
        job_id = self.job["id"]
        snapshot = self.snapshot
        earlier_timestamp = "2026-12-28T11:30:00.123457+02:30:15"
        with patch("services.matching.user_match_feedback.now",
                   return_value=earlier_timestamp):
            earlier_feedback = record_feedback(
                self.store, "fixture", job_id, "GOOD_MATCH",
                "pg-boundary-earlier-feedback")
            earlier_preference = apply_feedback_preference(
                self.store, "fixture", earlier_feedback["feedback"]["id"],
                "overall", "increase", "pg-boundary-earlier-preference")
        with self.store.engine.begin() as connection:
            for event_id, timestamp, category in (
                ("tie-offset-z",
                 "2026-12-28T12:40:00.123457+00:00", "BAD_COMPANY"),
                ("tie-offset-plus",
                 "2026-12-28T15:10:15.123457+02:30:15", "BAD_SALARY"),
                ("tie-offset-min",
                 "2026-12-28T08:09:45.123457-04:30:15", "TOO_SENIOR"),
                ("tie-offset-compact",
                 "2026-12-28T15:10:15.123457+023015", "WRONG_LOCATION"),
                ("precision-truncated",
                 "2026-12-28T15:10:15.1234567+023015", "BAD_MATCH"),
                ("precision-truncated-tie",
                 "2026-12-28T12:40:00.1234560Z", "WRONG_TECHNOLOGY"),
                ("older-restored",
                 "2026-12-28T13:00:00+02:30:15", "NOT_INTERESTED"),
                ("zz-earlier-tie",
                 "2026-12-28T08:59:45.123457Z", "BAD_MATCH"),
                ("unknown-boundary-start",
                 "0001-01-01T00:00:00+02:00", "BAD_MATCH"),
                ("unknown-boundary-end",
                 "9999-12-31T23:59:59-02:00", "BAD_SALARY"),
                ("unknown-malformed", "not-a-time", "BAD_COMPANY"),
                ("unknown-empty", "", "NOT_INTERESTED"),
            ):
                connection.execute(m.audit.insert().values(
                    id=event_id, entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": category,
                        "request_id": f"pg-boundary-{event_id}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            for index in range(1, 5):
                connection.execute(m.audit.insert().values(
                    id=f"invalid-profile-newer-{index}",
                    entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": "PRIVATE_CATEGORY",
                        "request_id": f"pg-boundary-invalid-profile-{index}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2026-12-28T12:40:00.12348{index}Z",
                ))
            for index, timestamp in enumerate((
                "2026-12-28T12:40:00.123457+00:00",
                "2026-12-28T15:10:15.123457+02:30:15",
                "2026-12-28T08:09:45.123457-04:30:15",
            ), 1):
                connection.execute(m.audit.insert().values(
                    id=f"invalid-profile-tie-{index}",
                    entity_id="fixture", action="MATCH_FEEDBACK",
                    payload={
                        "job_id": job_id, "category": "PRIVATE_CATEGORY",
                        "request_id": f"pg-boundary-invalid-tie-{index}",
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            for index in range(1, 5):
                connection.execute(m.audit.insert().values(
                    id=f"foreign-context-newer-{index}",
                    entity_id="foreign-application",
                    action="APPLICATION_SUBMITTED",
                    payload={
                        "application_context": {
                            "profile_id": "fixture",
                            "application_id": "foreign-application",
                            "target": "MOCK",
                        },
                        "subject_snapshot": snapshot,
                    },
                    timestamp=f"2026-12-28T12:40:00.12347{index}Z",
                ))
            for index, timestamp in enumerate((
                "2026-12-28T12:40:00.123457+00:00",
                "2026-12-28T15:10:15.123457+02:30:15",
                "2026-12-28T08:09:45.123457-04:30:15",
            ), 1):
                connection.execute(m.audit.insert().values(
                    id=f"foreign-context-tie-{index}",
                    entity_id="foreign-application",
                    action="APPLICATION_SUBMITTED",
                    payload={
                        "application_context": {
                            "profile_id": "fixture",
                            "application_id": "foreign-application",
                            "target": "MOCK",
                        },
                        "subject_snapshot": snapshot,
                    },
                    timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="other-profile-newest", entity_id="other",
                action="MATCH_FEEDBACK",
                payload={
                    "job_id": job_id, "category": "BAD_SALARY",
                    "request_id": "pg-boundary-other-request",
                    "subject_snapshot": snapshot,
                },
                timestamp="2027-02-01T00:00:00+00:00",
            ))
            connection.execute(update(m.jobs).where(
                m.jobs.c.id == job_id).values(
                title="Renamed Pg Boundary Role"))
            connection.execute(update(m.companies).where(
                m.companies.c.id == self.job["company_id"]).values(
                name="Renamed Pg Boundary Co"))
        earlier_pair = sorted([
            earlier_feedback["feedback"]["id"],
            earlier_preference["preference"]["id"],
        ], reverse=True)
        expected_ids = [
            "tie-offset-z",
            "tie-offset-plus",
            "tie-offset-min",
            "tie-offset-compact",
            "precision-truncated-tie",
            "precision-truncated",
            "older-restored",
            "zz-earlier-tie",
            *earlier_pair,
            "unknown-malformed",
            "unknown-empty",
            "unknown-boundary-start",
            "unknown-boundary-end",
        ]
        expected_feedback_ascending = [
            "unknown-boundary-end",
            "unknown-boundary-start",
            "unknown-empty",
            "unknown-malformed",
            earlier_feedback["feedback"]["id"],
            "zz-earlier-tie",
            "older-restored",
            "precision-truncated",
            "precision-truncated-tie",
            "tie-offset-compact",
            "tie-offset-min",
            "tie-offset-plus",
            "tie-offset-z",
        ]
        for limit in (1, 2, 3, 4, 5, 7, 11, 50):
            with self.subTest(limit=limit):
                bounded = self.client.get(
                    "/profiles/fixture/audit-history", params={"limit": limit})
                self.assertEqual(bounded.status_code, 200, bounded.text)
                self.assertEqual(
                    [item["id"] for item in bounded.json()["events"]],
                    expected_ids[:limit])
        full_activity = self.client.get(
            "/profiles/fixture/audit-history", params={"limit": 50})
        self.assertEqual(full_activity.status_code, 200, full_activity.text)
        full_events = full_activity.json()["events"]
        self.assertEqual([item["id"] for item in full_events], expected_ids)
        self.assertEqual(
            {item["id"]: item["timestamp"] for item in full_events
             if item["id"] in {
                 "tie-offset-z", "tie-offset-plus", "tie-offset-min",
                 "tie-offset-compact", "precision-truncated-tie",
                 "precision-truncated", "older-restored", "zz-earlier-tie",
                 "unknown-boundary-start", "unknown-boundary-end",
                 "unknown-malformed", "unknown-empty"}},
            {"tie-offset-z": "2026-12-28T12:40:00.123457+00:00",
             "tie-offset-plus": "2026-12-28T15:10:15.123457+02:30:15",
             "tie-offset-min": "2026-12-28T08:09:45.123457-04:30:15",
             "tie-offset-compact": "2026-12-28T15:10:15.123457+023015",
             "precision-truncated-tie":
                 "2026-12-28T12:40:00.1234560Z",
             "precision-truncated":
                 "2026-12-28T15:10:15.1234567+023015",
             "older-restored": "2026-12-28T13:00:00+02:30:15",
             "zz-earlier-tie": "2026-12-28T08:59:45.123457Z",
             "unknown-boundary-start": "0001-01-01T00:00:00+02:00",
             "unknown-boundary-end": "9999-12-31T23:59:59-02:00",
             "unknown-malformed": "not-a-time",
             "unknown-empty": ""})
        self.assertEqual(
            {(item["subject"], item["company"]) for item in full_events},
            {(snapshot["subject"], snapshot["company"])})
        full_ids = [item["id"] for item in full_events]
        self.assertNotIn("other-profile-newest", full_ids)
        self.assertFalse(any(
            item_id.startswith(("invalid-profile-", "foreign-context-"))
            for item_id in full_ids))
        self.assertEqual(
            [item["id"] for item in full_events
             if item["type"] == "MATCH_FEEDBACK"],
            list(reversed(expected_feedback_ascending)))
        feedback_history = self.client.get(
            f"/profiles/fixture/jobs/{job_id}/match-feedback")
        self.assertEqual(feedback_history.status_code, 200, feedback_history.text)
        self.assertEqual(
            [item["id"] for item in feedback_history.json()["items"]],
            expected_feedback_ascending)
        self.assertEqual(
            feedback_history.json()["latest"]["id"], "tie-offset-z")
        other_activity = self.client.get(
            "/profiles/other/audit-history", params={"limit": 1})
        self.assertEqual(other_activity.status_code, 200, other_activity.text)
        self.assertEqual(
            [item["id"] for item in other_activity.json()["events"]],
            ["other-profile-newest"])
        with self.store.engine.connect() as connection:
            audit_rows_before = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        replay_feedback = self.client.post(
            f"/profiles/fixture/jobs/{job_id}/match-feedback",
            json={"category": "GOOD_MATCH",
                  "request_id": "pg-boundary-earlier-feedback"})
        self.assertEqual(replay_feedback.status_code, 200, replay_feedback.text)
        self.assertTrue(replay_feedback.json()["replayed"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["id"],
            earlier_feedback["feedback"]["id"])
        self.assertEqual(
            replay_feedback.json()["feedback"]["created_at"], earlier_timestamp)
        replay_preference = self.client.post(
            "/profiles/fixture/match-preferences", json={
                "feedback_id": earlier_feedback["feedback"]["id"],
                "dimension": "overall", "direction": "increase",
                "request_id": "pg-boundary-earlier-preference",
            })
        self.assertEqual(replay_preference.status_code, 200,
                         replay_preference.text)
        self.assertTrue(replay_preference.json()["replayed"])
        self.assertEqual(
            replay_preference.json()["preference"],
            earlier_preference["preference"])
        self.assertEqual(
            replay_preference.json()["preference"]["created_at"], earlier_timestamp)
        with self.store.engine.connect() as connection:
            audit_rows_after = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id)).mappings()]
        self.assertEqual(audit_rows_after, audit_rows_before)
        self.assertEqual(
            self.client.get(
                "/profiles/fixture/audit-history", params={"limit": 50}
            ).json(), full_activity.json())
        self.assertEqual(
            self.client.get(
                f"/profiles/fixture/jobs/{job_id}/match-feedback"
            ).json(), feedback_history.json())


if __name__ == "__main__":
    unittest.main()
