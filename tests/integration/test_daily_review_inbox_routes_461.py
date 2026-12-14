"""Synthetic API tests for the isolated daily review inbox route factory."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.daily_review_inbox import record_review_decision as persist_daily_review_decision
from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
from packages.persistence import models as m
from packages.persistence.store import Store


NOW = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)
DAY = "2026-12-14"
ZONE = "America/Chicago"


class DailyReviewInboxRouteTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-daily-review-inbox-")
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'inbox.sqlite').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({"id": "profile-a", "name": "Fixture A",
                                 "email": "a@example.invalid", "facts": [], "answers": []})
        self.store.save_profile({"id": "profile-b", "name": "Fixture B",
                                 "email": "b@example.invalid", "facts": [], "answers": []})
        self.store.save_profile({"id": "profile-empty", "name": "Fixture Empty",
                                 "email": "empty@example.invalid", "facts": [], "answers": []})
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": "company-1", "name": "Fixture Employer", "domain": "example.invalid",
                "parent_company_id": None, "relationship_type": None,
            })
            connection.execute(m.jobs.insert(), {
                "id": "job-1", "company_id": "company-1", "requisition": "req-1",
                "title": "Systems Engineer", "description": "Synthetic role description",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {"first_matched_at": "2026-12-14T15:00:00Z"},
            })
            connection.execute(m.routes.insert(), {
                "id": "route-1", "job_id": "job-1", "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": "req-1",
                "url": "https://jobs.example.invalid/job-1",
            })
            connection.execute(m.postings.insert(), {
                "id": "posting-1", "job_id": "job-1", "source": "Fixture Board",
                "source_job_id": "source-job-1", "source_url": "https://jobs.example.invalid/job-1",
                "application_url": "https://jobs.example.invalid/job-1",
                "raw": {"posted_at": "2026-12-14"}, "fetched_at": "2026-12-14T14:00:00Z",
            })
            for profile_id in ("profile-a", "profile-b"):
                profile = self.store.profile(profile_id)
                connection.execute(m.matches.insert(), {
                    "id": f"match-{profile_id}", "job_id": "job-1", "profile_id": profile_id,
                    "profile_version": profile["version"], "score": 80,
                    "missing": ["salary not provided"],
                    "components": {"matched": ["Python matches approved evidence"]},
                })
        self._mount()
        self.before_state = self._application_and_operation_state()

    def _mount(self):
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: NOW,
        ))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _application_and_operation_state(self):
        with self.store.engine.connect() as connection:
            applications = [tuple(row) for row in connection.execute(
                select(m.applications.c.id, m.applications.c.profile_id,
                       m.applications.c.job_id).order_by(m.applications.c.id))]
            operations = [tuple(row) for row in connection.execute(
                select(m.operations.c.id, m.operations.c.kind, m.operations.c.entity_id)
                .order_by(m.operations.c.id))]
        return applications, operations

    def _decision_event_state(self):
        with self.store.engine.connect() as connection:
            return [tuple(row) for row in connection.execute(
                select(m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload,
                       m.audit.c.timestamp).where(
                    m.audit.c.action == "DAILY_REVIEW_DECISION",
                ).order_by(m.audit.c.id))]

    def _get(self, profile_id):
        return self.client.get(f"/profiles/{profile_id}/daily-review-inbox", params={
            "day": DAY, "timezone": ZONE, "limit": 25,
        })

    def _decision(self, profile_id, *, status="REVIEWED", request_id="review-1",
                  profile_version=None, job_id="job-1", snooze_until=None):
        if profile_version is None:
            profile_version = self.store.profile(profile_id)["version"]
        body = {
            "status": status,
            "request_id": request_id,
            "expected_profile_version": profile_version,
            "day": DAY,
            "timezone": ZONE,
        }
        if snooze_until is not None:
            body["snooze_until"] = snooze_until
        return self.client.put(
            f"/profiles/{profile_id}/daily-review-inbox/{job_id}/decision", json=body,
        )

    def _assert_no_application_or_operation_side_effect(self):
        self.assertEqual(self._application_and_operation_state(), self.before_state)
        self.assertEqual(self.before_state, ([], []))

    def test_profile_scoped_get_and_empty_batch_are_stable(self):
        first = self._get("profile-a")
        second = self._get("profile-a")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json(), second.json())
        payload = first.json()
        self.assertEqual(payload["profile_version"], self.store.profile("profile-a")["version"])
        self.assertEqual([item["job_id"] for item in payload["items"]], ["job-1"])
        self.assertEqual(payload["items"][0]["source_evidence"], [{
            "source": "Fixture Board", "url": "https://jobs.example.invalid/job-1",
            "posted_at": "2026-12-14",
        }])
        self.assertEqual(payload["items"][0]["match_rationale"], ["Python matches approved evidence"])

        empty_first = self._get("profile-empty")
        empty_second = self._get("profile-empty")
        self.assertEqual(empty_first.status_code, 200, empty_first.text)
        self.assertEqual(empty_first.json(), empty_second.json())
        self.assertEqual(empty_first.json()["items"], [])
        self.assertFalse(empty_first.json()["has_more"])
        self._assert_no_application_or_operation_side_effect()

    def test_decision_replay_conflict_scope_and_database_reopen(self):
        selected = self._get("profile-a")
        self.assertEqual(selected.status_code, 200, selected.text)
        version = selected.json()["profile_version"]

        first = self._decision("profile-a", profile_version=version)
        replay = self._decision("profile-a", profile_version=version)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(first.json()["status"], "REVIEWED")
        conflict = self._decision("profile-a", status="SNOOZED", profile_version=version,
                                  snooze_until="2026-12-15T06:00:00Z")
        self.assertEqual(conflict.status_code, 409, conflict.text)

        profile_a = self._get("profile-a").json()
        profile_b = self._get("profile-b").json()
        self.assertEqual(profile_a["items"], [])
        self.assertEqual([item["job_id"] for item in profile_b["items"]], ["job-1"])
        snoozed = self._decision("profile-b", status="SNOOZED", request_id="snooze-b",
                                 snooze_until="2026-12-15T06:00:00Z")
        snooze_replay = self._decision("profile-b", status="SNOOZED", request_id="snooze-b",
                                       snooze_until="2026-12-15T06:00:00Z")
        self.assertEqual(snoozed.status_code, 200, snoozed.text)
        self.assertEqual(snooze_replay.status_code, 200, snooze_replay.text)
        self.assertEqual(snoozed.json(), snooze_replay.json())
        self.assertEqual(snoozed.json()["status"], "SNOOZED")
        self.assertEqual(self._get("profile-b").json()["items"], [])

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self._mount()
        self.assertEqual(self._get("profile-a").json()["items"], [])
        self.assertEqual(self._get("profile-b").json()["items"], [])
        self.assertEqual(self._decision("profile-a", profile_version=version).status_code, 200)
        self._assert_no_application_or_operation_side_effect()

    def test_foreign_ineligible_stale_and_invalid_decisions_are_refused_without_writes(self):
        selected = self._get("profile-a")
        self.assertEqual(selected.status_code, 200, selected.text)
        version = selected.json()["profile_version"]

        foreign = self._decision("profile-empty", profile_version=self.store.profile("profile-empty")["version"])
        self.assertEqual(foreign.status_code, 404, foreign.text)
        nonexistent = self._decision("profile-a", profile_version=version, job_id="missing-job")
        self.assertEqual(nonexistent.status_code, 404, nonexistent.text)
        stale = self._decision("profile-a", profile_version="0" * 64)
        self.assertEqual(stale.status_code, 409, stale.text)
        missing_snooze = self._decision("profile-a", status="SNOOZED", profile_version=version)
        self.assertEqual(missing_snooze.status_code, 422, missing_snooze.text)
        invalid_status = self.client.put(
            "/profiles/profile-a/daily-review-inbox/job-1/decision",
            json={"status": "SUBMITTED", "request_id": "bad", "expected_profile_version": version,
                  "day": DAY, "timezone": ZONE},
        )
        self.assertEqual(invalid_status.status_code, 422, invalid_status.text)
        self._assert_no_application_or_operation_side_effect()

    def test_profile_change_after_outer_check_is_rejected_inside_decision_transaction(self):
        selected = self._get("profile-a")
        self.assertEqual(selected.status_code, 200, selected.text)
        expected_version = selected.json()["profile_version"]
        audit_before = self._decision_event_state()
        original_name = self.store.profile("profile-a")["name"]

        def change_profile_then_persist(*args, **kwargs):
            current = self.store.profile("profile-a")
            changed = {**current, "name": "Fixture A changed between check and write"}
            self.store.save_profile(changed, expected_version=current["version"])
            return persist_daily_review_decision(*args, **kwargs)

        with patch("apps.api.daily_review_inbox_routes.record_review_decision",
                   side_effect=change_profile_then_persist):
            response = self._decision("profile-a", profile_version=expected_version)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotEqual(self.store.profile("profile-a")["version"], expected_version)
        self.assertNotEqual(self.store.profile("profile-a")["name"], original_name)
        self.assertEqual(self._decision_event_state(), audit_before)
        self._assert_no_application_or_operation_side_effect()


if __name__ == "__main__":
    unittest.main()
