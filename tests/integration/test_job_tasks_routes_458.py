"""Local-only job-task API seam authorization and reminder persistence tests."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.job_tasks import create_job_tasks_router, profile_job_authority
from packages.persistence import models as m
from packages.persistence.store import Store
from services.notifications.quiet_hours import QuietHoursPolicy
from services.tracking.job_tasks import create_job_task
from tests.integration.test_spine import PROFILE

_DEFAULT_AUTHORITY = object()
_DEFAULT_APPLICATION_AUTHORITY = object()


class JobTasksRoutes458Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-task-routes-458-")
        self.url = f"sqlite:///{(Path(self.directory.name) / 'routes.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Synthetic Applicant",
                                 "email": "other@example.test"})
        fixture_version = self.store.profile("fixture")["version"]
        other_version = self.store.profile("other")["version"]
        with self.store.engine.begin() as connection:
            for company_id, name in (("fixture-company", "Synthetic Employer"),
                                     ("other-company", "Other Synthetic Employer")):
                connection.execute(m.companies.insert().values(
                    id=company_id, name=name, domain=f"{company_id}.example.test"))
            for job_id, company_id in (
                    ("job-current", "fixture-company"),
                    ("job-application", "fixture-company"),
                    ("job-stale-match", "fixture-company"),
                    ("job-other", "other-company")):
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id=company_id, requisition=f"REQ-{job_id}",
                    title=f"Synthetic {job_id}", description="Synthetic fixture role.",
                    skills=[], location="Remote", remote_type="REMOTE_US", attributes={}))
                connection.execute(m.routes.insert().values(
                    id=f"route-{job_id}", job_id=job_id, company_id=company_id,
                    provider="greenhouse", tenant=job_id, requisition=f"REQ-{job_id}",
                    url=f"https://apply.example.test/{job_id}"))
            connection.execute(m.matches.insert().values(
                id="match-fixture-current", job_id="job-current", profile_id="fixture",
                profile_version=fixture_version, score=90, missing=[], components={}))
            connection.execute(m.matches.insert().values(
                id="match-fixture-stale", job_id="job-stale-match", profile_id="fixture",
                profile_version="stale-profile-version", score=90, missing=[], components={}))
            connection.execute(m.matches.insert().values(
                id="match-other-current", job_id="job-other", profile_id="other",
                profile_version=other_version, score=90, missing=[], components={}))
            connection.execute(m.applications.insert().values(
                id="application-fixture", job_id="job-application",
                route_id="route-job-application", profile_id="fixture",
                profile_version=fixture_version, state="DRAFT", target="MOCK",
                fact_ids=[], trace={}, document_version=1, confirmation=None,
                created_at="2026-12-14T12:00:00+00:00", submitted_at=None))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def client(self, resolver=None, authority=_DEFAULT_AUTHORITY,
               application_authority=_DEFAULT_APPLICATION_AUTHORITY):
        app = FastAPI()
        if authority is _DEFAULT_AUTHORITY:
            authority = self.job_authority
        if application_authority is _DEFAULT_APPLICATION_AUTHORITY:
            app.include_router(create_job_tasks_router(self.store, resolver, authority))
        else:
            app.include_router(create_job_tasks_router(
                self.store, resolver, authority, application_authority))
        return TestClient(app)

    def job_authority(self, connection, profile_id, job_id):
        version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        if version is None:
            return False
        if job_id is None:
            return True
        current_match = connection.execute(select(m.matches.c.id).where(
            m.matches.c.profile_id == profile_id,
            m.matches.c.job_id == job_id,
            m.matches.c.profile_version == version,
        ).limit(1)).first()
        owned_application = connection.execute(select(m.applications.c.id).where(
            m.applications.c.profile_id == profile_id,
            m.applications.c.job_id == job_id,
        ).limit(1)).first()
        return current_match is not None or owned_application is not None

    def create_task(self, profile_id, job_id, request_id):
        return create_job_task(
            self.store, profile_id, job_id, f"Synthetic task {request_id}",
            "2000-01-01T12:00", "UTC", request_id,
        )

    def row_count(self, table, **where):
        statement = select(func.count()).select_from(table)
        for field, value in where.items():
            statement = statement.where(getattr(table.c, field) == value)
        with self.store.engine.connect() as connection:
            return int(connection.execute(statement).scalar_one())

    def test_job_task_read_requires_current_match_or_owned_application(self):
        current = self.create_task("fixture", "job-current", "current-task")
        application = self.create_task("fixture", "job-application", "application-task")
        with self.client() as client:
            with patch("apps.api.job_tasks.list_job_tasks") as task_read:
                foreign = client.get("/profiles/fixture/jobs/job-other/tasks")
                stale = client.get("/profiles/fixture/jobs/job-stale-match/tasks")
                wrong_profile = client.get("/profiles/other/jobs/job-current/tasks")
                self.assertEqual(foreign.status_code, 404)
                self.assertEqual(stale.status_code, 404)
                self.assertEqual(wrong_profile.status_code, 404)
                task_read.assert_not_called()

            matched = client.get("/profiles/fixture/jobs/job-current/tasks")
            owned = client.get("/profiles/fixture/jobs/job-application/tasks")
            self.assertEqual(matched.status_code, 200, matched.text)
            self.assertEqual([row["id"] for row in matched.json()], [current["id"]])
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual([row["id"] for row in owned.json()], [application["id"]])

    def test_scan_resolves_exact_profile_quiet_hours_and_fails_closed(self):
        self.create_task("fixture", "job-current", "quiet-task")
        queue_count = self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED")
        seen_profiles = []

        def resolver(profile_id):
            seen_profiles.append(profile_id)
            return QuietHoursPolicy()

        with self.client(resolver) as client:
            response = client.post("/profiles/fixture/task-reminders/scan")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(seen_profiles, ["fixture"])

        for missing in (None, lambda _profile_id: None,
                        lambda _profile_id: (_ for _ in ()).throw(ValueError("unavailable")),
                        lambda _profile_id: {"enabled": False}):
            with self.client(missing) as client:
                response = client.post("/profiles/fixture/task-reminders/scan")
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"),
                             queue_count + 1)

    def test_scan_and_pending_read_warn_for_unowned_jobs_without_exposing_tasks(self):
        self.create_task("fixture", "job-stale-match", "stale-task")
        queue_count = self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED")
        with self.client(lambda _profile_id: QuietHoursPolicy()) as client:
            pending = client.get("/profiles/fixture/task-reminders")
            scan = client.post("/profiles/fixture/task-reminders/scan")
        for response in (pending, scan):
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), [{
                "unavailable": True, "reminder_id": "unavailable:job-stale-match",
                "profile_id": "fixture", "job_id": "job-stale-match",
                "job_title": "Synthetic job-stale-match",
                "company": response.json()[0]["company"]}])
            self.assertNotIn("stale-task", response.text)
        self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"),
                         queue_count)

    def test_one_stale_job_among_good_ones_does_not_block_their_reminders(self):
        good = [self.create_task("fixture", "job-current", "good-one"),
                self.create_task("fixture", "job-current", "good-two"),
                self.create_task("fixture", "job-application", "good-three")]
        stale = self.create_task("fixture", "job-stale-match", "stale-one")
        with self.client(lambda _profile_id: QuietHoursPolicy()) as client:
            scan = client.post("/profiles/fixture/task-reminders/scan")
            pending = client.get("/profiles/fixture/task-reminders")
            self.assertEqual(scan.status_code, 200, scan.text)
            self.assertEqual(pending.json(), scan.json())
            readable = [row for row in scan.json() if not row.get("unavailable")]
            warnings = [row for row in scan.json() if row.get("unavailable")]
            self.assertEqual({row["task_id"] for row in readable},
                             {task["id"] for task in good})
            self.assertEqual([row["job_id"] for row in warnings], ["job-stale-match"])
            self.assertNotIn(stale["id"], scan.text)
            self.assertEqual(
                self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"), 3)
            ack = client.post(
                f"/profiles/fixture/task-reminders/{readable[0]['reminder_id']}/ack",
                json={"request_id": "ack-beside-stale"})
            self.assertEqual(ack.status_code, 200, ack.text)
            self.assertEqual(len(client.get("/profiles/fixture/task-reminders").json()), 3)

    def test_damaged_job_history_is_warned_without_blocking_other_jobs(self):
        good = self.create_task("fixture", "job-current", "readable")
        self.create_task("fixture", "job-application", "damaged")
        with self.store.engine.begin() as connection:
            row = next(row for row in connection.execute(select(m.audit).where(
                m.audit.c.action == "JOB_TASK_CREATED")).mappings()
                if row["payload"]["job_id"] == "job-application")
            payload = {key: value for key, value in row["payload"].items()
                       if key != "task"}
            connection.execute(m.audit.update().where(
                m.audit.c.id == row["id"]).values(payload=payload))
        with self.client(lambda _profile_id: QuietHoursPolicy()) as client:
            scan = client.post("/profiles/fixture/task-reminders/scan")
        self.assertEqual(scan.status_code, 200, scan.text)
        self.assertEqual([(row["job_id"], row.get("task_id")) for row in scan.json()],
                         [("job-current", good["id"]), ("job-application", None)])

    def test_writer_rechecks_authority_inside_transaction_and_rolls_back_scan(self):
        self.create_task("fixture", "job-current", "stale-at-writer")
        before = self.row_count(m.audit)
        calls = {"job": 0}

        def authority(connection, profile_id, job_id):
            if job_id is None:
                return self.job_authority(connection, profile_id, job_id)
            calls["job"] += 1
            if calls["job"] >= 2:
                return False
            return self.job_authority(connection, profile_id, job_id)

        with self.client(lambda _profile_id: QuietHoursPolicy(), authority) as client:
            response = client.post("/profiles/fixture/task-reminders/scan")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item.get("unavailable") for item in response.json()], [True])
        self.assertGreaterEqual(calls["job"], 2)
        self.assertEqual(self.row_count(m.audit), before)
        self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"), 0)

    def test_missing_authority_and_missing_policy_leave_audit_unchanged(self):
        self.create_task("fixture", "job-current", "closed-by-default")
        before = self.row_count(m.audit)
        with self.client(lambda _profile_id: QuietHoursPolicy(), authority=None) as client:
            response = client.post("/profiles/fixture/task-reminders/scan")
        self.assertEqual(response.status_code, 503)
        with self.client(lambda _profile_id: None) as client:
            response = client.post("/profiles/fixture/task-reminders/scan")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.row_count(m.audit), before)

    def test_quiet_policy_defers_queue_and_preserves_existing_pending_reminders(self):
        task = self.create_task("fixture", "job-current", "quiet-window-task")
        quiet_policy = QuietHoursPolicy(enabled=True, time_zone="UTC",
                                        start_local="00:00", end_local="23:59")
        with self.client(lambda _profile_id: quiet_policy) as client:
            with patch.object(QuietHoursPolicy, "is_quiet", return_value=True):
                quiet_scan = client.post("/profiles/fixture/task-reminders/scan")
            self.assertEqual(quiet_scan.status_code, 200, quiet_scan.text)
            self.assertEqual(quiet_scan.json(), [])
            self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"), 0)

            with patch.object(QuietHoursPolicy, "is_quiet", return_value=False):
                normal_scan = client.post("/profiles/fixture/task-reminders/scan")
            self.assertEqual(normal_scan.status_code, 200, normal_scan.text)
            self.assertEqual([item["task_id"] for item in normal_scan.json()], [task["id"]])
            queued_before_quiet = self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED")
            with patch.object(QuietHoursPolicy, "is_quiet", return_value=True):
                later_quiet_scan = client.post("/profiles/fixture/task-reminders/scan")
            self.assertEqual(later_quiet_scan.status_code, 200, later_quiet_scan.text)
            self.assertEqual(later_quiet_scan.json(), normal_scan.json())
            self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"),
                             queued_before_quiet)

    def test_duplicate_scan_reopened_readback_profile_scope_and_local_only_surface(self):
        fixture_task = self.create_task("fixture", "job-current", "fixture-due")
        other_task = self.create_task("other", "job-other", "other-due")
        policies = {"fixture": QuietHoursPolicy(), "other": QuietHoursPolicy()}
        resolver_calls = []

        def resolver(profile_id):
            resolver_calls.append(profile_id)
            return policies[profile_id]

        operation_count = self.row_count(m.operations)
        application_count = self.row_count(m.applications)
        with self.client(resolver) as client:
            first = client.post("/profiles/fixture/task-reminders/scan")
            repeated = client.post("/profiles/fixture/task-reminders/scan")
            other = client.post("/profiles/other/task-reminders/scan")
            fixture_read = client.get("/profiles/fixture/task-reminders")
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual([item["reminder_id"] for item in first.json()],
                             [item["reminder_id"] for item in repeated.json()])
            self.assertEqual([item["task_id"] for item in fixture_read.json()],
                             [fixture_task["id"]])
            self.assertEqual([item["task_id"] for item in other.json()], [other_task["id"]])
            ack = client.post(
                f"/profiles/fixture/task-reminders/{first.json()[0]['reminder_id']}/ack",
                json={"request_id": "fixture-reminder-ack"})
            self.assertEqual(ack.status_code, 200, ack.text)
            self.assertEqual(client.get("/profiles/fixture/task-reminders").json(), [])

            allowed_paths = {
                ("/profiles/{profile_id}/jobs/{job_id}/tasks", "GET"),
                ("/profiles/{profile_id}/jobs/{job_id}/tasks", "POST"),
                ("/profiles/{profile_id}/jobs/{job_id}/tasks/{task_id}/edit", "POST"),
                ("/profiles/{profile_id}/jobs/{job_id}/tasks/{task_id}/snooze", "POST"),
                ("/profiles/{profile_id}/jobs/{job_id}/tasks/{task_id}/complete", "POST"),
                ("/profiles/{profile_id}/jobs/{job_id}/tasks/{task_id}/cancel", "POST"),
                ("/profiles/{profile_id}/task-reminders", "GET"),
                ("/profiles/{profile_id}/task-reminders/scan", "POST"),
                ("/profiles/{profile_id}/task-reminders/{reminder_id}/ack", "POST"),
            }
            paths = client.get("/openapi.json").json()["paths"]
            exposed = {(path, method.upper()) for path, item in paths.items()
                       for method in item if path.startswith("/profiles/")}
            self.assertEqual(exposed, allowed_paths)

        self.assertEqual(resolver_calls, ["fixture", "fixture", "other"])
        self.assertEqual(self.row_count(m.operations), operation_count)
        self.assertEqual(self.row_count(m.applications), application_count)
        self.assertEqual(self.row_count(m.audit, action="JOB_TASK_REMINDER_QUEUED"), 2)
        with self.store.engine.connect() as connection:
            audit_actions = set(connection.execute(select(m.audit.c.action).distinct()).scalars())
        self.assertLessEqual(audit_actions, {
            "PROFILE_SAVED", "JOB_TASK_CREATED", "JOB_TASK_REMINDER_QUEUED",
            "JOB_TASK_REMINDER_ACKNOWLEDGED",
        })

        reopened = Store(self.url)
        try:
            reopened_app = FastAPI()
            reopened_app.include_router(create_job_tasks_router(
                reopened, lambda _profile_id: QuietHoursPolicy(),
                self.job_authority))
            with TestClient(reopened_app) as reopened_client:
                self.assertEqual(reopened_client.get(
                    "/profiles/other/task-reminders").json(), [other.json()[0]])
        finally:
            reopened.engine.dispose()

    def test_write_routes_lifecycle_and_negative_controls(self):
        body = {"title": "Prepare interview", "due_local": "2999-03-10T09:00",
                "timezone": "America/New_York", "request_id": "w-create"}
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            base = "/profiles/fixture/jobs/job-current/tasks"
            created = client.post(base, json=body)
            self.assertEqual(created.status_code, 200, created.text)
            task_id = created.json()["id"]
            # duplicate delivery of the same request is idempotent
            again = client.post(base, json=body)
            self.assertEqual(again.json()["id"], task_id)
            self.assertEqual(len(client.get(base).json()), 1)
            edited = client.post(f"{base}/{task_id}/edit", json={
                **body, "title": "Prepare final interview", "request_id": "w-edit"})
            self.assertEqual(edited.json()["title"], "Prepare final interview")
            snoozed = client.post(f"{base}/{task_id}/snooze", json={
                "until_local": "2999-03-11T09:00", "timezone": "America/New_York",
                "request_id": "w-snooze"})
            self.assertEqual(snoozed.status_code, 200, snoozed.text)
            done = client.post(f"{base}/{task_id}/complete", json={"request_id": "w-done"})
            self.assertEqual(done.json()["status"], "COMPLETED")
            self.assertEqual(len(done.json()["completion_history"]), 1)
            # completed tasks cannot be edited
            self.assertEqual(client.post(f"{base}/{task_id}/edit", json={
                **body, "request_id": "w-edit2"}).status_code, 422)
            # foreign profile / unauthorized job / unknown task: 404, nothing written
            before = self.row_count(m.audit)
            for path in ("/profiles/other/jobs/job-current/tasks",
                         "/profiles/fixture/jobs/job-other/tasks",
                         "/profiles/fixture/jobs/job-stale-match/tasks"):
                self.assertEqual(client.post(path, json={**body, "request_id": "x"}).status_code, 404, path)
            self.assertEqual(client.post(f"{base}/missing/complete",
                                         json={"request_id": "m"}).status_code, 404)
            self.assertEqual(self.row_count(m.audit), before)
            # malformed fields are rejected before any write
            for bad in ({**body, "title": ""}, {**body, "due_local": "tomorrow"},
                        {**body, "timezone": "Mars/Base"}, {**body, "request_id": " pad "},
                        {**body, "extra": 1}, {**body, "title": 5}):
                self.assertIn(client.post(base, json=bad).status_code, (422,), bad)
            self.assertEqual(self.row_count(m.audit), before)
            self.assertEqual(self.row_count(m.applications), 1)

    def test_repeated_autumn_hour_is_saved_with_an_explicit_fold(self):
        base = "/profiles/fixture/jobs/job-current/tasks"
        body = {"title": "Fold", "due_local": "2999-11-03T01:30",
                "timezone": "America/Chicago", "request_id": "fold-create"}
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            self.assertEqual(client.post(base, json=body).status_code, 422)
            for bad in (2, "1", True):
                self.assertEqual(client.post(base, json={**body, "fold": bad}).status_code,
                                 422, bad)
            earlier = client.post(base, json={**body, "fold": 0}).json()
            self.assertEqual(earlier["due_at"], "2999-11-03T06:30:00+00:00")
            task = f"{base}/{earlier['id']}"
            edited = client.post(f"{task}/edit", json={
                **body, "fold": 1, "request_id": "fold-edit"})
            self.assertEqual(edited.status_code, 200, edited.text)
            self.assertEqual(edited.json()["due_at"], "2999-11-03T07:30:00+00:00")
            # an unchanged schedule keeps the saved choice
            renamed = client.post(f"{task}/edit", json={
                **body, "title": "Renamed", "request_id": "fold-rename"})
            self.assertEqual(renamed.json()["due_at"], "2999-11-03T07:30:00+00:00")
            snooze = {"until_local": "3000-11-02T01:30", "timezone": "America/Chicago",
                      "request_id": "fold-snooze"}
            self.assertEqual(client.post(f"{task}/snooze", json=snooze).status_code, 422)
            snoozed = client.post(f"{task}/snooze", json={**snooze, "fold": 1})
            self.assertEqual(snoozed.status_code, 200, snoozed.text)
            self.assertEqual(snoozed.json()["snoozed_until"], "3000-11-02T07:30:00+00:00")

    def test_cancel_closes_the_task_drops_its_reminder_and_keeps_history(self):
        task = self.create_task("fixture", "job-current", "cancel-me")
        base = f"/profiles/fixture/jobs/job-current/tasks/{task['id']}"
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            scanned = client.post("/profiles/fixture/task-reminders/scan").json()
            self.assertEqual([item["task_id"] for item in scanned], [task["id"]])
            self.assertTrue(scanned[0]["job_title"])
            self.assertTrue(scanned[0]["company"])
            self.assertEqual(client.get("/profiles/fixture/task-reminders").json(), scanned)
            before = self.row_count(m.audit)
            self.assertEqual(client.post(base.replace("fixture", "other") + "/cancel",
                                         json={"request_id": "x"}).status_code, 404)
            self.assertEqual(self.row_count(m.audit), before)
            for _ in range(2):
                cancelled = client.post(base + "/cancel", json={"request_id": "cancel"})
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                self.assertEqual(cancelled.json()["status"], "CANCELLED")
            self.assertEqual([event["type"] for event in cancelled.json()["history"]],
                             ["created", "cancelled"])
            self.assertEqual(cancelled.json()["completion_history"], [])
            self.assertEqual(client.get("/profiles/fixture/task-reminders").json(), [])
            self.assertEqual(client.post("/profiles/fixture/task-reminders/scan").json(), [])
            self.assertEqual(client.post(base + "/complete",
                                         json={"request_id": "late"}).status_code, 422)

    def test_write_routes_fail_closed_without_authority(self):
        with self.client(None, authority=None) as client:
            response = client.post("/profiles/fixture/jobs/job-current/tasks", json={
                "title": "t", "due_local": "2999-03-10T09:00", "timezone": "UTC",
                "request_id": "r"})
            self.assertEqual(response.status_code, 503)

    def test_production_profile_job_authority_over_routes(self):
        body = {"title": "Follow up", "due_local": "2999-03-10T09:00",
                "timezone": "UTC", "request_id": "prod-auth"}
        with self.client(lambda _p: QuietHoursPolicy(),
                         authority=profile_job_authority) as client:
            for job_id in ("job-current", "job-application"):  # current match / owned application
                response = client.post(f"/profiles/fixture/jobs/{job_id}/tasks", json=body)
                self.assertEqual(response.status_code, 200, (job_id, response.text))
                self.assertEqual(len(client.get(f"/profiles/fixture/jobs/{job_id}/tasks").json()), 1)
            before = self.row_count(m.audit)
            for profile_id, job_id in (("fixture", "job-stale-match"),  # stale profile version
                                       ("fixture", "job-other"),        # another profile's match
                                       ("other", "job-current"),        # foreign profile
                                       ("missing", "job-current")):     # unknown profile
                path = f"/profiles/{profile_id}/jobs/{job_id}/tasks"
                self.assertEqual(client.get(path).status_code, 404, path)
                self.assertEqual(client.post(path, json={**body, "request_id": "n"}).status_code,
                                 404, path)
            self.assertEqual(client.get("/profiles/missing/task-reminders").status_code, 404)
            self.assertEqual(self.row_count(m.audit), before)

    def test_malformed_reminder_ack_is_rejected(self):
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            for bad in ({}, {"request_id": ""}, {"request_id": " pad "},
                        {"request_id": 5}, {"request_id": "ok", "extra": True}):
                response = client.post("/profiles/fixture/task-reminders/any/ack", json=bad)
                self.assertEqual(response.status_code, 422, bad)

    def test_application_linked_task_routes_persist_and_reject_foreign_links(self):
        other_version = self.store.profile("other")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.applications.insert().values(
                id="application-foreign", job_id="job-application",
                route_id="route-job-application", profile_id="other",
                profile_version=other_version, state="DRAFT", target="MOCK",
                fact_ids=[], trace={}, document_version=1, confirmation=None,
                created_at="2026-12-14T12:00:00+00:00", submitted_at=None))
        base = "/profiles/fixture/jobs/job-application/tasks"
        body = {"title": "Application-linked task", "due_local": "2999-03-10T09:00",
                "timezone": "UTC", "request_id": "app-link-create",
                "application_id": "application-fixture"}
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            created = client.post(base, json=body)
            self.assertEqual(created.status_code, 200, created.text)
            task_id = created.json()["id"]
            self.assertEqual(created.json()["application_id"], "application-fixture")
            self.assertEqual(client.post(base, json=body).json()["id"], task_id)
            read = client.get(base)
            self.assertEqual(read.status_code, 200, read.text)
            self.assertEqual(read.json()[0]["application_id"], "application-fixture")

            # Editing other fields without sending application_id preserves the explicit link.
            title_edit = {key: value for key, value in body.items()
                          if key != "application_id"}
            kept = client.post(f"{base}/{task_id}/edit", json={
                **title_edit, "title": "Renamed linked task", "request_id": "app-link-title"})
            self.assertEqual(kept.status_code, 200, kept.text)
            self.assertEqual(kept.json()["application_id"], "application-fixture")
            # An explicit null clears the link; an explicit id restores it.
            cleared = client.post(f"{base}/{task_id}/edit", json={
                **title_edit, "request_id": "app-link-clear", "application_id": None})
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertIsNone(cleared.json()["application_id"])
            restored = client.post(f"{base}/{task_id}/edit", json={
                **title_edit, "request_id": "app-link-restore",
                "application_id": "application-fixture"})
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["application_id"], "application-fixture")

            before = self.row_count(m.audit)
            for path, bad_body in (
                    (base, {**body, "request_id": "missing-app",
                            "application_id": "application-missing"}),
                    (base, {**body, "request_id": "foreign-app",
                            "application_id": "application-foreign"}),
                    ("/profiles/fixture/jobs/job-current/tasks",
                     {**body, "request_id": "other-job-app",
                      "application_id": "application-fixture"})):
                response = client.post(path, json=bad_body)
                self.assertEqual(response.status_code, 404, (path, response.text))
            for bad_application in ("", " application-fixture ", "x" * 201, 5, True):
                response = client.post(base, json={
                    **body, "request_id": "bad-app", "application_id": bad_application})
                self.assertEqual(response.status_code, 422, (bad_application, response.text))
            wrong_job_edit = client.post(
                f"/profiles/fixture/jobs/job-current/tasks/missing/edit",
                json={**title_edit, "request_id": "wrong-job-edit",
                      "application_id": "application-fixture"})
            self.assertEqual(wrong_job_edit.status_code, 404, wrong_job_edit.text)
            self.assertEqual(self.row_count(m.audit), before)
            self.assertEqual(self.row_count(m.applications), 2)

            # The task panel does not create or advance an application from task writes.
            application = client.get("/profiles/fixture/jobs/job-application/tasks").json()
            self.assertEqual([item["id"] for item in application], [task_id])
            snoozed = client.post(f"{base}/{task_id}/snooze", json={
                "until_local": "2999-03-11T09:00", "timezone": "UTC",
                "request_id": "app-link-snooze"})
            self.assertEqual(snoozed.status_code, 200, snoozed.text)
            self.assertEqual(snoozed.json()["application_id"], "application-fixture")
            completed = client.post(f"{base}/{task_id}/complete",
                                    json={"request_id": "app-link-complete"})
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertEqual(completed.json()["application_id"], "application-fixture")
            self.assertEqual(self.row_count(m.applications), 2)
            with self.store.engine.connect() as connection:
                state = connection.execute(select(m.applications.c.state).where(
                    m.applications.c.id == "application-fixture")).scalar_one()
            self.assertEqual(state, "DRAFT")

    def test_application_clear_and_relink_authorize_deny_all_without_clearing(self):
        base = "/profiles/fixture/jobs/job-application/tasks"
        body = {"title": "Linked task", "due_local": "2999-03-10T09:00",
                "timezone": "UTC", "request_id": "clear-create",
                "application_id": "application-fixture"}
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            created = client.post(base, json=body)
            self.assertEqual(created.status_code, 200, created.text)
            task_id = created.json()["id"]
        edit = {"title": "Linked task", "due_local": "2999-03-10T09:00",
                "timezone": "UTC"}
        before = self.row_count(m.audit)
        deny_all = lambda _connection, _profile_id, _job_id, _application_id: False
        for authority in (deny_all, None):
            with self.client(lambda _p: QuietHoursPolicy(),
                             application_authority=authority) as client:
                for request_id, payload in (
                        ("deny-clear", {**edit, "request_id": "deny-clear",
                                        "application_id": None}),
                        ("deny-omit", {**edit, "request_id": "deny-omit"}),
                        ("deny-relink", {**edit, "request_id": "deny-relink",
                                         "application_id": "application-fixture"})):
                    response = client.post(f"{base}/{task_id}/edit", json=payload)
                    expected = 503 if (authority is None and request_id == "deny-relink") else 404
                    self.assertEqual(response.status_code, expected,
                                     (authority, request_id, response.text))
                self.assertEqual(self.row_count(m.audit), before)
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            tasks = client.get(base).json()
            self.assertEqual([(row["id"], row["application_id"]) for row in tasks],
                             [(task_id, "application-fixture")])
            self.assertEqual([event["type"] for event in tasks[0]["history"]], ["created"])

    def test_application_linked_task_production_authority_routes(self):
        body = {"title": "Linked via production authority", "due_local": "2999-03-10T09:00",
                "timezone": "UTC", "request_id": "prod-app-link",
                "application_id": "application-fixture"}
        with self.client(lambda _p: QuietHoursPolicy(),
                         authority=profile_job_authority) as client:
            allowed = client.post("/profiles/fixture/jobs/job-application/tasks",
                                  json=body)
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertEqual(allowed.json()["application_id"], "application-fixture")
            before = self.row_count(m.audit)
            for path in ("/profiles/fixture/jobs/job-current/tasks",
                         "/profiles/other/jobs/job-application/tasks"):
                self.assertEqual(client.post(path, json={
                    **body, "request_id": "prod-app-denied"}).status_code, 404, path)
            self.assertEqual(self.row_count(m.audit), before)

    def test_application_linked_reminders_expose_application_context(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=2)).astimezone(
            ZoneInfo("America/Chicago")).replace(tzinfo=None).isoformat(timespec="minutes")
        allow = lambda _connection, _profile_id, _job_id, _application_id: True
        linked = create_job_task(
            self.store, "fixture", "job-application", "Prepare application follow-up",
            due_local, "America/Chicago", "linked-reminder-route",
            application_id="application-fixture", authorize_application=allow)
        unlinked = create_job_task(
            self.store, "fixture", "job-current", "Job-only reminder",
            due_local, "America/Chicago", "unlinked-reminder-route")
        # A damaged cross-job link must not enrich the reminder with another job's application.
        cross_job = create_job_task(
            self.store, "fixture", "job-current", "Cross-job stale link",
            due_local, "America/Chicago", "cross-job-reminder-route",
            application_id="application-fixture", authorize_application=allow)
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            scan = client.post("/profiles/fixture/task-reminders/scan")
            pending = client.get("/profiles/fixture/task-reminders")
        self.assertEqual(scan.status_code, 200, scan.text)
        self.assertEqual(pending.status_code, 200, pending.text)
        self.assertEqual(pending.json(), scan.json())
        rows = {row["task_id"]: row for row in scan.json()}
        self.assertEqual(rows[linked["id"]]["application_id"], "application-fixture")
        self.assertEqual(rows[linked["id"]]["application_state"], "DRAFT")
        self.assertEqual(rows[linked["id"]]["application_target"], "MOCK")
        self.assertEqual(rows[linked["id"]]["job_title"], "Synthetic job-application")
        self.assertTrue(rows[linked["id"]]["company"])
        self.assertIsNone(rows[unlinked["id"]]["application_id"])
        self.assertNotIn("application_state", rows[unlinked["id"]])
        self.assertEqual(rows[cross_job["id"]]["application_id"], "application-fixture")
        self.assertIsNone(rows[cross_job["id"]]["application_state"])
        self.assertIsNone(rows[cross_job["id"]]["application_target"])
        self.assertEqual(rows[cross_job["id"]]["job_title"], "Synthetic job-current")
        with self.client(lambda _p: QuietHoursPolicy()) as client:
            ack = client.post(
                f"/profiles/fixture/task-reminders/{rows[linked['id']]['reminder_id']}/ack",
                json={"request_id": "linked-reminder-ack"})
            self.assertEqual(ack.status_code, 200, ack.text)
            remaining = client.get("/profiles/fixture/task-reminders").json()
            self.assertEqual({row["task_id"] for row in remaining},
                             {unlinked["id"], cross_job["id"]})

    def test_application_link_authority_fails_closed_when_unavailable(self):
        base = "/profiles/fixture/jobs/job-application/tasks"
        body = {"title": "Linked task", "due_local": "2999-03-10T09:00",
                "timezone": "UTC", "request_id": "closed-app-link",
                "application_id": "application-fixture"}
        with self.client(lambda _p: QuietHoursPolicy(),
                         application_authority=None) as client:
            response = client.post(base, json=body)
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(self.row_count(m.audit, action="JOB_TASK_CREATED"), 0)
        task = self.create_task("fixture", "job-application", "closed-existing")
        allow = lambda _connection, _profile_id, _job_id, _application_id: True
        linked = create_job_task(
            self.store, "fixture", "job-application", "Existing linked task",
            "2999-03-10T09:00", "UTC", "closed-existing-link",
            application_id="application-fixture", authorize_application=allow)
        self.assertEqual(linked["application_id"], "application-fixture")
        before = self.row_count(m.audit)
        with self.client(lambda _p: QuietHoursPolicy(),
                         application_authority=None) as client:
            # Unlinked tasks keep working on job authority; linked task lifecycle is denied.
            self.assertEqual(client.post(
                f"/profiles/fixture/jobs/job-current/tasks",
                json={**body, "request_id": "unlinked-only",
                      "application_id": None}).status_code, 200)
            before = self.row_count(m.audit)
            self.assertEqual(client.post(
                f"{base}/{linked['id']}/complete",
                json={"request_id": "closed-complete"}).status_code, 404)
            self.assertEqual(client.post(
                f"{base}/{linked['id']}/edit",
                json={"title": "Denied", "due_local": "2999-03-10T09:00",
                      "timezone": "UTC", "request_id": "closed-edit"}).status_code, 404)
            self.assertEqual(self.row_count(m.audit), before)
            self.assertEqual(task["status"], "OPEN")


if __name__ == "__main__":
    unittest.main()
