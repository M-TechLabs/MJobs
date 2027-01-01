"""Synthetic API tests for the isolated daily review inbox route factory."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql, sqlite

from apps.api.daily_review_inbox import record_review_decision as persist_daily_review_decision
from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import _match_upsert_statement, resolve_job_values
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_spine import PROFILE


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
                "attributes": {},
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
                connection.execute(m.audit.insert(), {
                    "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                                    "job-1", profile["version"]),
                    "entity_id": profile_id, "action": "MATCH_SCORED",
                    "payload": {"job_id": "job-1", "profile_version": profile["version"]},
                    "timestamp": "2026-12-14T15:00:00+00:00",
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

    def _read_state(self):
        with self.store.engine.connect() as connection:
            return {
                "audit": [dict(row) for row in connection.execute(
                    select(m.audit).order_by(m.audit.c.id)).mappings()],
                "matches": [dict(row) for row in connection.execute(
                    select(m.matches).order_by(m.matches.c.id)).mappings()],
                "revisions": [dict(row) for row in connection.execute(
                    select(m.job_description_revisions).order_by(
                        m.job_description_revisions.c.job_id,
                        m.job_description_revisions.c.sequence)).mappings()],
                "jobs": [dict(row) for row in connection.execute(
                    select(m.jobs.c.id, m.jobs.c.attributes).order_by(m.jobs.c.id)).mappings()],
                "applications_operations": self._application_and_operation_state(),
            }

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

    def test_extreme_snooze_is_rejected_without_writing(self):
        before = self._decision_event_state()
        for value in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"):
            response = self._decision("profile-a", status="SNOOZED", snooze_until=value)
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(response.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_INVALID")
        self.assertEqual(self._decision_event_state(), before)

    def _create_application(self, profile_id, job_id, application_id, *,
                            route_id=None,
                            created_at="2026-12-14T17:00:00+00:00"):
        profile = self.store.profile(profile_id)
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.insert().values(
                id=application_id, job_id=job_id,
                route_id=(route_id if route_id is not None else
                          "route-1" if job_id == "job-1" else f"route-{job_id}"),
                profile_id=profile_id, profile_version=profile["version"],
                state="DRAFT", target="MOCK", fact_ids=[], trace=[],
                document_version=1, confirmation=None,
                created_at=created_at, submitted_at=None,
            ))

    def _add_matched_job(self, job_id, title):
        profile = self.store.profile("profile-a")
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": title, "description": "Synthetic job description",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            connection.execute(m.matches.insert(), {
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 70, "missing": [], "components": {"matched": ["Python"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-13T15:00:00+00:00",
            })

    def _persist_preflight(self, application_id, *, observed_at,
                           result="UNKNOWN", reason="UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                           profile_version=None, document_version=None, route_id=None):
        application = self.store.application(application_id)
        payload = {
            "result": result,
            "reason": reason,
            "observed_at": observed_at,
            "profile_version": (application["profile_version"]
                                if profile_version is None else profile_version),
            "document_version": (application["document_version"]
                                 if document_version is None else document_version),
            "route_id": application["route_id"] if route_id is None else route_id,
            "missing": [{
                "question_id": "authorization",
                "question": "Are you legally authorized to work?",
                "answer_ids": ["work_authorization"],
            }],
        }
        with self.store.engine.begin() as connection:
            self.store._audit(
                connection, application_id, "APPLICATION_QUESTION_PREFLIGHT", payload,
            )

    def _persist_document(self, application_id, *, created_at, claim_validation=None):
        application = self.store.application(application_id)
        with self.store.engine.begin() as connection:
            upsert(connection, m.documents, {
                "id": f"document-{application_id}-1",
                "application_id": application_id, "kind": "resume", "version": 1,
                "profile_version": application["profile_version"],
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": created_at,
                "generation_model": None,
                "generation_context": ({} if claim_validation is None
                                       else {"claim_validation": claim_validation}),
            })

    def _transition_at(self, application_id, state, step, occurred_at):
        application = self.store.application(application_id)
        with patch("packages.persistence.store.now", return_value=occurred_at):
            self.store.transition(application_id, [application["state"]], state, step)

    def _transition_to(self, application_id, state, step, start_at):
        path = [("PREPARED", "PREPARE"), ("QUEUED", "QUEUE"),
                ("STARTED", "START"), ("FILLING", "NAVIGATE")]
        if state == "SUBMISSION_UNCONFIRMED":
            path.extend([("READY_TO_SUBMIT", "VALIDATE"),
                         ("SUBMITTING", "SUBMIT"),
                         ("SUBMISSION_UNCONFIRMED", step)])
        else:
            path.append((state, step))
        for offset, (next_state, next_step) in enumerate(path):
            self._transition_at(
                application_id, next_state, next_step,
                (start_at + timedelta(seconds=offset)).isoformat(),
            )

    def test_current_typed_attention_is_profile_scoped_and_survives_reopen(self):
        self._create_application("profile-a", "job-1", "application-a")
        self._transition_to(
            "application-a", "USER_INTERVENTION_REQUIRED", "CHALLENGE_DETECTED",
            datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc),
        )
        # Generic intervention remains unknown until the exact persisted marker.
        self.assertEqual(self._get("profile-a").json()["items"][0]["kind"], "NEW_MATCH")
        self._transition_at(
            "application-a", "USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED",
            "2026-12-14T19:30:00+00:00",
        )

        self._create_application("profile-b", "job-1", "application-b")
        self._transition_to(
            "application-b", "SUBMISSION_UNCONFIRMED", "RECONCILE_CONFIRMATION",
            datetime(2026, 12, 14, 19, 0, 58, tzinfo=timezone.utc),
        )

        profile_a = self._get("profile-a")
        profile_b = self._get("profile-b")
        self.assertEqual(profile_a.status_code, 200, profile_a.text)
        self.assertEqual(profile_b.status_code, 200, profile_b.text)
        self.assertEqual(len(profile_a.json()["items"]), 1)
        self.assertEqual(profile_a.json()["items"][0]["kind"], "ATTENTION")
        self.assertEqual(profile_a.json()["items"][0]["event_at"],
                         "2026-12-14T19:30:00+00:00")
        self.assertEqual(profile_b.json()["items"][0]["kind"], "ATTENTION")
        self.assertEqual(profile_b.json()["items"][0]["event_at"],
                         "2026-12-14T19:01:04+00:00")
        self.assertNotIn("CAPTCHA_REQUIRED", profile_a.text)
        self.assertNotIn("SUBMISSION_UNCONFIRMED", profile_b.text)
        self.assertEqual(self._decision_event_state(), [])

        before_reopen = (profile_a.json(), profile_b.json())
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self._mount()
        self.assertEqual(self._get("profile-a").json(), before_reopen[0])
        self.assertEqual(self._get("profile-b").json(), before_reopen[1])

        # A later ordinary state transition resolves the earlier blocker.
        self._transition_at(
            "application-a", "PREPARED", "REPREPARED",
            "2026-12-14T19:45:00+00:00",
        )
        state_after_transition = self._application_and_operation_state()
        resolved = self._get("profile-a").json()["items"]
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["kind"], "NEW_MATCH")
        self.assertEqual(len(self._get("profile-b").json()["items"]), 1)
        self.assertEqual(self._application_and_operation_state(), state_after_transition)
        self.assertEqual(state_after_transition[1], [])
        self.assertEqual(self._decision_event_state(), [])

    def test_attention_does_not_guess_from_generic_review_required_or_payloads(self):
        self._create_application("profile-a", "job-1", "application-generic-review")
        self._transition_to(
            "application-generic-review", "REVIEW_REQUIRED", "UNCLASSIFIED_FAILURE",
            datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc),
        )
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["items"]), 1)
        self.assertEqual(response.json()["items"][0]["kind"], "NEW_MATCH")
        self.assertNotIn("UNCLASSIFIED_FAILURE", response.text)
        self.assertEqual(self._application_and_operation_state()[1], [])
        self.assertEqual(self._decision_event_state(), [])

    def test_attention_includes_every_channel_application_without_truncating_jobs(self):
        self._add_matched_job("job-second", "Second channel role")
        with self.store.engine.begin() as connection:
            for job_id in ("job-1", "job-second"):
                connection.execute(m.routes.insert(), {
                    "id": f"route-{job_id}-channel",
                    "job_id": job_id, "company_id": "company-1",
                    "provider": "fixture", "tenant": "fixture",
                    "requisition": f"{job_id}-channel",
                    "url": f"https://jobs.example.invalid/{job_id}/channel",
                })
        self._create_application(
            "profile-a", "job-1", "application-job1-primary",
            route_id="route-1", created_at="2026-12-14T18:30:00+00:00",
        )
        self._create_application(
            "profile-a", "job-1", "application-job1-channel",
            route_id="route-job-1-channel",
            created_at="2026-12-14T18:20:00+00:00",
        )
        self._create_application(
            "profile-a", "job-second", "application-job2-primary",
            route_id="route-job-second",
            created_at="2026-12-14T18:10:00+00:00",
        )
        self._create_application(
            "profile-a", "job-second", "application-job2-channel",
            route_id="route-job-second-channel",
            created_at="2026-12-14T18:00:00+00:00",
        )
        self._persist_preflight(
            "application-job2-channel",
            observed_at="2026-12-14T16:45:00+00:00",
        )

        response = self._get("profile-a")

        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-1", "job-second"})
        self.assertEqual(items["job-1"]["kind"], "NEW_MATCH")
        self.assertEqual(items["job-second"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-second"]["event_at"], "2026-12-14T16:45:00+00:00",
        )

    def test_attention_keeps_latest_blocker_across_channel_applications(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.insert(), {
                "id": "route-job-1-channel",
                "job_id": "job-1", "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture",
                "requisition": "job-1-channel",
                "url": "https://jobs.example.invalid/job-1/channel",
            })
        self._create_application(
            "profile-a", "job-1", "application-newer-blocker",
            route_id="route-1", created_at="2026-12-14T18:30:00+00:00",
        )
        self._create_application(
            "profile-a", "job-1", "application-older-blocker",
            route_id="route-job-1-channel",
            created_at="2026-12-14T18:00:00+00:00",
        )
        self._persist_preflight(
            "application-newer-blocker",
            observed_at="2026-12-14T16:50:00+00:00",
        )
        self._persist_preflight(
            "application-older-blocker",
            observed_at="2026-12-14T16:00:00+00:00",
        )

        response = self._get("profile-a")

        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-1"})
        self.assertEqual(items["job-1"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-1"]["event_at"], "2026-12-14T16:50:00+00:00",
        )

    def test_current_preflight_and_document_blockers_are_attention_items(self):
        for job_id, title in (
            ("job-preflight", "Preflight role"),
            ("job-document", "Document role"),
            ("job-stale-preflight", "Stale role"),
            ("job-terminal-preflight", "Terminal role"),
            ("job-valid-document", "Validated role"),
        ):
            self._add_matched_job(job_id, title)

        self._create_application("profile-a", "job-preflight", "application-preflight")
        self._persist_preflight(
            "application-preflight", observed_at="2026-12-14T16:00:00+00:00",
        )
        self._create_application("profile-a", "job-document", "application-document")
        self._persist_document(
            "application-document", created_at="2026-12-14T16:30:00+00:00",
        )
        self._create_application("profile-a", "job-stale-preflight", "application-stale-preflight")
        self._persist_preflight(
            "application-stale-preflight", observed_at="2026-12-14T16:15:00+00:00",
            profile_version="0" * 64,
        )
        self._create_application("profile-a", "job-terminal-preflight", "application-terminal-preflight")
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-terminal-preflight",
            ).values(state="CONFIRMED"))
        self._persist_preflight(
            "application-terminal-preflight", observed_at="2026-12-14T16:20:00+00:00",
        )
        self._create_application("profile-a", "job-valid-document", "application-valid-document")
        self._persist_document(
            "application-valid-document", created_at="2026-12-14T16:40:00+00:00",
            claim_validation={
                "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
                "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
            },
        )

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-1", "job-preflight", "job-document"})
        self.assertEqual(items["job-preflight"]["kind"], "ATTENTION")
        self.assertEqual(items["job-preflight"]["event_at"], "2026-12-14T16:00:00+00:00")
        self.assertEqual(items["job-document"]["kind"], "ATTENTION")
        self.assertEqual(items["job-document"]["event_at"], "2026-12-14T16:30:00+00:00")
        for code in ("UNEXPECTED_SENSITIVE_REQUIRED_QUESTION", "DOCUMENT_NOT_VALIDATED",
                     "Sensitive question", "Document validation"):
            self.assertNotIn(code, response.text)
        self.assertEqual(self._application_and_operation_state()[1], [])
        self.assertEqual(self._decision_event_state(), [])
        self.assertEqual(self._read_state(), before_read)

        profile_b_items = self._get("profile-b").json()["items"]
        self.assertEqual([item["job_id"] for item in profile_b_items], ["job-1"])
        self.assertEqual(profile_b_items[0]["kind"], "NEW_MATCH")
        self.assertEqual(self._get("profile-empty").json()["items"], [])

    def test_candidate_scan_truncation_is_separate_from_eligible_has_more(self):
        profile = self.store.profile("profile-a")
        job_rows = []
        route_rows = []
        match_rows = []
        audit_rows = []
        for index in range(500):
            job_id = f"overflow-{index:03d}"
            job_rows.append({
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": f"Overflow role {index:03d}",
                "description": "Synthetic overflow description", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            route_rows.append({
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            match_rows.append({
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 50, "missing": [], "components": {"matched": ["Python"]},
            })
            audit_rows.append({
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-13T15:00:00+00:00",
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), job_rows)
            connection.execute(m.routes.insert(), route_rows)
            connection.execute(m.matches.insert(), match_rows)
            connection.execute(m.audit.insert(), audit_rows)

        with patch("apps.api.daily_review_inbox_routes._source_evidence", return_value=[]):
            response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["candidate_scan_truncated"])
        self.assertFalse(payload["has_more"])
        self.assertEqual([item["job_id"] for item in payload["items"]], ["job-1"])
        self.assertEqual(self._decision_event_state(), [])

    def test_minimum_day_with_matched_and_empty_profiles(self):
        before = self._read_state()
        for profile_id in ("profile-a", "profile-empty"):
            response = self.client.get(f"/profiles/{profile_id}/daily-review-inbox", params={
                "day": "0001-01-01", "timezone": "UTC",
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["items"], [])
        self.assertEqual(self._read_state(), before)

    def test_extreme_revision_dates_do_not_crash_mounted_route(self):
        self._add_material_revision_pair(
            "job-1", prev_recorded_at="0001-01-01T00:00:00+00:00",
            curr_recorded_at="0001-01-01T00:30:00+02:00",
        )
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: datetime(9999, 12, 31, 12, tzinfo=timezone.utc),
        ))
        with TestClient(app) as client:
            for day, zone in (("0001-01-01", "America/Chicago"),
                              ("0001-01-02", "UTC"),
                              ("9999-12-30", "UTC"),
                              ("9999-12-30", "America/Chicago")):
                with self.subTest(day=day, zone=zone):
                    response = client.get("/profiles/profile-a/daily-review-inbox", params={
                        "day": day, "timezone": zone,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["items"], [])

    def test_unscored_tail_past_scan_limit_does_not_mark_scan_truncated(self):
        profile = self.store.profile("profile-a")
        job_rows = []
        route_rows = []
        match_rows = []
        audit_rows = []
        for index in range(499):
            job_id = f"scored-{index:03d}"
            job_rows.append({
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": f"Scored role {index:03d}",
                "description": "Synthetic scored description", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            route_rows.append({
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            match_rows.append({
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 50, "missing": [], "components": {"matched": ["Python"]},
            })
            audit_rows.append({
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-13T15:00:00+00:00",
            })
        tail_id = "unscored-tail"
        job_rows.append({
            "id": tail_id, "company_id": "company-1", "requisition": tail_id,
            "title": "Unscored tail role",
            "description": "Synthetic unscored description", "skills": [],
            "location": "Remote", "remote_type": "REMOTE", "attributes": {},
        })
        route_rows.append({
            "id": f"route-{tail_id}", "job_id": tail_id, "company_id": "company-1",
            "provider": "fixture", "tenant": "fixture", "requisition": tail_id,
            "url": f"https://jobs.example.invalid/{tail_id}",
        })
        match_rows.append({
            "id": f"match-profile-a-{tail_id}", "job_id": tail_id,
            "profile_id": "profile-a", "profile_version": profile["version"],
            "score": None, "missing": [], "components": {"matched": []},
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), job_rows)
            connection.execute(m.routes.insert(), route_rows)
            connection.execute(m.matches.insert(), match_rows)
            connection.execute(m.audit.insert(), audit_rows)

        with patch("apps.api.daily_review_inbox_routes._source_evidence", return_value=[]):
            response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertFalse(payload["candidate_scan_truncated"])
        self.assertFalse(payload["has_more"])
        self.assertEqual([item["job_id"] for item in payload["items"]], ["job-1"])
        self.assertEqual(self._decision_event_state(), [])

    def test_snooze_expiry_reselects_saved_decision_and_supersedes_across_reopen(self):
        current_time = NOW
        self.client.close()
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time,
        ))
        self.client = TestClient(app)

        version = self._get("profile-a").json()["profile_version"]
        snooze_until = "2026-12-14T21:00:00+00:00"
        snoozed = self._decision(
            "profile-a", status="SNOOZED", request_id="snooze-expire-1",
            profile_version=version, snooze_until=snooze_until,
        )
        self.assertEqual(snoozed.status_code, 200, snoozed.text)
        self.assertEqual(snoozed.json()["status"], "SNOOZED")
        self.assertEqual(self._get("profile-a").json()["items"], [])

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        reopened_app = FastAPI()
        reopened_app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time,
        ))
        self.client = TestClient(reopened_app)

        current_time = datetime(2026, 12, 14, 20, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(self._get("profile-a").json()["items"], [])

        current_time = datetime(2026, 12, 14, 21, 0, 0, tzinfo=timezone.utc)
        reselected = self._get("profile-a")
        self.assertEqual(reselected.status_code, 200, reselected.text)
        items = reselected.json()["items"]
        self.assertEqual([item["job_id"] for item in items], ["job-1"])
        self.assertEqual(items[0]["decision"]["status"], "SNOOZED")
        self.assertEqual(items[0]["decision"]["snooze_until"], snooze_until)

        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="review-after-snooze",
            profile_version=version,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEWED")
        self.assertEqual(self._get("profile-a").json()["items"], [])

        excluded_new = self._decision(
            "profile-a", status="SNOOZED", request_id="new-after-reviewed",
            profile_version=version, snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(excluded_new.status_code, 404, excluded_new.text)
        self.assertEqual(excluded_new.json()["detail"]["code"], "DAILY_REVIEW_JOB_NOT_SELECTED")

        events = self._decision_event_state()
        self.assertEqual(sorted(row[2]["sequence"] for row in events), [1, 2])
        by_seq = {row[2]["sequence"]: row[2]["status"] for row in events}
        self.assertEqual(by_seq, {1: "SNOOZED", 2: "REVIEWED"})

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        final_app = FastAPI()
        final_app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time,
        ))
        self.client = TestClient(final_app)

        self.assertEqual(self._get("profile-a").json()["items"], [])
        replay_snooze = self._decision(
            "profile-a", status="SNOOZED", request_id="snooze-expire-1",
            profile_version=version, snooze_until=snooze_until,
        )
        replay_review = self._decision(
            "profile-a", status="REVIEWED", request_id="review-after-snooze",
            profile_version=version,
        )
        self.assertEqual(replay_snooze.status_code, 200, replay_snooze.text)
        self.assertEqual(replay_review.status_code, 200, replay_review.text)
        self.assertEqual(replay_snooze.json(), reviewed.json())
        self.assertEqual(replay_review.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)
        self._assert_no_application_or_operation_side_effect()

    def test_profile_scoped_get_and_empty_batch_are_stable(self):
        read_state = self._read_state()
        first = self._get("profile-a")
        second = self._get("profile-a")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json(), second.json())
        payload = first.json()
        self.assertEqual(payload["profile_version"], self.store.profile("profile-a")["version"])
        self.assertFalse(payload["candidate_scan_truncated"])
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
        self.assertFalse(empty_first.json()["candidate_scan_truncated"])
        self.assertEqual(empty_first.json()["items"], [])
        self.assertFalse(empty_first.json()["has_more"])
        self._assert_no_application_or_operation_side_effect()
        self.assertEqual(self._read_state(), read_state)

    def test_local_day_window_uses_timezone_and_dst_end_when_request_is_after_the_day(self):
        # Clock is past the local day end, so cutoff_end must be the full local midnight.
        self.client.close()
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: datetime(2026, 3, 9, 12, tzinfo=timezone.utc),
        ))
        self.client = TestClient(app)
        response = self.client.get("/profiles/profile-a/daily-review-inbox", params={
            "day": "2026-03-08", "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["day"], "2026-03-08")
        self.assertEqual(payload["timezone"], ZONE)
        self.assertEqual(payload["cutoff_start"], "2026-03-08T06:00:00+00:00")
        self.assertEqual(payload["cutoff_end"], "2026-03-09T05:00:00+00:00")
        self.assertEqual(payload["items"], [])

    def test_selection_uses_current_match_audit_and_exact_later_material_revision(self):
        profile_a = self.store.profile("profile-a")
        profile_b = self.store.profile("profile-b")
        with self.store.engine.begin() as connection:
            for job_id, title, attributes in (
                ("job-material", "Durable material update", {}),
                ("job-revision-mismatch", "Mismatched revision only", {
                    "material_changed_at": "2026-12-14T19:00:00Z",
                }),
                ("job-legacy", "Legacy hint only", {
                    "first_matched_at": "2026-12-14T16:00:00Z",
                    "material_changed_at": "2026-12-14T19:00:00Z",
                }),
                ("job-stale", "Stale version only", {"first_matched_at": "2026-12-14T17:00:00Z"}),
                ("job-foreign", "Foreign profile only", {"first_matched_at": "2026-12-14T18:00:00Z"}),
            ):
                connection.execute(m.jobs.insert(), {
                    "id": job_id, "company_id": "company-1", "requisition": job_id,
                    "title": title, "description": "Synthetic job description",
                    "skills": [], "location": "Remote", "remote_type": "REMOTE",
                    "attributes": attributes,
                })
                connection.execute(m.routes.insert(), {
                    "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                    "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                    "url": f"https://jobs.example.invalid/{job_id}",
                })
                connection.execute(m.matches.insert(), {
                    "id": f"match-profile-a-{job_id}", "job_id": job_id,
                    "profile_id": "profile-a", "profile_version": profile_a["version"],
                    "score": 70, "missing": [], "components": {"matched": [title]},
                })

            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                "job-material", profile_a["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": "job-material", "profile_version": profile_a["version"]},
                "timestamp": "2026-12-13T12:00:00+00:00",
            })
            connection.execute(m.job_description_revisions.insert(), [{
                "id": identity("job-description", "job-material", sequence),
                "job_id": "job-material", "sequence": sequence, "candidate_id": None,
                "description_hash": str(sequence) * 64, "material_hash": str(sequence) * 64,
                "description": f"Synthetic revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            } for sequence, recorded_at in (
                (1, "2026-12-13T11:00:00+00:00"),
                (2, "2026-12-14T18:00:00+00:00"),
            )])
            for sequence, recorded_at in (
                (1, "2026-12-13T11:00:00+00:00"),
                (2, "2026-12-14T19:00:00+00:00"),
            ):
                connection.execute(m.job_description_revisions.insert(), {
                    "id": (identity("job-description", "job-revision-mismatch", sequence)
                           if sequence == 1 else "wrong-material-revision-id"),
                    "job_id": "job-revision-mismatch", "sequence": sequence,
                    "candidate_id": None, "description_hash": str(sequence + 2) * 64,
                    "material_hash": str(sequence + 2) * 64,
                    "description": f"Mismatched synthetic revision {sequence}", "salary": {},
                    "location": None, "remote_policy": {}, "observed_at": None,
                    "recorded_at": recorded_at,
                })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                "job-revision-mismatch", profile_a["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": "job-revision-mismatch",
                            "profile_version": profile_a["version"]},
                "timestamp": "2026-12-13T12:00:00+00:00",
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                "job-stale", "0" * 64),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": "job-stale", "profile_version": "0" * 64},
                "timestamp": "2026-12-14T17:00:00+00:00",
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-b",
                                "job-foreign", profile_b["version"]),
                "entity_id": "profile-b", "action": "MATCH_SCORED",
                "payload": {"job_id": "job-foreign", "profile_version": profile_a["version"]},
                "timestamp": "2026-12-14T18:00:00+00:00",
            })

        self._create_application("profile-a", "job-material", "application-material")
        self._transition_to(
            "application-material", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 17, 59, 56, tzinfo=timezone.utc),
        )

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-1", "job-material"})
        self.assertEqual(items["job-1"]["kind"], "NEW_MATCH")
        # On an exact timestamp tie the batch's existing lexical kind
        # precedence selects MATERIAL_CHANGE over ATTENTION.
        self.assertEqual(items["job-material"]["kind"], "MATERIAL_CHANGE")
        self.assertEqual(items["job-material"]["event_at"], "2026-12-14T18:00:00+00:00")
        self.assertEqual(len(response.json()["items"]), 2)
        self.assertEqual(self._decision_event_state(), [])
        self.assertEqual(self._read_state(), before_read)
        self.assertEqual(self._application_and_operation_state()[1], [])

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

    def test_decision_accepts_item_returned_beyond_default_limit_of_25(self):
        profile = self.store.profile("profile-a")
        job_rows = []
        route_rows = []
        match_rows = []
        audit_rows = []
        for index in range(26):
            job_id = f"batch-job-{index:02d}"
            job_rows.append({
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": f"Batch role {index:02d}",
                "description": "Synthetic role description", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            route_rows.append({
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            match_rows.append({
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 80, "missing": [], "components": {"matched": ["Python"]},
            })
            audit_rows.append({
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": f"2026-12-14T16:{index:02d}:00+00:00",
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), job_rows)
            connection.execute(m.routes.insert(), route_rows)
            connection.execute(m.matches.insert(), match_rows)
            connection.execute(m.audit.insert(), audit_rows)

        default_batch = self._get("profile-a")
        self.assertEqual(default_batch.status_code, 200, default_batch.text)
        self.assertEqual(len(default_batch.json()["items"]), 25)
        self.assertTrue(default_batch.json()["has_more"])
        self.assertNotIn("job-1", [item["job_id"] for item in default_batch.json()["items"]])

        expanded_batch = self.client.get("/profiles/profile-a/daily-review-inbox", params={
            "day": DAY, "timezone": ZONE, "limit": 27,
        })
        self.assertEqual(expanded_batch.status_code, 200, expanded_batch.text)
        items = expanded_batch.json()["items"]
        self.assertEqual(len(items), 27)
        self.assertFalse(expanded_batch.json()["has_more"])
        self.assertEqual(items[-1]["job_id"], "job-1")

        decision = self._decision("profile-a", status="REVIEWED", request_id="review-tail",
                                  profile_version=profile["version"], job_id="job-1")
        self.assertEqual(decision.status_code, 200, decision.text)
        self.assertEqual(decision.json()["status"], "REVIEWED")
        self._assert_no_application_or_operation_side_effect()

    def test_production_company_feed_match_writes_scoped_audit_for_daily_inbox(self):
        self.store.save_profile(dict(PROFILE))
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": "collector-company", "name": "Collector Employer",
                "domain": "example.invalid", "parent_company_id": None,
                "relationship_type": None,
            })
        source = upsert_company_job_source(
            self.store, company_id="collector-company", provider="rss",
            tenant_identifier="collector-tenant",
            public_api_url="https://collector.example.invalid/jobs.json",
            collection_strategy="PUBLIC_JSON",
        )
        item = {
            "id": "collector-job-1",
            "title": "Python Platform Engineer",
            "description": "Build Python systems.",
            "location": "Remote",
            "url": "/jobs/collector-job-1",
        }
        fixed_event_time = "2026-12-14T15:00:00+00:00"
        with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                patch("services.audit_history.now", return_value=fixed_event_time):
            for _ in range(2):
                imported = import_company_feed_jobs(
                    self.store, company_id="collector-company", source_id=source["id"],
                    provider="rss", tenant="collector-tenant", endpoint=source["endpoint"],
                    strategy="PUBLIC_JSON", items=[item], profile_id="fixture",
                    fetch_available=True,
                )
                self.assertEqual(imported, 1)

        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            match = connection.execute(m.matches.select().where(
                m.matches.c.profile_id == "fixture",
                m.matches.c.profile_version == profile["version"],
            )).mappings().one()
            audits = [dict(row) for row in connection.execute(m.audit.select().where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "MATCH_SCORED",
            )).mappings()]
        self.assertGreater(match["score"], 0)
        self.assertEqual([row["id"] for row in audits], [identity(
            "profile-audit", "MATCH_SCORED", "fixture", match["job_id"], profile["version"],
        )])
        self.assertEqual(audits[0]["payload"]["job_id"], match["job_id"])
        self.assertEqual(audits[0]["payload"]["profile_version"], profile["version"])
        self.assertEqual(audits[0]["timestamp"], fixed_event_time)

        response = self.client.get("/profiles/fixture/daily-review-inbox", params={
            "day": DAY, "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["job_id"], match["job_id"])
        self.assertEqual(items[0]["kind"], "NEW_MATCH")
        self.assertEqual(items[0]["event_at"], fixed_event_time)
        self.assertIn("Python", items[0]["match_rationale"])
        self.assertTrue(items[0]["source_evidence"])
        replay = self.client.get("/profiles/fixture/daily-review-inbox", params={
            "day": DAY, "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(replay.json()["items"], items)
        self.assertEqual(self._decision_event_state(), [])

    def _collector_source(self, *, company_id, tenant, endpoint):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": company_id, "name": f"{tenant} Employer",
                "domain": "example.invalid", "parent_company_id": None,
                "relationship_type": None,
            })
        return upsert_company_job_source(
            self.store, company_id=company_id, provider="rss",
            tenant_identifier=tenant, public_api_url=endpoint,
            collection_strategy="PUBLIC_JSON",
        )

    def test_collector_match_audit_ignores_unavailable_driver_rowcount(self):
        self.store.save_profile(dict(PROFILE))
        source = self._collector_source(
            company_id="rowcount-company", tenant="rowcount-tenant",
            endpoint="https://rowcount.example.invalid/jobs.json",
        )
        fixed_event_time = "2026-12-14T15:00:00+00:00"
        matches_inserts = []

        def unavailable_rowcount(connection, clause, multiparams, params, options, result):
            if getattr(clause, "is_insert", False) and clause.table is m.matches:
                matches_inserts.append(clause)
                # Model psycopg reporting an unknown INSERT count while
                # preserving the real statement, RETURNING row, and writes.
                result.__dict__["rowcount"] = -1

        event.listen(self.store.engine, "after_execute", unavailable_rowcount)
        try:
            with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                    patch("services.audit_history.now", return_value=fixed_event_time):
                imported = import_company_feed_jobs(
                    self.store, company_id="rowcount-company", source_id=source["id"],
                    provider="rss", tenant="rowcount-tenant", endpoint=source["endpoint"],
                    strategy="PUBLIC_JSON", profile_id="fixture", fetch_available=True,
                    items=[{
                        "id": "rowcount-job-1", "title": "Python Rowcount Engineer",
                        "description": "Build Python systems.", "location": "Remote",
                        "url": "/jobs/rowcount-job-1",
                    }],
                )
            self.assertEqual(imported, 1)
        finally:
            event.remove(self.store.engine, "after_execute", unavailable_rowcount)
        self.assertEqual(len(matches_inserts), 1)
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            audits = [dict(row) for row in connection.execute(m.audit.select().where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "MATCH_SCORED",
            )).mappings()]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["profile_version"], profile["version"])
        response = self._get("fixture")
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertEqual([(item["job_id"], item["kind"]) for item in items],
                         [(audits[0]["payload"]["job_id"], "NEW_MATCH")])

    def test_collector_match_upsert_compiles_returning_for_supported_backends(self):
        data = {
            "id": "m" * 64, "job_id": "job-1", "profile_id": "fixture",
            "profile_version": "v" * 64, "score": 80.0, "missing": [],
            "components": {"matched": ["Python"]},
        }
        rendered = {}
        for dialect in (postgresql.dialect(), sqlite.dialect()):
            statement = _match_upsert_statement(
                SimpleNamespace(dialect=dialect), data,
            )
            rendered[dialect.name] = str(statement.compile(dialect=dialect))
        for name, sql in rendered.items():
            self.assertIn("FROM career_profiles", sql, name)
            self.assertIn("career_profiles.id =", sql, name)
            self.assertIn("career_profiles.version =", sql, name)
            self.assertIn("ON CONFLICT (id) DO UPDATE", sql, name)
            self.assertIn("RETURNING", sql, name)
        self.assertIn("RETURNING job_matches.id", rendered["postgresql"])
        self.assertIn("RETURNING id", rendered["sqlite"])

    def test_collector_match_audit_skips_stale_profile_and_unavailable_score(self):
        self.store.save_profile(dict(PROFILE))
        source = self._collector_source(
            company_id="scope-company", tenant="scope-tenant",
            endpoint="https://scope.example.invalid/jobs.json",
        )
        fixed_event_time = "2026-12-14T15:00:00+00:00"
        with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                patch("services.audit_history.now", return_value=fixed_event_time):
            imported = import_company_feed_jobs(
                self.store, company_id="scope-company", source_id=source["id"],
                provider="rss", tenant="scope-tenant", endpoint=source["endpoint"],
                strategy="PUBLIC_JSON", fetch_available=True,
                items=[{
                    "id": "stale-job", "title": "Python Stale Role",
                    "description": "Build Python systems.", "location": "Remote",
                    "url": "/jobs/stale-job",
                }],
            )
        self.assertEqual(imported, 1)
        with self.store.engine.connect() as connection:
            stale_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.title == "Python Stale Role",
            )).scalar_one()
        old_profile = self.store.profile("fixture")
        changed = dict(old_profile)
        changed["facts"] = list(old_profile.get("facts") or []) + [{
            "id": "extra-rust", "text": "Rust", "kind": "skill", "source": "user",
            "verified": True, "user_approved": True, "confidence": 100,
        }]
        self.store.save_profile(changed)
        current = self.store.profile("fixture")
        self.assertNotEqual(old_profile["version"], current["version"])
        with patch("services.audit_history.now", return_value=fixed_event_time):
            with self.store.engine.begin() as connection:
                resolve_job_values(
                    connection, stale_job_id, at=fixed_event_time, profile=old_profile,
                )
        with self.store.engine.connect() as connection:
            stale_matches = list(connection.execute(select(m.matches).where(
                m.matches.c.job_id == stale_job_id,
            )).mappings())
            stale_audits = [dict(row) for row in connection.execute(m.audit.select().where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "MATCH_SCORED",
            )).mappings() if row["payload"].get("job_id") == stale_job_id]
        self.assertEqual(stale_matches, [])
        self.assertEqual(stale_audits, [])

        with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                patch("services.audit_history.now", return_value=fixed_event_time):
            imported = import_company_feed_jobs(
                self.store, company_id="scope-company", source_id=source["id"],
                provider="rss", tenant="scope-tenant", endpoint=source["endpoint"],
                strategy="PUBLIC_JSON", profile_id="fixture", fetch_available=True,
                items=[{
                    "id": "null-score-job", "title": "General Coordinator",
                    "description": "Coordinate schedules.", "location": "Remote",
                    "url": "/jobs/null-score-job",
                }],
            )
        self.assertEqual(imported, 1)
        with self.store.engine.connect() as connection:
            null_job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.title == "General Coordinator",
            )).scalar_one()
            null_match = connection.execute(select(m.matches).where(
                m.matches.c.job_id == null_job_id,
                m.matches.c.profile_id == "fixture",
                m.matches.c.profile_version == current["version"],
            )).mappings().one()
            null_audits = [dict(row) for row in connection.execute(m.audit.select().where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "MATCH_SCORED",
            )).mappings() if row["payload"].get("job_id") == null_job_id]
        self.assertIsNone(null_match["score"])
        self.assertEqual(null_audits, [])
        self.assertEqual(self._get("fixture").json()["items"], [])

    def test_collector_match_audit_rolls_back_and_replays_once(self):
        self.store.save_profile(dict(PROFILE))
        source = self._collector_source(
            company_id="rollback-company", tenant="rollback-tenant",
            endpoint="https://rollback.example.invalid/jobs.json",
        )
        fixed_event_time = "2026-12-14T15:00:00+00:00"
        with patch("services.discovery.company_feed.now", return_value=fixed_event_time), \
                patch("services.audit_history.now", return_value=fixed_event_time):
            imported = import_company_feed_jobs(
                self.store, company_id="rollback-company", source_id=source["id"],
                provider="rss", tenant="rollback-tenant", endpoint=source["endpoint"],
                strategy="PUBLIC_JSON", fetch_available=True,
                items=[{
                    "id": "rollback-job", "title": "Python Rollback Role",
                    "description": "Build Python systems.", "location": "Remote",
                    "url": "/jobs/rollback-job",
                }],
            )
        self.assertEqual(imported, 1)
        with self.store.engine.connect() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.title == "Python Rollback Role",
            )).scalar_one()
        profile = self.store.profile("fixture")

        def state():
            with self.store.engine.connect() as connection:
                matches = list(connection.execute(select(m.matches).where(
                    m.matches.c.job_id == job_id,
                )).mappings())
                audits = [dict(row) for row in connection.execute(m.audit.select().where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "MATCH_SCORED",
                )).mappings() if row["payload"].get("job_id") == job_id]
            return matches, audits

        with patch("services.audit_history.now", return_value=fixed_event_time):
            with self.assertRaises(RuntimeError):
                with self.store.engine.begin() as connection:
                    with patch(
                        "services.audit_history.record_match_scored",
                        side_effect=RuntimeError("synthetic audit write refusal"),
                    ):
                        resolve_job_values(
                            connection, job_id, at=fixed_event_time, profile=profile,
                        )
        self.assertEqual(state(), ([], []))

        with patch("services.audit_history.now", return_value=fixed_event_time):
            with self.store.engine.begin() as connection:
                resolve_job_values(
                    connection, job_id, at=fixed_event_time, profile=profile,
                )
        first_matches, first_audits = state()
        self.assertEqual(len(first_matches), 1)
        self.assertEqual(len(first_audits), 1)
        with patch("services.audit_history.now", return_value=fixed_event_time):
            with self.store.engine.begin() as connection:
                resolve_job_values(
                    connection, job_id, at=fixed_event_time, profile=profile,
                )
        second_matches, second_audits = state()
        self.assertEqual(len(second_matches), 1)
        self.assertEqual(second_audits, first_audits)
        response = self._get("fixture")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([(item["job_id"], item["kind"]) for item in response.json()["items"]],
                         [(job_id, "NEW_MATCH")])

    def _add_match_event_job(self, job_id, title, *, matched_at):
        profile = self.store.profile("profile-a")
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": title, "description": "Synthetic DST role description",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            connection.execute(m.matches.insert(), {
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 75, "missing": [], "components": {"matched": [title]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": matched_at,
            })

    def _add_material_revision_pair(self, job_id, *, prev_recorded_at, curr_recorded_at,
                                    seed="1"):
        with self.store.engine.begin() as connection:
            connection.execute(m.job_description_revisions.insert(), [{
                "id": identity("job-description", job_id, sequence),
                "job_id": job_id, "sequence": sequence, "candidate_id": None,
                "description_hash": f"{seed}{sequence}" * 32,
                "material_hash": f"{seed}{sequence}" * 32,
                "description": f"Synthetic DST revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            } for sequence, recorded_at in (
                (1, prev_recorded_at),
                (2, curr_recorded_at),
            )])

    def _get_for_window(self, profile_id, *, day, clock_at):
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: clock_at,
        ))
        client = TestClient(app)
        try:
            return client.get(f"/profiles/{profile_id}/daily-review-inbox", params={
                "day": day, "timezone": ZONE, "limit": 25,
            })
        finally:
            client.close()

    def test_dst_spring_forward_and_fallback_boundaries_include_only_in_window_events(self):
        # Spring-forward day in America/Chicago (2026-03-08) is 23 hours long:
        # [2026-03-08T06:00:00+00:00, 2026-03-09T05:00:00+00:00).
        self._add_match_event_job("sf-match-before", "SF match before",
                                  matched_at="2026-03-08T05:59:59+00:00")
        self._add_match_event_job("sf-match-start", "SF match start",
                                  matched_at="2026-03-08T06:00:00+00:00")
        self._add_match_event_job("sf-match-late", "SF match late",
                                  matched_at="2026-03-09T04:59:59+00:00")
        self._add_match_event_job("sf-match-end", "SF match end",
                                  matched_at="2026-03-09T05:00:00+00:00")

        for job_id, curr_at, seed in (
            ("sf-material-before", "2026-03-08T05:59:59+00:00", "a"),
            ("sf-material-in", "2026-03-09T04:30:00+00:00", "b"),
            ("sf-material-end", "2026-03-09T05:00:00+00:00", "c"),
        ):
            self._add_match_event_job(job_id, job_id, matched_at="2026-03-07T12:00:00+00:00")
            self._add_material_revision_pair(
                job_id, prev_recorded_at="2026-03-07T11:00:00+00:00",
                curr_recorded_at=curr_at, seed=seed,
            )

        sf_response = self._get_for_window(
            "profile-a", day="2026-03-08",
            clock_at=datetime(2026, 3, 9, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(sf_response.status_code, 200, sf_response.text)
        sf_payload = sf_response.json()
        self.assertEqual(sf_payload["day"], "2026-03-08")
        self.assertEqual(sf_payload["timezone"], ZONE)
        self.assertEqual(sf_payload["cutoff_start"], "2026-03-08T06:00:00+00:00")
        self.assertEqual(sf_payload["cutoff_end"], "2026-03-09T05:00:00+00:00")
        self.assertEqual(
            {item["job_id"]: (item["kind"], item["event_at"]) for item in sf_payload["items"]},
            {
                "sf-match-start": ("NEW_MATCH", "2026-03-08T06:00:00+00:00"),
                "sf-match-late": ("NEW_MATCH", "2026-03-09T04:59:59+00:00"),
                "sf-material-in": ("MATERIAL_CHANGE", "2026-03-09T04:30:00+00:00"),
            },
        )

        # Fall-back day in America/Chicago (2026-11-01) is 25 hours long:
        # [2026-11-01T05:00:00+00:00, 2026-11-02T06:00:00+00:00).
        self._add_match_event_job("fb-match-before", "FB match before",
                                  matched_at="2026-11-01T04:59:59+00:00")
        self._add_match_event_job("fb-match-start", "FB match start",
                                  matched_at="2026-11-01T05:00:00+00:00")
        self._add_match_event_job("fb-match-late", "FB match late",
                                  matched_at="2026-11-02T05:59:59+00:00")
        self._add_match_event_job("fb-match-end", "FB match end",
                                  matched_at="2026-11-02T06:00:00+00:00")

        for job_id, curr_at, seed in (
            ("fb-material-before", "2026-11-01T04:59:59+00:00", "d"),
            ("fb-material-in", "2026-11-02T05:30:00+00:00", "e"),
            ("fb-material-end", "2026-11-02T06:00:00+00:00", "f"),
        ):
            self._add_match_event_job(job_id, job_id, matched_at="2026-10-31T12:00:00+00:00")
            self._add_material_revision_pair(
                job_id, prev_recorded_at="2026-10-31T11:00:00+00:00",
                curr_recorded_at=curr_at, seed=seed,
            )

        fb_response = self._get_for_window(
            "profile-a", day="2026-11-01",
            clock_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(fb_response.status_code, 200, fb_response.text)
        fb_payload = fb_response.json()
        self.assertEqual(fb_payload["day"], "2026-11-01")
        self.assertEqual(fb_payload["timezone"], ZONE)
        self.assertEqual(fb_payload["cutoff_start"], "2026-11-01T05:00:00+00:00")
        self.assertEqual(fb_payload["cutoff_end"], "2026-11-02T06:00:00+00:00")
        self.assertEqual(
            {item["job_id"]: (item["kind"], item["event_at"]) for item in fb_payload["items"]},
            {
                "fb-match-start": ("NEW_MATCH", "2026-11-01T05:00:00+00:00"),
                "fb-match-late": ("NEW_MATCH", "2026-11-02T05:59:59+00:00"),
                "fb-material-in": ("MATERIAL_CHANGE", "2026-11-02T05:30:00+00:00"),
            },
        )
        self._assert_no_application_or_operation_side_effect()

    def test_material_change_non_utc_offset_recorded_at_matches_utc_window(self):
        # Oracle for non-UTC ISO timestamps accepted by job_description_revisions.recorded_at.
        # In America/Chicago fall-back day 2026-11-01:
        # [2026-11-01T05:00:00+00:00, 2026-11-02T06:00:00+00:00).
        # 2026-11-01T00:00:00-05:00 == 2026-11-01T05:00:00+00:00 (exact cutoff_start).
        # 2026-11-02T10:30:00+05:00 == 2026-11-02T05:30:00+00:00 (inside window).
        for job_id, curr_at, seed in (
            ("offset-start-minus-05", "2026-11-01T00:00:00-05:00", "7"),
            ("offset-end-plus-05", "2026-11-02T10:30:00+05:00", "8"),
        ):
            self._add_match_event_job(job_id, job_id, matched_at="2026-10-31T12:00:00+00:00")
            self._add_material_revision_pair(
                job_id, prev_recorded_at="2026-10-31T11:00:00+00:00",
                curr_recorded_at=curr_at, seed=seed,
            )

        response = self._get_for_window(
            "profile-a", day="2026-11-01",
            clock_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["cutoff_start"], "2026-11-01T05:00:00+00:00")
        self.assertEqual(payload["cutoff_end"], "2026-11-02T06:00:00+00:00")
        self.assertEqual(
            {item["job_id"]: (item["kind"], item["event_at"]) for item in payload["items"]},
            {
                "offset-start-minus-05": ("MATERIAL_CHANGE", "2026-11-01T05:00:00+00:00"),
                "offset-end-plus-05": ("MATERIAL_CHANGE", "2026-11-02T05:30:00+00:00"),
            },
        )
        self._assert_no_application_or_operation_side_effect()

    def test_material_change_survives_more_than_50_newer_invalid_or_out_of_window_revisions(self):
        job_id = "many-newer-revisions"
        self._add_match_event_job(job_id, job_id, matched_at="2026-10-31T12:00:00+00:00")
        rows = [
            {
                "id": identity("job-description", job_id, 1),
                "job_id": job_id, "sequence": 1, "candidate_id": None,
                "description_hash": "1" * 64, "material_hash": "1" * 64,
                "description": "Baseline revision 1", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": "2026-10-31T11:00:00+00:00",
            },
            {
                "id": identity("job-description", job_id, 2),
                "job_id": job_id, "sequence": 2, "candidate_id": None,
                "description_hash": "2" * 64, "material_hash": "2" * 64,
                "description": "Valid in-window revision 2", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": "2026-11-01T00:00:00-05:00",
            },
        ]
        # 55 higher-sequence rows inside the +/-1 day SQL prefilter that must
        # never mask valid revision 2: out-of-window UTC, naive, and malformed.
        for sequence in range(3, 58):
            offset = sequence - 3
            if offset % 3 == 0:
                recorded_at = f"2026-11-02T07:{offset:02d}:00+00:00"
            elif offset % 3 == 1:
                recorded_at = f"2026-11-01T12:{offset:02d}:00"
            else:
                recorded_at = "2026-11-01T99:99:99+00:00"
            digest = f"{sequence:064x}"
            rows.append({
                "id": identity("job-description", job_id, sequence),
                "job_id": job_id, "sequence": sequence, "candidate_id": None,
                "description_hash": digest, "material_hash": digest,
                "description": f"Newer masked candidate revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.job_description_revisions.insert(), rows)

        response = self._get_for_window(
            "profile-a", day="2026-11-01",
            clock_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["cutoff_start"], "2026-11-01T05:00:00+00:00")
        self.assertEqual(payload["cutoff_end"], "2026-11-02T06:00:00+00:00")
        self.assertEqual(
            {item["job_id"]: (item["kind"], item["event_at"]) for item in payload["items"]},
            {job_id: ("MATERIAL_CHANGE", "2026-11-01T05:00:00+00:00")},
        )
        self._assert_no_application_or_operation_side_effect()

    def test_material_change_keyset_pagination_crosses_page_boundary_without_skip_or_dup(self):
        # 505 total sequence>=2 rows inside the +/-1 day padded SQL window for
        # America/Chicago fall-back day 2026-11-01:
        # [2026-10-31T05:00:00+00:00, 2026-11-03T06:00:00+00:00).
        # Page 1 (page_size=500) is completely filled by page-job-a seq 2..501,
        # all out-of-window, naive, or malformed. Valid in-window revisions for
        # page-job-a (seq 502..504) and page-job-b (seq 2..3) sit on page 2.
        # seq 503 (later UTC 05:30+00:00, lower sequence) must win over seq 504
        # (earlier UTC 05:00+00:00, higher sequence), proving selection orders by
        # UTC timestamp rather than sequence alone. Equal-UTC differing-offset
        # tie-breaking is not separately asserted here because the API exposes
        # only the normalized UTC event_at timestamp, not the winning sequence.
        job_a = "page-job-a"
        job_b = "page-job-b"
        self._add_match_event_job(job_a, job_a, matched_at="2026-10-31T12:00:00+00:00")
        self._add_match_event_job(job_b, job_b, matched_at="2026-10-31T12:00:00+00:00")

        rows = [{
            "id": identity("job-description", job_a, 1),
            "job_id": job_a, "sequence": 1, "candidate_id": None,
            "description_hash": f"{1:064x}", "material_hash": f"{1:064x}",
            "description": "Baseline revision 1", "salary": {},
            "location": None, "remote_policy": {}, "observed_at": None,
            "recorded_at": "2026-10-31T11:00:00+00:00",
        }]
        for sequence in range(2, 501):
            offset = sequence - 2
            if offset % 3 == 0:
                recorded_at = f"2026-11-02T{7 + (offset // 60):02d}:{offset % 60:02d}:00+00:00"
            elif offset % 3 == 1:
                recorded_at = f"2026-11-01T{10 + (offset // 60):02d}:{offset % 60:02d}:00"
            else:
                recorded_at = "2026-11-01T99:99:99+00:00"
            digest = f"{sequence:064x}"
            rows.append({
                "id": identity("job-description", job_a, sequence),
                "job_id": job_a, "sequence": sequence, "candidate_id": None,
                "description_hash": digest, "material_hash": digest,
                "description": f"Page 1 filler revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            })
        # Exact page-1 boundary row (500th row of sequence>=2): valid UTC before
        # cutoff_start so it is outside the review window yet serves as the
        # valid predecessor for seq 502 on page 2. seq 503 has a later UTC
        # instant than higher-sequence seq 504 (both valid in-window non-UTC
        # offsets) so UTC timestamp selection wins over sequence order.
        for sequence, recorded_at in (
            (501, "2026-10-31T13:00:00+00:00"),
            (502, "2026-11-01T00:00:00-05:00"),
            (503, "2026-11-02T10:30:00+05:00"),
            (504, "2026-11-01T23:00:00-06:00"),
        ):
            digest = f"{sequence:064x}"
            rows.append({
                "id": identity("job-description", job_a, sequence),
                "job_id": job_a, "sequence": sequence, "candidate_id": None,
                "description_hash": digest, "material_hash": digest,
                "description": f"Boundary revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            })
        for sequence, recorded_at in (
            (1, "2026-10-31T11:00:00+00:00"),
            (2, "2026-11-01T06:15:00+00:00"),
            (3, "2026-11-01T06:20:00+00:00"),
        ):
            digest = f"b{sequence:063x}"
            rows.append({
                "id": identity("job-description", job_b, sequence),
                "job_id": job_b, "sequence": sequence, "candidate_id": None,
                "description_hash": digest, "material_hash": digest,
                "description": f"Page 2 second-job revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.job_description_revisions.insert(), rows)

        response = self._get_for_window(
            "profile-a", day="2026-11-01",
            clock_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["cutoff_start"], "2026-11-01T05:00:00+00:00")
        self.assertEqual(payload["cutoff_end"], "2026-11-02T06:00:00+00:00")
        self.assertEqual(
            [(item["job_id"], item["kind"], item["event_at"]) for item in payload["items"]],
            [
                (job_a, "MATERIAL_CHANGE", "2026-11-02T05:30:00+00:00"),
                (job_b, "MATERIAL_CHANGE", "2026-11-01T06:20:00+00:00"),
            ],
        )
        self._assert_no_application_or_operation_side_effect()

    def test_later_invalid_revision_does_not_mask_earlier_valid_material_change(self):
        # America/Chicago fall-back day 2026-11-01 window:
        # [2026-11-01T05:00:00+00:00, 2026-11-02T06:00:00+00:00).
        # Each case has a valid material change at sequence 2 (2026-11-01T06:00Z)
        # followed by a later in-window sequence 3 row that is not itself a valid
        # material change. The later invalid row must not hide the earlier valid
        # in-window material change.
        cases = {
            "mask-nonmaterial": ("b" * 64, "b" * 64,
                                 identity("job-description", "mask-nonmaterial", 3),
                                 "Non-material revision 3"),
            "mask-wrong-id": ("b" * 64, "c" * 64,
                              "mask-wrong-id-wrong-revision-id",
                              "Mismatched revision 3"),
            "mask-bad-hash": ("b" * 64, "not-a-sha256-hash",
                              identity("job-description", "mask-bad-hash", 3),
                              "Invalid hash revision 3"),
        }
        control_job = "control-later-valid"
        self._add_match_event_job(control_job, control_job,
                                  matched_at="2026-10-31T12:00:00+00:00")
        rows = []
        for job_id, (sequence2_hash, sequence3_hash, sequence3_id, description3) in cases.items():
            self._add_match_event_job(job_id, job_id,
                                      matched_at="2026-10-31T12:00:00+00:00")
            rows.extend([
                {
                    "id": identity("job-description", job_id, 1),
                    "job_id": job_id, "sequence": 1, "candidate_id": None,
                    "description_hash": "a" * 64, "material_hash": "a" * 64,
                    "description": "Baseline revision 1", "salary": {},
                    "location": None, "remote_policy": {}, "observed_at": None,
                    "recorded_at": "2026-10-31T11:00:00+00:00",
                },
                {
                    "id": identity("job-description", job_id, 2),
                    "job_id": job_id, "sequence": 2, "candidate_id": None,
                    "description_hash": sequence2_hash, "material_hash": sequence2_hash,
                    "description": "Valid material change 2", "salary": {},
                    "location": None, "remote_policy": {}, "observed_at": None,
                    "recorded_at": "2026-11-01T06:00:00+00:00",
                },
                {
                    "id": sequence3_id,
                    "job_id": job_id, "sequence": 3, "candidate_id": None,
                    "description_hash": sequence3_hash, "material_hash": sequence3_hash,
                    "description": description3, "salary": {},
                    "location": None, "remote_policy": {}, "observed_at": None,
                    "recorded_at": "2026-11-01T07:00:00+00:00",
                },
            ])
        for sequence, recorded_at, digest in (
            (1, "2026-10-31T11:00:00+00:00", "1" * 64),
            (2, "2026-11-01T06:00:00+00:00", "2" * 64),
            (3, "2026-11-01T07:00:00+00:00", "3" * 64),
        ):
            rows.append({
                "id": identity("job-description", control_job, sequence),
                "job_id": control_job, "sequence": sequence, "candidate_id": None,
                "description_hash": digest, "material_hash": digest,
                "description": f"Control revision {sequence}", "salary": {},
                "location": None, "remote_policy": {}, "observed_at": None,
                "recorded_at": recorded_at,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.job_description_revisions.insert(), rows)

        response = self._get_for_window(
            "profile-a", day="2026-11-01",
            clock_at=datetime(2026, 11, 2, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["cutoff_start"], "2026-11-01T05:00:00+00:00")
        self.assertEqual(payload["cutoff_end"], "2026-11-02T06:00:00+00:00")
        self.assertEqual(
            {item["job_id"]: (item["kind"], item["event_at"]) for item in payload["items"]},
            {
                "mask-nonmaterial": ("MATERIAL_CHANGE", "2026-11-01T06:00:00+00:00"),
                "mask-wrong-id": ("MATERIAL_CHANGE", "2026-11-01T06:00:00+00:00"),
                "mask-bad-hash": ("MATERIAL_CHANGE", "2026-11-01T06:00:00+00:00"),
                control_job: ("MATERIAL_CHANGE", "2026-11-01T07:00:00+00:00"),
            },
        )
        self._assert_no_application_or_operation_side_effect()

    def test_replay_reads_back_durable_decision_when_job_leaves_candidate_scan(self):
        version = self.store.profile("profile-a")["version"]
        first = self._decision("profile-a", profile_version=version)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "REVIEWED")
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)

        # The canonical job still exists, but its current-profile match is gone,
        # so a bounded candidate scan no longer includes it.
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(m.matches.c.job_id == "job-1"))
        self.assertEqual(self._get("profile-a").json()["items"], [])

        replay = self._decision("profile-a", profile_version=version)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        conflict = self._decision(
            "profile-a", status="SNOOZED", profile_version=version,
            snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_CONFLICT")
        self.assertEqual(self._decision_event_state(), events)
        self._assert_no_application_or_operation_side_effect()

    def test_source_date_evidence_skips_unusable_claims_and_records_unknown_dates(self):
        cases = {
            "evidence-masked-nonstring": {
                "raw": {"posted_at": {"unexpected": True}, "date_posted": " 2026-12-01 "},
                "reported": None,
                "posted_at": "2026-12-01",
                "date_unknown": False,
            },
            "evidence-masked-invalid": {
                "raw": {"posted_at": "not-a-date", "datePosted": "2026-12-03"},
                "reported": None,
                "posted_at": "2026-12-03",
                "date_unknown": False,
            },
            "evidence-reported-fallback": {
                "raw": {"posted_at": 1734192000},
                "reported": "2026-12-02T10:00:00+00:00",
                "posted_at": "2026-12-02T10:00:00+00:00",
                "date_unknown": False,
            },
            "evidence-blank-date": {
                "raw": {"posted_at": "   "},
                "reported": None,
                "posted_at": None,
                "date_unknown": True,
            },
            "evidence-invalid-date": {
                "raw": {"posted_at": "not-a-date"},
                "reported": None,
                "posted_at": None,
                "date_unknown": True,
            },
        }
        for index, (job_id, case) in enumerate(cases.items()):
            self._add_match_event_job(
                job_id, job_id, matched_at=f"2026-12-14T15:{index:02d}:00+00:00",
            )
            with self.store.engine.begin() as connection:
                if case["reported"] is not None:
                    connection.execute(m.jobs.update().where(
                        m.jobs.c.id == job_id,
                    ).values(attributes={"reported_posted_at": case["reported"]}))
                connection.execute(m.postings.insert(), {
                    "id": f"posting-{job_id}", "job_id": job_id,
                    "source": "Evidence Board",
                    "source_job_id": f"source-{job_id}",
                    "source_url": f"https://jobs.example.invalid/{job_id}",
                    "application_url": f"https://jobs.example.invalid/{job_id}",
                    "raw": case["raw"], "fetched_at": "2026-12-14T14:00:00Z",
                })

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), set(cases) | {"job-1"})
        for job_id, case in cases.items():
            with self.subTest(job_id=job_id):
                item = items[job_id]
                self.assertEqual(item["source_evidence"], [{
                    "source": "Evidence Board",
                    "url": f"https://jobs.example.invalid/{job_id}",
                    "posted_at": case["posted_at"],
                }])
                date_unknown = "The source-reported posted date is unknown." in item["unknowns"]
                self.assertIs(date_unknown, case["date_unknown"])
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

    def test_mixed_source_date_claims_replay_with_durable_review_and_policy_change(self):
        job_id = "mixed-claims"
        matched_at = "2026-12-14T15:05:00+00:00"
        self._add_match_event_job(job_id, "Mixed Claims Role", matched_at=matched_at)
        profile_b = self.store.profile("profile-b")
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert(), {
                "id": f"match-profile-b-{job_id}", "job_id": job_id,
                "profile_id": "profile-b", "profile_version": profile_b["version"],
                "score": 75, "missing": ["salary not provided"],
                "components": {"matched": ["Python matches approved evidence"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-b",
                                job_id, profile_b["version"]),
                "entity_id": "profile-b", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile_b["version"]},
                "timestamp": matched_at,
            })
            connection.execute(m.postings.insert(), [
                {
                    "id": "mixed-posting-a", "job_id": job_id,
                    "source": "Mixed Board A", "source_job_id": "mixed-source-a",
                    "source_url": "https://jobs.example.invalid/mixed-a",
                    "application_url": "https://jobs.example.invalid/mixed-a",
                    "raw": {"posted_at": "2026-12-14"},
                    "fetched_at": "2026-12-14T14:00:00Z",
                },
                {
                    "id": "mixed-posting-b", "job_id": job_id,
                    "source": "Mixed Board B", "source_job_id": "mixed-source-b",
                    "source_url": "https://jobs.example.invalid/mixed-b",
                    "application_url": "https://jobs.example.invalid/mixed-b",
                    "raw": {"posted_at": {"unexpected": True}},
                    "fetched_at": "2026-12-14T14:05:00Z",
                },
            ])

        before_read = self._read_state()
        first = self._get("profile-a")
        second = self._get("profile-a")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), second.json())
        first_items = first.json()["items"]
        self.assertEqual([item["job_id"] for item in first_items].count(job_id), 1)
        item = next(item for item in first_items if item["job_id"] == job_id)
        self.assertEqual(item["match_rationale"], ["Mixed Claims Role"])
        self.assertEqual({source["source"]: source for source in item["source_evidence"]}, {
            "Mixed Board A": {
                "source": "Mixed Board A",
                "url": "https://jobs.example.invalid/mixed-a",
                "posted_at": "2026-12-14",
            },
            "Mixed Board B": {
                "source": "Mixed Board B",
                "url": "https://jobs.example.invalid/mixed-b",
                "posted_at": None,
            },
        })
        self.assertEqual(item["unknowns"], [
            "The source-reported posted date is unknown.",
        ])
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="mixed-review-1",
            job_id=job_id,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)
        self.assertNotIn(
            job_id, [item["job_id"] for item in self._get("profile-a").json()["items"]],
        )
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="mixed-review-1",
            job_id=job_id,
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        conflict = self._decision(
            "profile-a", status="SNOOZED", request_id="mixed-review-1",
            job_id=job_id, snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_CONFLICT")
        self.assertEqual(self._decision_event_state(), events)

        def mixed_item_from_profile_b():
            response = self._get("profile-b")
            self.assertEqual(response.status_code, 200, response.text)
            matches = [
                item for item in response.json()["items"] if item["job_id"] == job_id
            ]
            self.assertEqual(len(matches), 1)
            return matches[0]

        with self.store.engine.begin() as connection:
            connection.execute(m.postings.update().where(
                m.postings.c.id == "mixed-posting-b",
            ).values(raw={"posted_at": "2026-12-15", "date_posted": "2026-12-14"}))
        changed = mixed_item_from_profile_b()
        self.assertEqual(
            {source["source"]: source["posted_at"] for source in changed["source_evidence"]},
            {"Mixed Board A": "2026-12-14", "Mixed Board B": "2026-12-15"},
        )
        self.assertNotIn(
            "The source-reported posted date is unknown.", changed["unknowns"],
        )

        with self.store.engine.begin() as connection:
            connection.execute(m.postings.update().where(
                m.postings.c.id == "mixed-posting-b",
            ).values(raw={"posted_at": {"unexpected": True}}))
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(attributes={"reported_posted_at": "2026-12-16T09:00:00+00:00"}))
        fallback = mixed_item_from_profile_b()
        self.assertEqual(
            {source["source"]: source["posted_at"] for source in fallback["source_evidence"]},
            {
                "Mixed Board A": "2026-12-14",
                "Mixed Board B": "2026-12-16T09:00:00+00:00",
            },
        )
        self.assertNotIn(
            "The source-reported posted date is unknown.", fallback["unknowns"],
        )

        with self.store.engine.begin() as connection:
            connection.execute(m.postings.update().where(
                m.postings.c.id == "mixed-posting-b",
            ).values(raw={"posted_at": "not-a-date"}))
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == job_id,
            ).values(attributes={"reported_posted_at": "not-a-date"}))
        unusable = mixed_item_from_profile_b()
        self.assertEqual(
            {source["source"]: source["posted_at"] for source in unusable["source_evidence"]},
            {"Mixed Board A": "2026-12-14", "Mixed Board B": None},
        )
        self.assertIn(
            "The source-reported posted date is unknown.", unusable["unknowns"],
        )

        self.assertNotIn(
            job_id, [item["job_id"] for item in self._get("profile-a").json()["items"]],
        )
        final_replay = self._decision(
            "profile-a", status="REVIEWED", request_id="mixed-review-1",
            job_id=job_id,
        )
        self.assertEqual(final_replay.status_code, 200, final_replay.text)
        self.assertEqual(final_replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)
        self._assert_no_application_or_operation_side_effect()

    def test_older_review_remains_durable_over_later_timed_snooze_across_boundary(self):
        current_time = [datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc)]
        self.client.close()
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(app)
        version = self._get("profile-a").json()["profile_version"]
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="older-review",
            profile_version=version,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEWED")
        # A later upstream/stale timed snooze spans the local day boundary.
        later_snooze = persist_daily_review_decision(
            self.store, "profile-a", "job-1", "SNOOZED", "later-timed-snooze",
            snooze_until="2026-12-15T06:00:00+00:00",
            expected_profile_version=version,
        )
        events = self._decision_event_state()
        self.assertEqual(sorted(row[2]["sequence"] for row in events), [1, 2])
        self.assertEqual(
            {row[2]["sequence"]: row[2]["status"] for row in events},
            {1: "REVIEWED", 2: "SNOOZED"},
        )

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        reopened_app = FastAPI()
        reopened_app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(reopened_app)

        current_time[0] = datetime(2026, 12, 15, 5, 59, 59, tzinfo=timezone.utc)
        before_boundary = self._get("profile-a")
        self.assertEqual(before_boundary.status_code, 200, before_boundary.text)
        self.assertEqual(before_boundary.json()["items"], [])

        # After the local day boundary the snooze has expired, but the older
        # durable review must still keep the canonical job hidden on cutoff replay.
        current_time[0] = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
        cutoff_replay = self._get("profile-a")
        self.assertEqual(cutoff_replay.status_code, 200, cutoff_replay.text)
        self.assertEqual(cutoff_replay.json()["cutoff_start"], "2026-12-14T06:00:00+00:00")
        self.assertEqual(cutoff_replay.json()["cutoff_end"], "2026-12-15T06:00:00+00:00")
        self.assertEqual(cutoff_replay.json()["items"], [])

        replay_review = self._decision(
            "profile-a", status="REVIEWED", request_id="older-review",
            profile_version=version,
        )
        self.assertEqual(replay_review.status_code, 200, replay_review.text)
        self.assertEqual(replay_review.json(), reviewed.json())
        replay_snooze = self._decision(
            "profile-a", status="SNOOZED", request_id="later-timed-snooze",
            profile_version=version, snooze_until="2026-12-15T06:00:00+00:00",
        )
        self.assertEqual(replay_snooze.status_code, 200, replay_snooze.text)
        self.assertEqual(replay_snooze.json(), reviewed.json())
        refused = self._decision(
            "profile-a", status="REVIEWED", request_id="new-after-review",
            profile_version=version,
        )
        self.assertEqual(refused.status_code, 404, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "DAILY_REVIEW_JOB_NOT_SELECTED")
        self.assertEqual(later_snooze["status"], "REVIEWED")
        self.assertEqual(self._decision_event_state(), events)
        self._assert_no_application_or_operation_side_effect()

    def test_terminal_review_survives_job_merge_and_alias_change_before_next_day_retry(self):
        from services.audit_history import record_job_merged

        current_time = [datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc)]
        self.client.close()
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(app)
        version = self._get("profile-a").json()["profile_version"]
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="merge-review-1",
            profile_version=version,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        decision_events = self._decision_event_state()
        self.assertEqual(len(decision_events), 1)
        self._add_material_revision_pair(
            "job-1", prev_recorded_at="2026-12-14T11:00:00+00:00",
            curr_recorded_at="2026-12-15T08:00:00+00:00", seed="a",
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert(), {
                "id": "merged-posting-a", "job_id": "job-1",
                "source": "Merged Board Alias", "source_job_id": "merged-source-a",
                "source_url": "https://jobs.example.invalid/merged-a",
                "application_url": "https://jobs.example.invalid/merged-a",
                "raw": {"posted_at": "2026-12-15"},
                "fetched_at": "2026-12-15T09:00:00Z",
            })
            connection.execute(m.postings.update().where(
                m.postings.c.id == "posting-1",
            ).values(
                source="Fixture Board Alias",
                source_job_id="source-job-1-alias",
                source_url="https://jobs.example.invalid/job-1-alias",
            ))
            record_job_merged(connection, "profile-a", "job-1", "merged-posting-a")

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        reopened_app = FastAPI()
        reopened_app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(reopened_app)
        current_time[0] = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)

        next_day = self.client.get("/profiles/profile-a/daily-review-inbox", params={
            "day": "2026-12-15", "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(next_day.status_code, 200, next_day.text)
        self.assertEqual(next_day.json()["cutoff_start"], "2026-12-15T06:00:00+00:00")
        self.assertEqual(next_day.json()["cutoff_end"], "2026-12-15T12:00:00+00:00")
        self.assertEqual(next_day.json()["items"], [])
        replay_day = self._get("profile-a")
        self.assertEqual(replay_day.status_code, 200, replay_day.text)
        self.assertEqual(replay_day.json()["items"], [])
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="merge-review-1",
            profile_version=version,
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        refused = self._decision(
            "profile-a", status="REVIEWED", request_id="merge-new-decision",
            profile_version=version,
        )
        self.assertEqual(refused.status_code, 404, refused.text)
        self.assertEqual(refused.json()["detail"]["code"], "DAILY_REVIEW_JOB_NOT_SELECTED")
        self.assertEqual(self._decision_event_state(), decision_events)
        with self.store.engine.connect() as connection:
            postings = [dict(row) for row in connection.execute(
                select(m.postings).where(m.postings.c.job_id == "job-1")
                .order_by(m.postings.c.id),
            ).mappings()]
            merged_events = [dict(row) for row in connection.execute(
                select(m.audit).where(m.audit.c.action == "JOB_MERGED"),
            ).mappings()]
        self.assertEqual(
            [(row["id"], row["source"], row["source_job_id"]) for row in postings],
            [
                ("merged-posting-a", "Merged Board Alias", "merged-source-a"),
                ("posting-1", "Fixture Board Alias", "source-job-1-alias"),
            ],
        )
        self.assertEqual(len(merged_events), 1)
        self.assertEqual(merged_events[0]["payload"]["job_id"], "job-1")
        self._assert_no_application_or_operation_side_effect()

    def test_rationale_and_unknowns_skip_blank_or_unusable_values(self):
        job_id = "blank-evidence"
        self._add_match_event_job(
            job_id, "Blank Evidence Role", matched_at="2026-12-14T15:30:00+00:00",
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "profile-a",
            ).values(
                missing=["salary not provided", "   ", "", 7],
                components={"matched": [
                    "   ", "  Python matches approved evidence  ", "", 5,
                ]},
            ))

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(
            items[job_id]["match_rationale"], ["Python matches approved evidence"],
        )
        self.assertEqual(items[job_id]["unknowns"], [
            "salary not provided",
            "Source posting evidence is unavailable.",
        ])
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

    def test_canonical_group_match_context_preserves_rationale_and_records_unknowns(self):
        cases = {
            "group-withheld-max": {
                "first": (80, ["salary not provided"], {"matched": []}),
                "second": (
                    None, [], {"matched": ["Python matches approved evidence"]},
                ),
                "rationale": ["Python matches approved evidence"],
                "unknowns": [
                    "salary not provided",
                    "Match rationale is unavailable for some match evidence.",
                    "Match score is withheld for some match evidence.",
                    "Source posting evidence is unavailable.",
                ],
            },
            "group-eligible-max": {
                "first": (
                    None, [], {"matched": ["Distributed systems match approved evidence"]},
                ),
                "second": (90, ["salary not provided"], {"matched": []}),
                "rationale": ["Distributed systems match approved evidence"],
                "unknowns": [
                    "salary not provided",
                    "Match rationale is unavailable for some match evidence.",
                    "Match score is withheld for some match evidence.",
                    "Source posting evidence is unavailable.",
                ],
            },
            "group-combined-rationale": {
                "first": (
                    None, [], {"matched": ["Python matches approved evidence"]},
                ),
                "second": (
                    85, [], {"matched": ["Distributed systems match approved evidence"]},
                ),
                "rationale": [
                    "Python matches approved evidence",
                    "Distributed systems match approved evidence",
                ],
                "unknowns": [
                    "Match score is withheld for some match evidence.",
                    "Source posting evidence is unavailable.",
                ],
            },
            "eligible-no-rationale": {
                "first": (80, ["salary not provided"], {"matched": []}),
                "second": None,
                "rationale": [],
                "unknowns": [
                    "salary not provided",
                    "Match rationale is unavailable.",
                    "Source posting evidence is unavailable.",
                ],
            },
            "withheld-rationale-only": {
                "first": (
                    None, [], {"matched": ["API integration matches approved evidence"]},
                ),
                "second": None,
                "rationale": ["API integration matches approved evidence"],
                "unknowns": [
                    "Match score is withheld.",
                    "Source posting evidence is unavailable.",
                ],
            },
        }
        for index, (job_id, case) in enumerate(cases.items()):
            self._add_match_event_job(
                job_id, job_id, matched_at=f"2026-12-14T15:{index:02d}:00+00:00",
            )
            score, missing, components = case["first"]
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.update().where(
                    m.matches.c.job_id == job_id,
                    m.matches.c.profile_id == "profile-a",
                ).values(score=score, missing=missing, components=components))
                if case["second"] is not None:
                    second_score, second_missing, second_components = case["second"]
                    connection.execute(m.matches.insert(), {
                        "id": f"zzz-second-{job_id}", "job_id": job_id,
                        "profile_id": "profile-a",
                        "profile_version": self.store.profile("profile-a")["version"],
                        "score": second_score, "missing": second_missing,
                        "components": second_components,
                    })

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        by_job = {}
        for item in items:
            by_job.setdefault(item["job_id"], []).append(item)
        self.assertEqual(
            [len(by_job[job_id]) for job_id in cases], [1] * len(cases),
        )
        for job_id, case in cases.items():
            with self.subTest(job_id=job_id):
                item = by_job[job_id][0]
                self.assertEqual(item["match_rationale"], case["rationale"])
                self.assertEqual(item["unknowns"], case["unknowns"])
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

    def test_match_groups_isolate_current_profile_version_and_profile_only(self):
        old_version = self.store.profile("profile-a")["version"]
        changed = dict(self.store.profile("profile-a"))
        changed["name"] = "Fixture A changed"
        self.store.save_profile(changed)
        current_version = self.store.profile("profile-a")["version"]
        self.assertNotEqual(old_version, current_version)
        profile_b_version = self.store.profile("profile-b")["version"]

        job_id = "isolation-mixed"
        matched_at = "2026-12-14T15:05:00+00:00"
        self._add_match_event_job(job_id, "Isolation Mixed Role", matched_at=matched_at)
        old_only_job = "isolation-old-only"
        self._add_match_event_job(
            old_only_job, "Isolation Old Only Role", matched_at="2026-12-14T15:06:00+00:00",
        )
        other_only_job = "isolation-other-only"
        self._add_match_event_job(
            other_only_job, "Isolation Other Only Role",
            matched_at="2026-12-14T15:07:00+00:00",
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == "profile-a",
            ).values(
                score=80, missing=["current missing"], components={"matched": []},
            ))
            connection.execute(m.matches.insert(), [
                {
                    "id": f"zzz-current-withheld-{job_id}", "job_id": job_id,
                    "profile_id": "profile-a", "profile_version": current_version,
                    "score": None, "missing": [],
                    "components": {"matched": ["Current in-scope withheld rationale"]},
                },
                {
                    "id": f"zzz-old-version-{job_id}", "job_id": job_id,
                    "profile_id": "profile-a", "profile_version": old_version,
                    "score": 95, "missing": [],
                    "components": {"matched": ["Old profile version rationale"]},
                },
                {
                    "id": f"zzz-other-profile-{job_id}", "job_id": job_id,
                    "profile_id": "profile-b", "profile_version": profile_b_version,
                    "score": 95, "missing": [],
                    "components": {"matched": ["Other profile rationale"]},
                },
                {
                    "id": f"old-only-row-{old_only_job}", "job_id": old_only_job,
                    "profile_id": "profile-a", "profile_version": old_version,
                    "score": 95, "missing": [],
                    "components": {"matched": ["Old only rationale"]},
                },
                {
                    "id": f"other-only-row-{other_only_job}", "job_id": other_only_job,
                    "profile_id": "profile-b", "profile_version": profile_b_version,
                    "score": 95, "missing": [],
                    "components": {"matched": ["Other only rationale"]},
                },
            ])
            connection.execute(m.matches.delete().where(
                m.matches.c.job_id.in_([old_only_job, other_only_job]),
                m.matches.c.profile_id == "profile-a",
            ))
            connection.execute(m.audit.insert(), [
                {
                    "id": identity(
                        "profile-audit", "MATCH_SCORED", "profile-b", job_id,
                        profile_b_version,
                    ),
                    "entity_id": "profile-b", "action": "MATCH_SCORED",
                    "payload": {"job_id": job_id, "profile_version": profile_b_version},
                    "timestamp": matched_at,
                },
                {
                    "id": identity(
                        "profile-audit", "MATCH_SCORED", "profile-b", other_only_job,
                        profile_b_version,
                    ),
                    "entity_id": "profile-b", "action": "MATCH_SCORED",
                    "payload": {
                        "job_id": other_only_job, "profile_version": profile_b_version,
                    },
                    "timestamp": "2026-12-14T15:07:00+00:00",
                },
            ])

        before_read = self._read_state()
        profile_a_response = self._get("profile-a")
        profile_b_response = self._get("profile-b")
        self.assertEqual(profile_a_response.status_code, 200, profile_a_response.text)
        self.assertEqual(profile_b_response.status_code, 200, profile_b_response.text)
        profile_a_items = {
            item["job_id"]: item for item in profile_a_response.json()["items"]
        }
        profile_b_items = {
            item["job_id"]: item for item in profile_b_response.json()["items"]
        }
        self.assertEqual(set(profile_a_items), {job_id})
        self.assertEqual(
            set(profile_b_items), {job_id, other_only_job, "job-1"},
        )
        self.assertEqual(
            profile_a_items[job_id]["match_rationale"],
            ["Current in-scope withheld rationale"],
        )
        self.assertEqual(profile_a_items[job_id]["unknowns"], [
            "current missing",
            "Match rationale is unavailable for some match evidence.",
            "Match score is withheld for some match evidence.",
            "Source posting evidence is unavailable.",
        ])
        self.assertEqual(
            profile_b_items[job_id]["match_rationale"],
            ["Other profile rationale"],
        )
        self.assertEqual(profile_b_items[job_id]["unknowns"], [
            "Source posting evidence is unavailable.",
        ])
        self.assertEqual(
            profile_b_items[other_only_job]["match_rationale"],
            ["Other only rationale"],
        )
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="isolation-review",
            profile_version=current_version, job_id=job_id,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="isolation-review",
            profile_version=current_version, job_id=job_id,
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertNotIn(
            job_id, [item["job_id"] for item in self._get("profile-a").json()["items"]],
        )
        self.assertEqual(
            {item["job_id"]: item for item in self._get("profile-b").json()["items"]}[job_id],
            profile_b_items[job_id],
        )
        self.assertEqual(self._decision_event_state(), events)
        self._assert_no_application_or_operation_side_effect()

    def test_bounded_scan_marks_unscored_rationale_probe_group_truncated(self):
        profile = self.store.profile("profile-a")
        job_rows = []
        route_rows = []
        match_rows = []
        audit_rows = []
        for index in range(499):
            job_id = f"bounded-{index:03d}"
            job_rows.append({
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": f"Bounded role {index:03d}",
                "description": "Synthetic bounded description", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            route_rows.append({
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            match_rows.append({
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 50, "missing": [], "components": {"matched": ["Python"]},
            })
            audit_rows.append({
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                job_id, profile["version"]),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-13T15:00:00+00:00",
            })
        probe_id = "z-unscored-rationale-probe"
        matched_at = "2026-12-14T15:30:00+00:00"
        job_rows.append({
            "id": probe_id, "company_id": "company-1", "requisition": probe_id,
            "title": "Unscored rationale probe",
            "description": "Synthetic probe description", "skills": [],
            "location": "Remote", "remote_type": "REMOTE", "attributes": {},
        })
        route_rows.append({
            "id": f"route-{probe_id}", "job_id": probe_id, "company_id": "company-1",
            "provider": "fixture", "tenant": "fixture", "requisition": probe_id,
            "url": f"https://jobs.example.invalid/{probe_id}",
        })
        match_rows.extend([
            {
                "id": f"match-profile-a-{probe_id}", "job_id": probe_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": None, "missing": ["current probe missing"],
                "components": {"matched": ["Current probe rationale"]},
            },
            {
                "id": f"zzz-old-version-{probe_id}", "job_id": probe_id,
                "profile_id": "profile-a", "profile_version": "0" * 64,
                "score": 95, "missing": [],
                "components": {"matched": ["Old probe rationale"]},
            },
            {
                "id": f"zzz-other-profile-{probe_id}", "job_id": probe_id,
                "profile_id": "profile-b",
                "profile_version": self.store.profile("profile-b")["version"],
                "score": 95, "missing": [],
                "components": {"matched": ["Other probe rationale"]},
            },
        ])
        audit_rows.append({
            "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                            probe_id, profile["version"]),
            "entity_id": "profile-a", "action": "MATCH_SCORED",
            "payload": {"job_id": probe_id, "profile_version": profile["version"]},
            "timestamp": matched_at,
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), job_rows)
            connection.execute(m.routes.insert(), route_rows)
            connection.execute(m.matches.insert(), match_rows)
            connection.execute(m.audit.insert(), audit_rows)

        with patch("apps.api.daily_review_inbox_routes._source_evidence", return_value=[]):
            response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["candidate_scan_truncated"])
        self.assertFalse(payload["has_more"])
        self.assertEqual([item["job_id"] for item in payload["items"]], ["job-1"])
        self.assertEqual(self._decision_event_state(), [])


    def test_bounded_scan_detects_eligible_unscored_group_beyond_stale_page(self):
        profile_a = self.store.profile("profile-a")
        job_rows = []
        route_rows = []
        match_rows = []
        audit_rows = []
        for index in range(500):
            stale = index >= 250
            job_id = f"{'stale' if stale else 'withheld'}-{index:03d}"
            title = f"A {'stale' if stale else 'withheld'} group {index:03d}"
            job_rows.append({
                "id": job_id, "company_id": "company-1", "requisition": job_id,
                "title": title, "description": "Synthetic bounded group",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            route_rows.append({
                "id": f"route-{job_id}", "job_id": job_id, "company_id": "company-1",
                "provider": "fixture", "tenant": "fixture", "requisition": job_id,
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            match_rows.append({
                "id": f"match-profile-a-{job_id}", "job_id": job_id,
                "profile_id": "profile-a",
                "profile_version": "0" * 64 if stale else profile_a["version"],
                "score": 95 if stale else None, "missing": [],
                "components": {
                    "matched": ["Stale profile rationale"] if stale else [],
                },
            })
            if not stale:
                # A current-version withheld group with no rationale is not eligible.
                pass
        eligible_id = "z-eligible-unscored"
        matched_at = "2026-12-14T15:30:00+00:00"
        job_rows.append({
            "id": eligible_id, "company_id": "company-1", "requisition": eligible_id,
            "title": "Z eligible unscored group",
            "description": "Synthetic eligible unscored group", "skills": [],
            "location": "Remote", "remote_type": "REMOTE", "attributes": {},
        })
        route_rows.append({
            "id": f"route-{eligible_id}", "job_id": eligible_id,
            "company_id": "company-1", "provider": "fixture",
            "tenant": "fixture", "requisition": eligible_id,
            "url": f"https://jobs.example.invalid/{eligible_id}",
        })
        match_rows.append({
            "id": f"match-profile-a-{eligible_id}", "job_id": eligible_id,
            "profile_id": "profile-a", "profile_version": profile_a["version"],
            "score": None, "missing": ["probe missing"],
            "components": {"matched": ["Python matches approved evidence"]},
        })
        audit_rows.append({
            "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                            eligible_id, profile_a["version"]),
            "entity_id": "profile-a", "action": "MATCH_SCORED",
            "payload": {
                "job_id": eligible_id, "profile_version": profile_a["version"],
            },
            "timestamp": matched_at,
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), job_rows)
            connection.execute(m.routes.insert(), route_rows)
            connection.execute(m.matches.insert(), match_rows)
            connection.execute(m.audit.insert(), audit_rows)

        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="bounded-page-review",
            job_id="job-1",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)
        with patch("apps.api.daily_review_inbox_routes._source_evidence", return_value=[]):
            response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["candidate_scan_truncated"])
        self.assertEqual(payload["items"], [])
        self.assertFalse(payload["has_more"])
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="bounded-page-review",
            job_id="job-1",
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)
        profile_b = self._get("profile-b")
        self.assertEqual(profile_b.status_code, 200, profile_b.text)
        self.assertEqual(
            [item["job_id"] for item in profile_b.json()["items"]], ["job-1"],
        )
        self.assertFalse(profile_b.json()["candidate_scan_truncated"])
        self._assert_no_application_or_operation_side_effect()

    def test_replayed_decision_survives_removed_canonical_job_after_reopen(self):
        version = self.store.profile("profile-a")["version"]
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="removed-job-review",
            profile_version=version, job_id="job-1",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)

        current_time = [datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)]
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(m.matches.c.job_id == "job-1"))
            connection.execute(m.postings.delete().where(m.postings.c.job_id == "job-1"))
            connection.execute(m.routes.delete().where(m.routes.c.job_id == "job-1"))
            connection.execute(m.jobs.delete().where(m.jobs.c.id == "job-1"))
        before_read = self._read_state()
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(app)

        cutoff_replay = self._get("profile-a")
        self.assertEqual(cutoff_replay.status_code, 200, cutoff_replay.text)
        self.assertEqual(cutoff_replay.json()["cutoff_start"], "2026-12-14T06:00:00+00:00")
        self.assertEqual(cutoff_replay.json()["cutoff_end"], "2026-12-15T06:00:00+00:00")
        self.assertEqual(cutoff_replay.json()["items"], [])
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="removed-job-review",
            profile_version=version, job_id="job-1",
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        conflict = self._decision(
            "profile-a", status="SNOOZED", request_id="removed-job-review",
            profile_version=version, job_id="job-1",
            snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_CONFLICT")
        new_request = self._decision(
            "profile-a", status="REVIEWED", request_id="removed-job-new",
            profile_version=version, job_id="job-1",
        )
        self.assertEqual(new_request.status_code, 404, new_request.text)
        self.assertEqual(
            new_request.json()["detail"]["code"], "DAILY_REVIEW_JOB_NOT_ELIGIBLE",
        )
        self.assertEqual(self._decision_event_state(), events)
        self.assertEqual(self._read_state(), before_read)
        self._assert_no_application_or_operation_side_effect()

    def test_removed_job_replay_is_isolated_from_other_profile_request_identity(self):
        version_a = self.store.profile("profile-a")["version"]
        reviewed_a = self._decision(
            "profile-a", status="REVIEWED", request_id="shared-request-identity",
            profile_version=version_a, job_id="job-1",
        )
        self.assertEqual(reviewed_a.status_code, 200, reviewed_a.text)
        self._add_match_event_job(
            "job-2", "Profile B Only Role", matched_at="2026-12-14T15:30:00+00:00",
        )
        version_b = self.store.profile("profile-b")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(
                m.matches.c.job_id == "job-2", m.matches.c.profile_id == "profile-a",
            ))
            connection.execute(m.matches.insert(), {
                "id": "match-profile-b-job-2", "job_id": "job-2",
                "profile_id": "profile-b", "profile_version": version_b,
                "score": 85, "missing": ["salary not provided"],
                "components": {"matched": ["Python matches approved evidence"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-b",
                                "job-2", version_b),
                "entity_id": "profile-b", "action": "MATCH_SCORED",
                "payload": {"job_id": "job-2", "profile_version": version_b},
                "timestamp": "2026-12-14T15:30:00+00:00",
            })

        current_time = [datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)]
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(m.matches.c.job_id == "job-1"))
            connection.execute(m.postings.delete().where(m.postings.c.job_id == "job-1"))
            connection.execute(m.routes.delete().where(m.routes.c.job_id == "job-1"))
            connection.execute(m.jobs.delete().where(m.jobs.c.id == "job-1"))
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: current_time[0],
        ))
        self.client = TestClient(app)

        cutoff_a = self._get("profile-a")
        self.assertEqual(cutoff_a.status_code, 200, cutoff_a.text)
        self.assertEqual(cutoff_a.json()["cutoff_end"], "2026-12-15T06:00:00+00:00")
        self.assertEqual(cutoff_a.json()["items"], [])
        replay_a = self._decision(
            "profile-a", status="REVIEWED", request_id="shared-request-identity",
            profile_version=version_a, job_id="job-1",
        )
        self.assertEqual(replay_a.status_code, 200, replay_a.text)
        self.assertEqual(replay_a.json(), reviewed_a.json())
        profile_b_day1 = self.client.get("/profiles/profile-b/daily-review-inbox", params={
            "day": DAY, "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(profile_b_day1.status_code, 200, profile_b_day1.text)
        self.assertEqual(
            [item["job_id"] for item in profile_b_day1.json()["items"]], ["job-2"],
        )
        reviewed_b = self._decision(
            "profile-b", status="REVIEWED", request_id="shared-request-identity",
            profile_version=version_b, job_id="job-2",
        )
        self.assertEqual(reviewed_b.status_code, 200, reviewed_b.text)
        self.assertEqual(reviewed_b.json()["status"], "REVIEWED")
        conflict_b = self._decision(
            "profile-b", status="SNOOZED", request_id="shared-request-identity",
            profile_version=version_b, job_id="job-2",
            snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(conflict_b.status_code, 409, conflict_b.text)
        self.assertEqual(
            conflict_b.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_CONFLICT",
        )
        new_b = self._decision(
            "profile-b", status="REVIEWED", request_id="profile-b-new-request",
            profile_version=version_b, job_id="job-2",
        )
        self.assertEqual(new_b.status_code, 404, new_b.text)
        self.assertEqual(
            new_b.json()["detail"]["code"], "DAILY_REVIEW_JOB_NOT_SELECTED",
        )
        replay_b = self._decision(
            "profile-b", status="REVIEWED", request_id="shared-request-identity",
            profile_version=version_b, job_id="job-2",
        )
        self.assertEqual(replay_b.status_code, 200, replay_b.text)
        self.assertEqual(replay_b.json(), reviewed_b.json())
        replay_a_again = self._decision(
            "profile-a", status="REVIEWED", request_id="shared-request-identity",
            profile_version=version_a, job_id="job-1",
        )
        self.assertEqual(replay_a_again.status_code, 200, replay_a_again.text)
        self.assertEqual(replay_a_again.json(), reviewed_a.json())
        events = self._decision_event_state()
        self.assertEqual(len(events), 2)
        self.assertEqual(
            {row[1] for row in events},
            {
                identity("daily-review-inbox", "profile-a", "job-1"),
                identity("daily-review-inbox", "profile-b", "job-2"),
            },
        )
        profile_b_day1_after = self.client.get(
            "/profiles/profile-b/daily-review-inbox", params={
                "day": DAY, "timezone": ZONE, "limit": 25,
            },
        )
        self.assertEqual(profile_b_day1_after.json()["items"], [])
        self._assert_no_application_or_operation_side_effect()

    def test_old_profile_version_application_state_does_not_resurrect_attention(self):
        old_version = self.store.profile("profile-a")["version"]
        self._add_match_event_job(
            "job-old-version", "Old Version Role",
            matched_at="2026-12-14T15:10:00+00:00",
        )
        self._create_application(
            "profile-a", "job-old-version", "application-old-version",
        )
        self._transition_to(
            "application-old-version", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 18, 30, tzinfo=timezone.utc),
        )
        changed = dict(self.store.profile("profile-a"))
        changed["name"] = "Fixture A changed"
        changed["facts"] = list(changed.get("facts") or []) + [{
            "id": "extra-rust", "text": "Rust", "kind": "skill", "source": "user",
            "verified": True, "user_approved": True, "confidence": 100,
        }]
        self.store.save_profile(changed)
        current_version = self.store.profile("profile-a")["version"]
        self.assertNotEqual(old_version, current_version)

        self._add_match_event_job(
            "job-current-version", "Current Version Role",
            matched_at="2026-12-14T15:20:00+00:00",
        )
        self._create_application(
            "profile-a", "job-current-version", "application-current-version",
        )
        self._transition_to(
            "application-current-version", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 18, 40, tzinfo=timezone.utc),
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert(), {
                "id": "match-profile-a-job-old-version-current",
                "job_id": "job-old-version", "profile_id": "profile-a",
                "profile_version": current_version, "score": 75, "missing": [],
                "components": {"matched": ["Python"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity(
                    "profile-audit", "MATCH_SCORED", "profile-a",
                    "job-old-version", current_version,
                ),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {
                    "job_id": "job-old-version",
                    "profile_version": current_version,
                },
                "timestamp": "2026-12-14T15:30:00+00:00",
            })

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-old-version", "job-current-version"})
        self.assertEqual(items["job-old-version"]["kind"], "NEW_MATCH")
        self.assertEqual(
            items["job-old-version"]["event_at"], "2026-12-14T15:30:00+00:00",
        )
        self.assertEqual(items["job-current-version"]["kind"], "ATTENTION")
        self.assertEqual(self._read_state(), before_read)

    def test_profile_revision_stale_attention_does_not_resurrect_after_reopen_and_alias(self):
        old_version = self.store.profile("profile-a")["version"]
        for job_id, title in (
            ("job-reopen", "Reopen Role"),
            ("job-alias", "Alias Role"),
        ):
            self._add_match_event_job(
                job_id, title, matched_at="2026-12-14T15:00:00+00:00",
            )
        self._create_application("profile-a", "job-reopen", "application-reopen")
        self._persist_preflight(
            "application-reopen", observed_at="2026-12-14T17:05:00+00:00",
        )
        self._persist_document(
            "application-reopen", created_at="2026-12-14T17:10:00+00:00",
        )
        self._create_application("profile-a", "job-alias", "application-alias")
        self._transition_to(
            "application-alias", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 17, 15, tzinfo=timezone.utc),
        )
        changed = dict(self.store.profile("profile-a"))
        changed["name"] = "Fixture A changed"
        changed["facts"] = list(changed.get("facts") or []) + [{
            "id": "extra-rust", "text": "Rust", "kind": "skill", "source": "user",
            "verified": True, "user_approved": True, "confidence": 100,
        }]
        self.store.save_profile(changed)
        current_version = self.store.profile("profile-a")["version"]
        self.assertNotEqual(old_version, current_version)
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-reopen",
            ).values(
                profile_version=current_version, state="PREPARED",
                document_version=2,
            ))
            upsert(connection, m.documents, {
                "id": "document-application-reopen-2",
                "application_id": "application-reopen", "kind": "resume",
                "version": 2, "profile_version": current_version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T18:20:00+00:00",
                "generation_model": None,
                "generation_context": {"claim_validation": {
                    "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
                    "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
                }},
            })
            for job_id in ("job-reopen", "job-alias"):
                connection.execute(m.matches.insert(), {
                    "id": f"match-current-{job_id}", "job_id": job_id,
                    "profile_id": "profile-a", "profile_version": current_version,
                    "score": 75, "missing": [], "components": {"matched": ["Python"]},
                })
                connection.execute(m.audit.insert(), {
                    "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                                   job_id, current_version),
                    "entity_id": "profile-a", "action": "MATCH_SCORED",
                    "payload": {
                        "job_id": job_id, "profile_version": current_version,
                    },
                    "timestamp": "2026-12-14T15:30:00+00:00",
                })
        self._persist_preflight(
            "application-reopen", observed_at="2026-12-14T18:40:00+00:00",
        )
        from services.audit_history import record_job_merged
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert(), {
                "id": "reopen-alias-posting", "job_id": "job-reopen",
                "source": "Fixture Board Alias",
                "source_job_id": "reopen-source-alias",
                "source_url": "https://jobs.example.invalid/reopen-alias",
                "application_url": "https://jobs.example.invalid/reopen-alias",
                "raw": {"posted_at": "2026-12-14"},
                "fetched_at": "2026-12-14T16:00:00+00:00",
            })
            record_job_merged(
                connection, "profile-a", "job-reopen", "reopen-alias-posting",
            )

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {"job-reopen", "job-alias"})
        self.assertEqual(items["job-reopen"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-reopen"]["event_at"], "2026-12-14T18:40:00+00:00",
        )
        self.assertIn(
            "Fixture Board Alias",
            [item["source"] for item in items["job-reopen"]["source_evidence"]],
        )
        self.assertEqual(items["job-alias"]["kind"], "NEW_MATCH")
        self.assertEqual(self._read_state(), before_read)

    def test_reopened_profile_version_ignores_stale_profile_document_signal(self):
        old_version = self.store.profile("profile-a")["version"]
        self._add_match_event_job(
            "job-stale-doc", "Stale Document Role",
            matched_at="2026-12-14T15:00:00+00:00",
        )
        self._create_application("profile-a", "job-stale-doc", "application-stale-doc")
        self._persist_preflight(
            "application-stale-doc", observed_at="2026-12-14T17:05:00+00:00",
        )
        self._persist_document(
            "application-stale-doc", created_at="2026-12-14T17:10:00+00:00",
        )
        changed = dict(self.store.profile("profile-a"))
        changed["name"] = "Fixture A changed"
        changed["facts"] = list(changed.get("facts") or []) + [{
            "id": "extra-rust", "text": "Rust", "kind": "skill", "source": "user",
            "verified": True, "user_approved": True, "confidence": 100,
        }]
        self.store.save_profile(changed)
        current_version = self.store.profile("profile-a")["version"]
        self.assertNotEqual(old_version, current_version)
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-stale-doc",
            ).values(profile_version=current_version, state="PREPARED"))
            connection.execute(m.matches.insert(), {
                "id": "match-current-job-stale-doc", "job_id": "job-stale-doc",
                "profile_id": "profile-a", "profile_version": current_version,
                "score": 75, "missing": [], "components": {"matched": ["Python"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", "profile-a",
                               "job-stale-doc", current_version),
                "entity_id": "profile-a", "action": "MATCH_SCORED",
                "payload": {
                    "job_id": "job-stale-doc", "profile_version": current_version,
                },
                "timestamp": "2026-12-14T15:30:00+00:00",
            })

        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertIn("job-stale-doc", items)
        self.assertEqual(items["job-stale-doc"]["kind"], "NEW_MATCH")
        self.assertEqual(
            items["job-stale-doc"]["event_at"], "2026-12-14T15:30:00+00:00",
        )
        self.assertEqual(self._read_state(), before_read)

    def test_document_blocker_uses_blocking_document_timestamp_not_newer_valid_document(self):
        self._add_match_event_job(
            "job-doc-exact", "Exact Document Role",
            matched_at="2026-12-14T15:00:00+00:00",
        )
        self._create_application("profile-a", "job-doc-exact", "application-doc-exact")
        version = self.store.profile("profile-a")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-doc-exact",
            ).values(document_version=2))
            upsert(connection, m.documents, {
                "id": "document-doc-exact-resume-1",
                "application_id": "application-doc-exact", "kind": "resume",
                "version": 1, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T15:30:00+00:00",
                "generation_model": None,
                "generation_context": {},
            })
            upsert(connection, m.documents, {
                "id": "document-doc-exact-resume-2",
                "application_id": "application-doc-exact", "kind": "resume",
                "version": 2, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T16:00:00+00:00",
                "generation_model": None,
                "generation_context": {},
            })
            upsert(connection, m.documents, {
                "id": "document-doc-exact-cover-2",
                "application_id": "application-doc-exact", "kind": "cover-letter",
                "version": 2, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T18:30:00+00:00",
                "generation_model": None,
                "generation_context": {"claim_validation": {
                    "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
                    "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
                }},
            })
        before_read = self._read_state()
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(items["job-doc-exact"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-doc-exact"]["event_at"], "2026-12-14T16:00:00+00:00",
        )
        self.assertEqual(
            items["job-doc-exact"]["match_rationale"], ["Exact Document Role"],
        )
        self.assertEqual(self._read_state(), before_read)

    def test_terminal_review_survives_newer_document_version_and_alias_repair(self):
        from services.audit_history import record_job_merged

        self._add_match_event_job(
            "job-doc-reopen", "Reopen Document Role",
            matched_at="2026-12-14T15:00:00+00:00",
        )
        self._create_application(
            "profile-a", "job-doc-reopen", "application-doc-reopen",
        )
        self._persist_document(
            "application-doc-reopen", created_at="2026-12-14T16:00:00+00:00",
        )
        initial = self._get("profile-a")
        self.assertEqual(initial.status_code, 200, initial.text)
        initial_items = {
            item["job_id"]: item for item in initial.json()["items"]
        }
        self.assertEqual(initial_items["job-doc-reopen"]["kind"], "ATTENTION")
        self.assertEqual(
            initial_items["job-doc-reopen"]["match_rationale"],
            ["Reopen Document Role"],
        )
        version = self.store.profile("profile-a")["version"]
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="doc-review-1",
            profile_version=version, job_id="job-doc-reopen",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)

        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-doc-reopen",
            ).values(document_version=2))
            upsert(connection, m.documents, {
                "id": "document-doc-reopen-resume-2",
                "application_id": "application-doc-reopen", "kind": "resume",
                "version": 2, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T18:00:00+00:00",
                "generation_model": None,
                "generation_context": {},
            })
            connection.execute(m.postings.insert(), {
                "id": "reopen-doc-alias-posting", "job_id": "job-doc-reopen",
                "source": "Fixture Board Alias",
                "source_job_id": "reopen-doc-source-alias",
                "source_url": "https://jobs.example.invalid/reopen-doc-alias",
                "application_url": "https://jobs.example.invalid/reopen-doc-alias",
                "raw": {"posted_at": "2026-12-14"},
                "fetched_at": "2026-12-14T16:30:00+00:00",
            })
            record_job_merged(
                connection, "profile-a", "job-doc-reopen",
                "reopen-doc-alias-posting",
            )

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: NOW,
        ))
        self.client = TestClient(app)
        after_reopen = self._get("profile-a")
        self.assertEqual(after_reopen.status_code, 200, after_reopen.text)
        self.assertNotIn(
            "job-doc-reopen",
            {item["job_id"] for item in after_reopen.json()["items"]},
        )
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="doc-review-1",
            profile_version=version, job_id="job-doc-reopen",
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        conflict = self._decision(
            "profile-a", status="SNOOZED", request_id="doc-review-1",
            profile_version=version, job_id="job-doc-reopen",
            snooze_until="2026-12-15T06:00:00Z",
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)
        new_request = self._decision(
            "profile-a", status="REVIEWED", request_id="doc-review-2",
            profile_version=version, job_id="job-doc-reopen",
        )
        self.assertEqual(new_request.status_code, 404, new_request.text)
        self.assertEqual(self._decision_event_state(), events)

    def test_merged_job_distinct_blockers_review_and_reopen_across_cutoff(self):
        from services.audit_history import record_job_merged

        self._add_match_event_job(
            "job-merged-order", "Merged Order Role",
            matched_at="2026-12-14T15:00:00+00:00",
        )
        self._create_application(
            "profile-a", "job-merged-order", "application-merged-order",
        )
        self._transition_to(
            "application-merged-order", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 15, 59, 56, tzinfo=timezone.utc),
        )
        self._persist_preflight(
            "application-merged-order", observed_at="2026-12-14T17:00:00+00:00",
        )
        self._persist_document(
            "application-merged-order", created_at="2026-12-14T18:00:00+00:00",
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert(), {
                "id": "merged-order-alias-posting", "job_id": "job-merged-order",
                "source": "Fixture Board Alias",
                "source_job_id": "merged-order-source-alias",
                "source_url": "https://jobs.example.invalid/merged-order-alias",
                "application_url": "https://jobs.example.invalid/merged-order-alias",
                "raw": {"posted_at": "2026-12-14"},
                "fetched_at": "2026-12-14T15:30:00+00:00",
            })
            record_job_merged(
                connection, "profile-a", "job-merged-order",
                "merged-order-alias-posting",
            )
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(items["job-merged-order"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-merged-order"]["event_at"], "2026-12-14T18:00:00+00:00",
        )
        self.assertEqual(
            items["job-merged-order"]["match_rationale"],
            ["Merged Order Role"],
        )
        version = self.store.profile("profile-a")["version"]
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="order-review-1",
            profile_version=version, job_id="job-merged-order",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store,
            clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        ))
        self.client = TestClient(app)
        day2 = self.client.get("/profiles/profile-a/daily-review-inbox", params={
            "day": "2026-12-15", "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(day2.status_code, 200, day2.text)
        self.assertEqual(day2.json()["items"], [])
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="order-review-1",
            profile_version=version, job_id="job-merged-order",
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)

    def test_merged_job_blocker_timestamp_ignores_nonblocking_document_time(self):
        from services.audit_history import record_job_merged

        self._add_match_event_job(
            "job-merged-timestamp", "Merged Timestamp Role",
            matched_at="2026-12-14T15:00:00+00:00",
        )
        self._create_application(
            "profile-a", "job-merged-timestamp", "application-merged-timestamp",
        )
        self._transition_to(
            "application-merged-timestamp", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 15, 59, 56, tzinfo=timezone.utc),
        )
        version = self.store.profile("profile-a")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-merged-timestamp",
            ).values(document_version=2))
            upsert(connection, m.documents, {
                "id": "document-merged-timestamp-resume-2",
                "application_id": "application-merged-timestamp",
                "kind": "resume", "version": 2, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "not-a-timestamp",
                "generation_model": None,
                "generation_context": {},
            })
            upsert(connection, m.documents, {
                "id": "document-merged-timestamp-cover-2",
                "application_id": "application-merged-timestamp",
                "kind": "cover-letter", "version": 2, "profile_version": version,
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T18:30:00+00:00",
                "generation_model": None,
                "generation_context": {"claim_validation": {
                    "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
                    "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
                }},
            })
            connection.execute(m.postings.insert(), {
                "id": "merged-timestamp-alias-posting",
                "job_id": "job-merged-timestamp",
                "source": "Fixture Board Alias",
                "source_job_id": "merged-timestamp-source-alias",
                "source_url": "https://jobs.example.invalid/merged-timestamp-alias",
                "application_url": (
                    "https://jobs.example.invalid/merged-timestamp-alias"
                ),
                "raw": {"posted_at": "2026-12-14"},
                "fetched_at": "2026-12-14T15:30:00+00:00",
            })
            record_job_merged(
                connection, "profile-a", "job-merged-timestamp",
                "merged-timestamp-alias-posting",
            )
        self._persist_preflight(
            "application-merged-timestamp",
            observed_at="2026-12-14T17:00:00+00:00",
        )
        response = self._get("profile-a")
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(items["job-merged-timestamp"]["kind"], "ATTENTION")
        self.assertEqual(
            items["job-merged-timestamp"]["event_at"],
            "2026-12-14T17:00:00+00:00",
        )
        self.assertEqual(
            items["job-merged-timestamp"]["match_rationale"],
            ["Merged Timestamp Role"],
        )
        reviewed = self._decision(
            "profile-a", status="REVIEWED", request_id="merged-timestamp-review",
            profile_version=version, job_id="job-merged-timestamp",
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        events = self._decision_event_state()
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store,
            clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        ))
        self.client = TestClient(app)
        day2 = self.client.get("/profiles/profile-a/daily-review-inbox", params={
            "day": "2026-12-15", "timezone": ZONE, "limit": 25,
        })
        self.assertEqual(day2.status_code, 200, day2.text)
        self.assertEqual(day2.json()["items"], [])
        replay = self._decision(
            "profile-a", status="REVIEWED", request_id="merged-timestamp-review",
            profile_version=version, job_id="job-merged-timestamp",
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)

    def test_malformed_blocker_review_supports_equivalent_encoded_id_paths(self):
        from urllib.parse import quote

        from services.audit_history import record_job_merged

        profile_id = "team alpha+100%é"
        job_id = "job/with spaceé"
        self.store.save_profile({
            "id": profile_id, "name": "Encoded Profile",
            "email": "encoded@example.invalid", "facts": [], "answers": [],
        })
        profile = self.store.profile(profile_id)
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1",
                "requisition": "encoded-job-req", "title": "Encoded Job Role",
                "description": "Synthetic encoded job description",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "route-encoded-461", "job_id": job_id,
                "company_id": "company-1", "provider": "fixture",
                "tenant": "fixture", "requisition": "encoded-job-req",
                "url": "https://jobs.example.invalid/encoded-461",
            })
            connection.execute(m.matches.insert(), {
                "id": "match-encoded-profile-job", "job_id": job_id,
                "profile_id": profile_id, "profile_version": profile["version"],
                "score": 80, "missing": [],
                "components": {"matched": ["Encoded match rationale"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                               job_id, profile["version"]),
                "entity_id": profile_id, "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-14T15:00:00+00:00",
            })
            connection.execute(m.postings.insert(), {
                "id": "encoded-alias-posting", "job_id": job_id,
                "source": "Encoded Board Alias",
                "source_job_id": "encoded-source-alias",
                "source_url": "https://jobs.example.invalid/encoded-alias",
                "application_url": "https://jobs.example.invalid/encoded-alias",
                "raw": {"posted_at": "2026-12-14"},
                "fetched_at": "2026-12-14T15:30:00+00:00",
            })
            record_job_merged(
                connection, profile_id, job_id, "encoded-alias-posting",
            )
        self._create_application(
            profile_id, job_id, "application-encoded-461",
            route_id="route-encoded-461",
        )
        self._transition_to(
            "application-encoded-461", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 15, 59, 56, tzinfo=timezone.utc),
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.update().where(
                m.applications.c.id == "application-encoded-461",
            ).values(document_version=2))
            upsert(connection, m.documents, {
                "id": "document-encoded-461-resume-2",
                "application_id": "application-encoded-461", "kind": "resume",
                "version": 2, "profile_version": profile["version"],
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "not-a-timestamp",
                "generation_model": None,
                "generation_context": {},
            })
            upsert(connection, m.documents, {
                "id": "document-encoded-461-cover-2",
                "application_id": "application-encoded-461",
                "kind": "cover-letter", "version": 2,
                "profile_version": profile["version"],
                "files": {}, "fact_ids": [], "sha256": {},
                "template": "verified-facts-v1",
                "created_at": "2026-12-14T18:30:00+00:00",
                "generation_model": None,
                "generation_context": {"claim_validation": {
                    "strategy": "DETERMINISTIC_EXACT_FACT_PRESERVATION",
                    "claims": [{"fact_id": "python", "decision": "PRESERVED_EXACT"}],
                }},
            })
        self._persist_preflight(
            "application-encoded-461",
            observed_at="2026-12-14T17:00:00+00:00",
        )
        encoded_profile = quote(profile_id, safe="")
        encoded_job = quote(job_id, safe="")
        response = self.client.get(
            f"/profiles/{encoded_profile}/daily-review-inbox",
            params={"day": DAY, "timezone": ZONE, "limit": 25},
        )
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["items"][0]
        self.assertEqual(item["job_id"], job_id)
        self.assertEqual(item["kind"], "ATTENTION")
        self.assertEqual(item["event_at"], "2026-12-14T17:00:00+00:00")
        self.assertEqual(
            item["match_rationale"], ["Encoded match rationale"],
        )
        self.assertIn(
            "Encoded Board Alias",
            [source["source"] for source in item["source_evidence"]],
        )
        body = {
            "status": "REVIEWED", "request_id": "encoded-review-1",
            "expected_profile_version": profile["version"],
            "day": DAY, "timezone": ZONE,
        }
        reviewed = self.client.put(
            f"/profiles/{encoded_profile}/daily-review-inbox/{encoded_job}/decision",
            json=body,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEWED")
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store,
            clock=lambda: datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
        ))
        self.client = TestClient(app)
        day2 = self.client.get(
            f"/profiles/{encoded_profile}/daily-review-inbox",
            params={"day": "2026-12-15", "timezone": ZONE, "limit": 25},
        )
        self.assertEqual(day2.status_code, 200, day2.text)
        self.assertEqual(day2.json()["cutoff_start"], "2026-12-15T06:00:00+00:00")
        self.assertEqual(day2.json()["cutoff_end"], "2026-12-15T12:00:00+00:00")
        self.assertEqual(day2.json()["items"], [])
        raw_job = quote(job_id, safe="/")
        replay = self.client.put(
            f"/profiles/{encoded_profile}/daily-review-inbox/{raw_job}/decision",
            json=body,
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)

    def test_encoded_equivalent_job_ids_are_profile_scoped_across_reopen(self):
        from urllib.parse import quote

        job_id = "job/shared profile spaceé"
        encoded_job = quote(job_id, safe="")
        raw_job = quote(job_id, safe="/")
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1",
                "requisition": "encoded-shared-req",
                "title": "Encoded Shared Role",
                "description": "Synthetic shared encoded role",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "route-encoded-shared", "job_id": job_id,
                "company_id": "company-1", "provider": "fixture",
                "tenant": "fixture", "requisition": "encoded-shared-req",
                "url": "https://jobs.example.invalid/encoded-shared",
            })
            for profile_id, matched_at in (
                ("profile-a", "2026-12-14T15:00:00+00:00"),
                ("profile-b", "2026-12-14T15:05:00+00:00"),
            ):
                profile = self.store.profile(profile_id)
                connection.execute(m.matches.insert(), {
                    "id": f"match-encoded-shared-{profile_id}",
                    "job_id": job_id, "profile_id": profile_id,
                    "profile_version": profile["version"],
                    "score": 80, "missing": [],
                    "components": {"matched": ["Encoded shared rationale"]},
                })
                connection.execute(m.audit.insert(), {
                    "id": identity("profile-audit", "MATCH_SCORED",
                                   profile_id, job_id, profile["version"]),
                    "entity_id": profile_id, "action": "MATCH_SCORED",
                    "payload": {
                        "job_id": job_id,
                        "profile_version": profile["version"],
                    },
                    "timestamp": matched_at,
                })
        for profile_id, app_id, start in (
            ("profile-a", "application-shared-a", (15, 59, 56)),
            ("profile-b", "application-shared-b", (16, 9, 56)),
        ):
            self._create_application(
                profile_id, job_id, app_id, route_id="route-encoded-shared",
            )
            self._transition_to(
                app_id, "AUTH_REQUIRED", "AUTH_REQUIRED",
                datetime(2026, 12, 14, start[0], start[1], start[2],
                         tzinfo=timezone.utc),
            )
        version_a = self.store.profile("profile-a")["version"]
        version_b = self.store.profile("profile-b")["version"]
        reviewed_a = self.client.put(
            f"/profiles/profile-a/daily-review-inbox/{encoded_job}/decision",
            json={
                "status": "REVIEWED", "request_id": "shared-encoded-request",
                "expected_profile_version": version_a, "day": DAY,
                "timezone": ZONE,
            },
        )
        self.assertEqual(reviewed_a.status_code, 200, reviewed_a.text)
        snoozed_b = self.client.put(
            f"/profiles/profile-b/daily-review-inbox/{raw_job}/decision",
            json={
                "status": "SNOOZED", "request_id": "shared-encoded-request",
                "expected_profile_version": version_b, "day": DAY,
                "timezone": ZONE,
                "snooze_until": "2026-12-15T06:00:00Z",
            },
        )
        self.assertEqual(snoozed_b.status_code, 200, snoozed_b.text)
        self.assertEqual(snoozed_b.json()["status"], "SNOOZED")
        events = self._decision_event_state()
        self.assertEqual(len(events), 2)
        self.assertEqual(
            {row[1] for row in events},
            {
                identity("daily-review-inbox", "profile-a", job_id),
                identity("daily-review-inbox", "profile-b", job_id),
            },
        )
        replay_a = self.client.put(
            f"/profiles/profile-a/daily-review-inbox/{raw_job}/decision",
            json={
                "status": "REVIEWED", "request_id": "shared-encoded-request",
                "expected_profile_version": version_a, "day": DAY,
                "timezone": ZONE,
            },
        )
        replay_b = self.client.put(
            f"/profiles/profile-b/daily-review-inbox/{encoded_job}/decision",
            json={
                "status": "SNOOZED", "request_id": "shared-encoded-request",
                "expected_profile_version": version_b, "day": DAY,
                "timezone": ZONE,
                "snooze_until": "2026-12-15T06:00:00Z",
            },
        )
        self.assertEqual(replay_a.status_code, 200, replay_a.text)
        self.assertEqual(replay_a.json(), reviewed_a.json())
        self.assertEqual(replay_b.status_code, 200, replay_b.text)
        self.assertEqual(replay_b.json(), snoozed_b.json())
        self.assertEqual(self._decision_event_state(), events)
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: NOW,
        ))
        self.client = TestClient(app)
        for profile_id in ("profile-a", "profile-b"):
            reopened = self._get(profile_id)
            self.assertEqual(reopened.status_code, 200, reopened.text)
            self.assertEqual(
                reopened.json()["cutoff_start"],
                "2026-12-14T06:00:00+00:00",
            )
            self.assertEqual(
                reopened.json()["cutoff_end"],
                "2026-12-14T20:00:00+00:00",
            )
            self.assertNotIn(
                job_id,
                {item["job_id"] for item in reopened.json()["items"]},
            )
        self.assertEqual(self._decision_event_state(), events)

    def test_percent_encoded_ids_do_not_collide_across_profiles_or_jobs(self):
        from urllib.parse import quote

        profile_id = "profile%2Da"
        job_id = "job%2D1"
        self.store.save_profile({
            "id": profile_id, "name": "Percent Profile",
            "email": "percent@example.invalid", "facts": [], "answers": [],
        })
        profile = self.store.profile(profile_id)
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1",
                "requisition": "percent-job-req", "title": "Percent Job Role",
                "description": "Synthetic percent job description",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "route-percent-461", "job_id": job_id,
                "company_id": "company-1", "provider": "fixture",
                "tenant": "fixture", "requisition": "percent-job-req",
                "url": "https://jobs.example.invalid/percent-461",
            })
            connection.execute(m.matches.insert(), {
                "id": "match-percent-profile-job", "job_id": job_id,
                "profile_id": profile_id, "profile_version": profile["version"],
                "score": 80, "missing": [],
                "components": {"matched": ["Percent match rationale"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                               job_id, profile["version"]),
                "entity_id": profile_id, "action": "MATCH_SCORED",
                "payload": {"job_id": job_id, "profile_version": profile["version"]},
                "timestamp": "2026-12-14T15:00:00+00:00",
            })
        self._create_application(
            profile_id, job_id, "application-percent-461",
            route_id="route-percent-461",
        )
        self._transition_to(
            "application-percent-461", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 15, 59, 56, tzinfo=timezone.utc),
        )
        encoded_profile = quote(profile_id, safe="")
        encoded_job = quote(job_id, safe="")
        self.assertEqual(encoded_profile, "profile%252Da")
        self.assertEqual(encoded_job, "job%252D1")
        response = self.client.get(
            f"/profiles/{encoded_profile}/daily-review-inbox",
            params={"day": DAY, "timezone": ZONE, "limit": 25},
        )
        self.assertEqual(response.status_code, 200, response.text)
        items = {item["job_id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {job_id})
        self.assertEqual(items[job_id]["kind"], "ATTENTION")
        self.assertEqual(
            items[job_id]["match_rationale"], ["Percent match rationale"],
        )
        reviewed = self.client.put(
            f"/profiles/{encoded_profile}/daily-review-inbox/{encoded_job}/decision",
            json={
                "status": "REVIEWED", "request_id": "percent-review-1",
                "expected_profile_version": profile["version"],
                "day": DAY, "timezone": ZONE,
            },
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["status"], "REVIEWED")
        events = self._decision_event_state()
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0][1],
            identity("daily-review-inbox", profile_id, job_id),
        )
        profile_a_items = self._get("profile-a").json()["items"]
        self.assertEqual(
            [item["job_id"] for item in profile_a_items], ["job-1"],
        )
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(
            self.store, clock=lambda: NOW,
        ))
        self.client = TestClient(app)
        reopened = self.client.get(
            f"/profiles/{encoded_profile}/daily-review-inbox",
            params={"day": DAY, "timezone": ZONE, "limit": 25},
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(
            reopened.json()["cutoff_start"], "2026-12-14T06:00:00+00:00",
        )
        self.assertEqual(
            reopened.json()["cutoff_end"], "2026-12-14T20:00:00+00:00",
        )
        self.assertEqual(reopened.json()["items"], [])
        replay = self.client.put(
            f"/profiles/{encoded_profile}/daily-review-inbox/{encoded_job}/decision",
            json={
                "status": "REVIEWED", "request_id": "percent-review-1",
                "expected_profile_version": profile["version"],
                "day": DAY, "timezone": ZONE,
            },
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed.json())
        self.assertEqual(self._decision_event_state(), events)

    def test_percent_ids_work_mounted_and_decoded_path_asgi_configurations(self):
        from urllib.parse import quote, unquote_to_bytes

        profile_id = "profile%2Da"
        job_id = "job%2D1"
        self.store.save_profile({
            "id": profile_id, "name": "Mounted Percent Profile",
            "email": "mounted@example.invalid", "facts": [], "answers": [],
        })
        profile = self.store.profile(profile_id)
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": "company-1",
                "requisition": "mounted-percent-req",
                "title": "Mounted Percent Role",
                "description": "Synthetic mounted percent role",
                "skills": [], "location": "Remote",
                "remote_type": "REMOTE", "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": "route-mounted-percent-461", "job_id": job_id,
                "company_id": "company-1", "provider": "fixture",
                "tenant": "fixture", "requisition": "mounted-percent-req",
                "url": "https://jobs.example.invalid/mounted-percent-461",
            })
            connection.execute(m.matches.insert(), {
                "id": "match-mounted-percent", "job_id": job_id,
                "profile_id": profile_id, "profile_version": profile["version"],
                "score": 80, "missing": [],
                "components": {"matched": ["Mounted percent rationale"]},
            })
            connection.execute(m.audit.insert(), {
                "id": identity("profile-audit", "MATCH_SCORED", profile_id,
                               job_id, profile["version"]),
                "entity_id": profile_id, "action": "MATCH_SCORED",
                "payload": {
                    "job_id": job_id, "profile_version": profile["version"],
                },
                "timestamp": "2026-12-14T15:00:00+00:00",
            })
        self._create_application(
            profile_id, job_id, "application-mounted-percent",
            route_id="route-mounted-percent-461",
        )
        self._transition_to(
            "application-mounted-percent", "AUTH_REQUIRED", "AUTH_REQUIRED",
            datetime(2026, 12, 14, 15, 59, 56, tzinfo=timezone.utc),
        )

        class DecodedPathOnly:
            def __init__(self, asgi_app, *, decoded_raw):
                self.asgi_app = asgi_app
                self.decoded_raw = decoded_raw

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http":
                    raw = scope.get("raw_path")
                    if raw:
                        decoded = unquote_to_bytes(
                            bytes(raw).split(b"?", 1)[0]
                        ).decode("utf-8")
                        scope = dict(scope)
                        scope["path"] = decoded
                        if self.decoded_raw:
                            scope["raw_path"] = decoded.encode("utf-8")
                        else:
                            scope.pop("raw_path", None)
                await self.asgi_app(scope, receive, send)

        mounted = FastAPI()
        mounted.include_router(
            create_daily_review_inbox_router(self.store, clock=lambda: NOW),
            prefix="/api/v1",
        )
        encoded_profile = quote(profile_id, safe="")
        encoded_job = quote(job_id, safe="")
        inbox_path = f"/api/v1/profiles/{encoded_profile}/daily-review-inbox"
        decision_path = (
            f"{inbox_path}/{encoded_job}/decision"
        )
        body = {
            "status": "REVIEWED", "request_id": "mounted-percent-review",
            "expected_profile_version": profile["version"],
            "day": DAY, "timezone": ZONE,
        }
        plain_client = TestClient(mounted)
        try:
            response = plain_client.get(
                inbox_path,
                params={"day": DAY, "timezone": ZONE, "limit": 25},
            )
            self.assertEqual(response.status_code, 200, response.text)
            items = {
                item["job_id"]: item for item in response.json()["items"]
            }
            self.assertEqual(set(items), {job_id})
            self.assertEqual(
                items[job_id]["match_rationale"],
                ["Mounted percent rationale"],
            )
            reviewed = plain_client.put(decision_path, json=body)
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            events = self._decision_event_state()
            self.assertEqual(len(events), 1)
            self.assertEqual(
                events[0][1],
                identity("daily-review-inbox", profile_id, job_id),
            )
        finally:
            plain_client.close()

        unmounted = FastAPI()
        unmounted.include_router(
            create_daily_review_inbox_router(self.store, clock=lambda: NOW),
        )
        for base_app, prefix in ((mounted, "/api/v1"), (unmounted, "")):
            case_inbox_path = f"{prefix}{inbox_path[len('/api/v1'):]}"
            case_decision_path = f"{prefix}{decision_path[len('/api/v1'):]}"
            for decoded_raw in (False, True):
                client = TestClient(DecodedPathOnly(
                    base_app, decoded_raw=decoded_raw,
                ))
                try:
                    reopened = client.get(
                        case_inbox_path,
                        params={"day": DAY, "timezone": ZONE, "limit": 25},
                    )
                    self.assertEqual(
                        reopened.status_code, 200,
                        (prefix, decoded_raw, reopened.text),
                    )
                    self.assertEqual(
                        reopened.json()["cutoff_start"],
                        "2026-12-14T06:00:00+00:00",
                    )
                    self.assertEqual(
                        reopened.json()["cutoff_end"],
                        "2026-12-14T20:00:00+00:00",
                    )
                    self.assertEqual(reopened.json()["items"], [])
                    replay = client.put(case_decision_path, json=body)
                    self.assertEqual(
                        replay.status_code, 200,
                        (prefix, decoded_raw, replay.text),
                    )
                    self.assertEqual(replay.json()["status"], "REVIEWED")
                    self.assertEqual(self._decision_event_state(), events)
                finally:
                    client.close()


if __name__ == "__main__":
    unittest.main()
