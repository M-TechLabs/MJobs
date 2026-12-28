"""Issue #458 job-task persistence, lifecycle and reminder boundaries."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import event, select

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.notifications.quiet_hours import QuietHoursPolicy
from services.discovery import scheduler as scheduler_module
from services.notifications.configuration import NotificationConfig
from services.tracking.job_tasks import (
    acknowledge_job_task_reminder, complete_job_task, create_job_task,
    due_job_task_reminders, edit_job_task, list_job_tasks,
    pending_job_task_reminders, queue_due_job_task_reminders, snooze_job_task,
)
from tests.integration.test_spine import PROFILE


class JobTasks458Tests(unittest.TestCase):
    def setUp(self):
        scheduler_module._job_task_reminder_cursor = None
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-job-tasks-458-")
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'tasks.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Synthetic Applicant",
                                 "email": "other@example.invalid"})
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="task-company", name="Synthetic Employer", domain="example.test"))
            connection.execute(m.jobs.insert().values(
                id="task-job", company_id="task-company", requisition="TASK-1",
                title="Synthetic Analyst", description="Synthetic fixture role.",
                skills=[], location="Remote", remote_type="REMOTE_US", attributes={}))
            connection.execute(m.routes.insert().values(
                id="task-route", job_id="task-job", company_id="task-company",
                provider="GREENHOUSE", tenant="example", requisition="TASK-1",
                url="https://example.test/jobs/TASK-1"))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    @staticmethod
    def future_local(days=2):
        return (datetime.now(timezone.utc) + timedelta(days=days)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                second=0, microsecond=0, tzinfo=None).isoformat(timespec="minutes")

    def test_lifecycle_is_profile_scoped_durable_and_completion_cancels_reminders(self):
        due = self.future_local()
        task = create_job_task(self.store, "fixture", "task-job", "Prepare interview notes",
                               due, "America/Chicago", "create-one")
        self.assertEqual(task["status"], "OPEN")
        self.assertEqual(task["due_local"], due)
        self.assertEqual(task["timezone"], "America/Chicago")
        edited = edit_job_task(self.store, "fixture", "task-job", task["id"], "edit-one",
                               title="Review role requirements")
        self.assertEqual(edited["title"], "Review role requirements")
        self.assertEqual(len(edited["history"]), 2)

        snooze_local = self.future_local(days=3)
        snoozed = snooze_job_task(self.store, "fixture", "task-job", task["id"],
                                  snooze_local, "America/Chicago", "snooze-one")
        self.assertTrue(snoozed["snoozed_until"])
        self.assertEqual(snoozed["history"][-1]["type"], "snoozed")
        completed = complete_job_task(self.store, "fixture", "task-job", task["id"],
                                      "complete-one")
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertEqual(len(completed["completion_history"]), 1)
        self.assertEqual(complete_job_task(self.store, "fixture", "task-job", task["id"],
                                           "complete-one"), completed)
        self.assertEqual(due_job_task_reminders(
            self.store, "fixture", at=datetime.now(timezone.utc) + timedelta(days=10)), [])
        self.assertEqual(queue_due_job_task_reminders(
            self.store, "fixture", at=datetime.now(timezone.utc) + timedelta(days=10)), [])

        reopened = Store(self.url)
        try:
            persisted = list_job_tasks(reopened, "fixture", "task-job")
            self.assertEqual(persisted, [completed])
            self.assertEqual(list_job_tasks(reopened, "other", "task-job"), [])
        finally:
            reopened.engine.dispose()

    def test_due_scan_honors_snooze_quiet_hours_and_completion(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=2)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        task = create_job_task(self.store, "fixture", "task-job", "Synthetic overdue task",
                               due_local, "America/Chicago", "due-one")
        due = due_job_task_reminders(self.store, "fixture", at=now)
        self.assertEqual([row["task_id"] for row in due], [task["id"]])
        queued = queue_due_job_task_reminders(self.store, "fixture", at=now)
        self.assertEqual(queued, queue_due_job_task_reminders(self.store, "fixture", at=now))
        self.assertEqual(len(pending_job_task_reminders(self.store, "fixture")), 1)
        edit_job_task(self.store, "fixture", "task-job", task["id"], "due-title-edit",
                      title="Updated overdue task")
        refreshed = queue_due_job_task_reminders(self.store, "fixture", at=now)
        self.assertEqual(len(refreshed), 1)
        self.assertEqual(refreshed[0]["reminder_id"], queued[0]["reminder_id"])
        self.assertEqual(refreshed[0]["title"], "Updated overdue task")
        reopened = Store(self.url)
        try:
            self.assertEqual(pending_job_task_reminders(reopened, "fixture"), refreshed)
        finally:
            reopened.engine.dispose()
        acknowledge_job_task_reminder(self.store, "fixture", queued[0]["reminder_id"], "ack-one")
        self.assertEqual(pending_job_task_reminders(self.store, "fixture"), [])
        quiet = QuietHoursPolicy(enabled=True, time_zone="UTC",
                                 start_local=now.strftime("%H:%M"),
                                 end_local=(now + timedelta(minutes=1)).strftime("%H:%M"))
        self.assertEqual(due_job_task_reminders(
            self.store, "fixture", at=now, quiet_hours=quiet), [])
        snooze_local = (now + timedelta(hours=2)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        snooze_job_task(self.store, "fixture", "task-job", task["id"],
                        snooze_local, "America/Chicago", "due-snooze")
        self.assertEqual(due_job_task_reminders(self.store, "fixture", at=now), [])
        later = datetime.fromisoformat(due_job_task_reminders(
            self.store, "fixture", at=now + timedelta(hours=3))[0]["reminder_at"])
        self.assertGreater(later, now)

    def test_pause_all_keeps_due_reminder_once_without_scheduling_automation(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app
        from services.discovery.search_profiles import save_search_profile
        from services.discovery.sources.collect import configure_source

        client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        self.addCleanup(client.close)
        source = configure_source(self.store, "pause-board", jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "pause-search", "profile_id": "fixture", "name": "Due search",
            "enabled": True, "include_titles": ["Analyst"], "remote": "ANY",
            "employment_types": [], "source_ids": [source],
        })
        now = datetime(2026, 10, 1, 17, tzinfo=timezone.utc)
        task = create_job_task(self.store, "fixture", "task-job", "Review deadline",
                               "2026-10-01T16:55", "UTC", "pause-task")
        version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="pause-match", job_id="task-job", profile_id="fixture",
                profile_version=version, score=75, missing=[], components={},
            ))

        path = "/profiles/fixture/automation-switches"
        initial = client.get(path).json()
        choices = {**initial["switches"], "document_generation_enabled": False}
        paused = client.put(path, json={"expected_version": initial["version"],
                                        "switches": {**choices, "paused": True}})
        self.assertEqual(paused.status_code, 200, paused.text)
        saved = client.get(path).json()
        self.assertEqual(saved, paused.json())
        self.assertEqual(saved["switches"], {**choices, "paused": True})
        self.assertFalse(saved["automation_policy"]["external_submission_enabled"])
        self.assertEqual(client.put(path, json={"expected_version": initial["version"],
                                                "switches": choices}).status_code, 409)

        reopened = Store(self.url)
        try:
            profile = reopened.profile("fixture")
            self.assertEqual(profile["version"], version)
            self.assertEqual(profile["preferences"]["automation_switches"], saved["switches"])
            with patch.object(scheduler_module, "publish_scheduler_heartbeat"):
                for store in (self.store, reopened):
                    tick = scheduler_module.scheduler_tick(store, object(), at=now)
                    self.assertEqual(tick["scheduled"], [])
                    self.assertEqual(store.count(m.operations.name), 0)
                    pending = tick["job_task_reminders"]["profiles"][0]["pending"]
                    self.assertEqual([r["task_id"] for r in pending], [task["id"]])
                    visible = client.get("/profiles/fixture/task-reminders").json()
                    self.assertEqual([r["reminder_id"] for r in visible], [pending[0]["reminder_id"]])
                with reopened.engine.connect() as connection:
                    queued = connection.execute(select(m.audit.c.id).where(
                        m.audit.c.action == "JOB_TASK_REMINDER_QUEUED")).all()
                self.assertEqual(len(queued), 1)

                resumed = client.put(path, json={"expected_version": saved["version"],
                                                  "switches": {**choices, "paused": False}})
                self.assertEqual(resumed.json()["switches"], choices)
                tick = scheduler_module.scheduler_tick(reopened, object(), at=now)
                self.assertEqual([row["source_id"] for row in tick["scheduled"]], [source])
        finally:
            reopened.engine.dispose()

    def test_scheduler_tick_queues_due_reminder_once_and_preserves_it_after_restart(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=5)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        task = create_job_task(self.store, "fixture", "task-job", "Scheduler reminder",
                               due_local, "America/Chicago", "scheduler-create")
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="scheduler-match-fixture",
                job_id="task-job", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"],
                score=75, missing=[], components={},
            ))

        with (patch.object(scheduler_module, "schedule_due_sources", return_value={}),
              patch.object(scheduler_module, "publish_scheduler_heartbeat")):
            first = scheduler_module.scheduler_tick(self.store, object(), at=now)
            second = scheduler_module.scheduler_tick(self.store, object(), at=now)

        queued = first["job_task_reminders"]["profiles"]
        self.assertEqual([row["profile_id"] for row in queued], ["fixture"])
        self.assertEqual(len(queued[0]["pending"]), 1)
        self.assertEqual(queued[0]["pending"][0]["task_id"], task["id"])
        self.assertEqual(second["job_task_reminders"]["profiles"][0]["pending"],
                         queued[0]["pending"])

        reopened = Store(self.url)
        try:
            with (patch.object(scheduler_module, "schedule_due_sources", return_value={}),
                  patch.object(scheduler_module, "publish_scheduler_heartbeat")):
                after_restart = scheduler_module.scheduler_tick(reopened, object(), at=now)
            self.assertEqual(after_restart["job_task_reminders"]["profiles"][0]["pending"],
                             queued[0]["pending"])
            with reopened.engine.connect() as connection:
                events = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.action == "JOB_TASK_REMINDER_QUEUED",
                    m.audit.c.payload["profile_id"].as_string() == "fixture",
                )).all()
            self.assertEqual(len(events), 1)
        finally:
            reopened.engine.dispose()

    def test_company_pause_keeps_due_reminder_once_without_scheduling_automation(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app
        from services.discovery.pause import pause_company, resume_company

        client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        self.addCleanup(client.close)
        now = datetime(2026, 10, 1, 17, tzinfo=timezone.utc)
        task = create_job_task(self.store, "fixture", "task-job", "Review company deadline",
                               "2026-10-01T16:55", "UTC", "company-pause-task")
        version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="company-pause-match", job_id="task-job", profile_id="fixture",
                profile_version=version, score=75, missing=[], components={},
            ))
        pause_company(self.store, "task-company", reason="Synthetic company hold")

        with (patch.object(scheduler_module, "schedule_due_sources", return_value={"scheduled": []}),
              patch.object(scheduler_module, "publish_scheduler_heartbeat")):
            first = scheduler_module.scheduler_tick(self.store, object(), at=now)
            second = scheduler_module.scheduler_tick(self.store, object(), at=now)

        self.assertEqual(first["scheduled"], [])
        self.assertEqual(self.store.count(m.operations.name), 0)
        pending = first["job_task_reminders"]["profiles"][0]["pending"]
        self.assertEqual([r["task_id"] for r in pending], [task["id"]])
        self.assertEqual(second["job_task_reminders"]["profiles"][0]["pending"], pending)
        visible = client.get("/profiles/fixture/task-reminders")
        self.assertEqual(visible.status_code, 200, visible.text)
        self.assertEqual([r["reminder_id"] for r in visible.json()],
                         [pending[0]["reminder_id"]])

        resume_company(self.store, "task-company")
        with (patch.object(scheduler_module, "schedule_due_sources", return_value={"scheduled": []}),
              patch.object(scheduler_module, "publish_scheduler_heartbeat")):
            resumed = scheduler_module.scheduler_tick(self.store, object(), at=now)
        self.assertEqual(resumed["job_task_reminders"]["profiles"][0]["pending"], pending)

    def test_scheduler_reminder_scan_observes_quiet_hours_and_job_authority(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=5)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        create_job_task(self.store, "fixture", "task-job", "Reminder policy task",
                        due_local, "America/Chicago", "policy-create")
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="policy-match-fixture", job_id="task-job", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"],
                score=75, missing=[], components={},
            ))
        policy = QuietHoursPolicy(
            enabled=True, time_zone="UTC", start_local=now.strftime("%H:%M"),
            end_local=(now + timedelta(minutes=2)).strftime("%H:%M"))
        with patch("services.notifications.configuration.load_config",
                   return_value=NotificationConfig(quiet_hours=policy)):
            quiet_result = scheduler_module.schedule_due_job_task_reminders(
                self.store, at=now)
        self.assertEqual(quiet_result["profiles"][0]["pending"], [])

        scheduler_module._job_task_reminder_cursor = None
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.delete().where(
                m.matches.c.id == "policy-match-fixture"))
        with patch("services.notifications.configuration.load_config",
                   return_value=NotificationConfig()):
            unauthorized = scheduler_module.schedule_due_job_task_reminders(
                self.store, at=now)
        self.assertEqual(unauthorized["profiles"], [{
            "profile_id": "fixture", "pending": [], "unavailable_jobs": ["task-job"]}])
        self.assertEqual(unauthorized["failed_profiles"], 0)
        self.assertEqual(pending_job_task_reminders(self.store, "fixture"), [])

    def test_scheduler_reminder_profiles_are_ordered_and_processed_in_bounded_batches(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=5)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        for profile_id in ("other", "fixture"):
            create_job_task(self.store, profile_id, "task-job", "Ordered reminder",
                            due_local, "America/Chicago", f"ordered-{profile_id}")
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.insert().values(
                    id=f"ordered-match-{profile_id}",
                    job_id="task-job", profile_id=profile_id,
                    profile_version=self.store.profile(profile_id)["version"],
                    score=75, missing=[], components={},
                ))
        scheduler_module._job_task_reminder_cursor = None
        with patch.object(scheduler_module, "MAX_JOB_TASK_REMINDER_PROFILES", 1), \
                patch("services.notifications.configuration.load_config",
                      return_value=NotificationConfig()):
            first = scheduler_module.schedule_due_job_task_reminders(self.store, at=now)
            second = scheduler_module.schedule_due_job_task_reminders(self.store, at=now)
        self.assertEqual([row["profile_id"] for row in first["profiles"]], ["fixture"])
        self.assertEqual([row["profile_id"] for row in second["profiles"]], ["other"])

    def test_scheduler_continues_after_one_profile_has_an_unauthorized_stale_job(self):
        """The stale job is reported; neither it nor its profile blocks anything else."""
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=5)).astimezone(
            ZoneInfo("America/Chicago")).replace(
                tzinfo=None).isoformat(timespec="minutes")
        for profile_id in ("fixture", "other"):
            create_job_task(self.store, profile_id, "task-job", "Profile isolation",
                            due_local, "America/Chicago", f"isolated-{profile_id}")
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id="isolation-match-fixture", job_id="task-job", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"],
                score=75, missing=[], components={},
            ))
        scheduler_module._job_task_reminder_cursor = None
        with patch("services.notifications.configuration.load_config",
                   return_value=NotificationConfig()):
            result = scheduler_module.schedule_due_job_task_reminders(self.store, at=now)
        self.assertEqual([row["profile_id"] for row in result["profiles"]],
                         ["fixture", "other"])
        self.assertEqual(result["failed_profiles"], 0)
        self.assertEqual(result["profiles"][1]["pending"], [])
        self.assertEqual(result["profiles"][1]["unavailable_jobs"], ["task-job"])
        self.assertEqual(len(result["profiles"][0]["pending"]), 1)

    def test_validation_rejects_dst_gaps_ambiguous_times_and_invalid_edits(self):
        for due in ("2026-03-08T02:30", "2026-11-01T01:30"):
            with self.assertRaises(ValueError):
                create_job_task(self.store, "fixture", "task-job", "DST task", due,
                                "America/Chicago", f"invalid-{due}")
        early = create_job_task(self.store, "fixture", "task-job", "Early fold",
                                "2026-11-01T01:30", "America/Chicago", "fold-zero", fold=0)
        late = create_job_task(self.store, "fixture", "task-job", "Late fold",
                               "2026-11-01T01:30", "America/Chicago", "fold-one", fold=1)
        self.assertNotEqual(early["due_at"], late["due_at"])
        normal = create_job_task(self.store, "fixture", "task-job", "Move into repeated hour",
                                 "2026-10-30T09:00", "America/Chicago", "normal-time")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            edit_job_task(self.store, "fixture", "task-job", normal["id"], "ambiguous-edit",
                          due_local="2026-11-01T01:30")
        selected = edit_job_task(self.store, "fixture", "task-job", normal["id"], "fold-edit",
                                 due_local="2026-11-01T01:30", fold=1)
        self.assertEqual(selected["fold"], 1)
        with self.assertRaises(ValueError):
            create_job_task(self.store, "fixture", "task-job", "   ", self.future_local(),
                            "America/Chicago", "blank-title")
        with self.assertRaises(ValueError):
            create_job_task(self.store, "fixture", "task-job", "Bad timezone", self.future_local(),
                            "Not/AZone", "bad-zone")
        with self.assertRaises(ValueError):
            edit_job_task(self.store, "fixture", "task-job", early["id"], "bad-edit",
                          title="x" * 201)
        with self.assertRaises(LookupError):
            complete_job_task(self.store, "fixture", "task-job", "missing", "missing-complete")

    def test_concurrent_completion_is_atomic_and_records_one_completed_event(self):
        task = create_job_task(self.store, "fixture", "task-job", "Concurrent completion",
                               self.future_local(), "America/Chicago", "concurrent-create")
        barrier = threading.Barrier(2)
        workers = [Store(self.url), Store(self.url)]

        def pause_before_write_lock(_connection, _cursor, statement, *_args):
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                barrier.wait(timeout=10)

        for worker in workers:
            event.listen(worker.engine, "before_cursor_execute", pause_before_write_lock)

        def complete(worker, request_id):
            try:
                return "completed", complete_job_task(
                    worker, "fixture", "task-job", task["id"], request_id)
            except ValueError as error:
                return "conflict", str(error)

        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(complete, workers[0], "complete-worker-one"),
                           executor.submit(complete, workers[1], "complete-worker-two")]
                outcomes = [future.result(timeout=30) for future in futures]
            self.assertEqual(sorted(kind for kind, _ in outcomes), ["completed", "conflict"])
            completed = next(value for kind, value in outcomes if kind == "completed")
            self.assertEqual(completed["status"], "COMPLETED")
            self.assertEqual(len(completed["completion_history"]), 1)
            self.assertIn("Completed tasks cannot be changed",
                          next(value for kind, value in outcomes if kind == "conflict"))
            persisted = list_job_tasks(self.store, "fixture", "task-job")
            self.assertEqual(len(persisted), 1)
            self.assertEqual(persisted[0]["status"], "COMPLETED")
            self.assertEqual(len(persisted[0]["completion_history"]), 1)
            with self.store.engine.connect() as connection:
                events = connection.execute(select(m.audit.c.id).where(
                    m.audit.c.entity_id == identity("job-task-list", "fixture", "task-job"),
                    m.audit.c.action == "JOB_TASK_COMPLETED",
                )).all()
            self.assertEqual(len(events), 1)
        finally:
            for worker in workers:
                worker.engine.dispose()

    def test_application_linked_tasks_are_explicit_editable_and_survive_restart(self):
        due = self.future_local()

        def allow(_connection, _profile_id, _job_id, _application_id):
            return True

        linked = create_job_task(self.store, "fixture", "task-job", "Prepare application",
                                 due, "America/Chicago", "linked-create",
                                 application_id="application-linked",
                                 authorize_application=allow)
        self.assertEqual(linked["application_id"], "application-linked")
        plain = create_job_task(self.store, "fixture", "task-job", "Job-only task",
                                due, "America/Chicago", "plain-create")
        self.assertIsNone(plain["application_id"])

        # Replaying the same request with the same link is idempotent; changing the link conflicts.
        replay = create_job_task(self.store, "fixture", "task-job", "Prepare application",
                                 due, "America/Chicago", "linked-create",
                                 application_id="application-linked",
                                 authorize_application=allow)
        self.assertEqual(replay["id"], linked["id"])
        with self.assertRaisesRegex(ValueError, "different content"):
            create_job_task(self.store, "fixture", "task-job", "Prepare application",
                            due, "America/Chicago", "linked-create",
                            application_id="application-other",
                            authorize_application=allow)

        renamed = edit_job_task(self.store, "fixture", "task-job", linked["id"], "linked-rename",
                                title="Submit application follow-up",
                                authorize_application=allow)
        self.assertEqual(renamed["application_id"], "application-linked")
        self.assertEqual(renamed["title"], "Submit application follow-up")
        relinked = edit_job_task(self.store, "fixture", "task-job", linked["id"], "linked-relink",
                                 application_id="application-second",
                                 authorize_application=allow)
        self.assertEqual(relinked["application_id"], "application-second")
        cleared = edit_job_task(self.store, "fixture", "task-job", linked["id"], "linked-clear",
                                application_id=None, authorize_application=allow)
        self.assertIsNone(cleared["application_id"])
        relinked = edit_job_task(self.store, "fixture", "task-job", linked["id"], "linked-again",
                                 application_id="application-second",
                                 authorize_application=allow)
        self.assertEqual(relinked["application_id"], "application-second")

        for request_id, bad in (("bad-empty", ""), ("bad-space", "  "),
                                ("bad-padded", " application "), ("bad-long", "x" * 201),
                                ("bad-type", 5), ("bad-bool", True)):
            with self.assertRaises(ValueError, msg=request_id):
                create_job_task(self.store, "fixture", "task-job", "Bad link", due,
                                "America/Chicago", request_id, application_id=bad)
        with self.assertRaises(ValueError):
            edit_job_task(self.store, "fixture", "task-job", linked["id"], "bad-link-edit",
                          application_id=" padded ")

        reopened = Store(self.url)
        try:
            persisted = {item["id"]: item for item in list_job_tasks(
                reopened, "fixture", "task-job")}
            self.assertEqual(persisted[linked["id"]]["application_id"], "application-second")
            self.assertIsNone(persisted[plain["id"]]["application_id"])
        finally:
            reopened.engine.dispose()

    def test_application_link_authority_is_checked_and_fails_closed(self):
        calls = []

        def deny(_connection, _profile_id, _job_id, _application_id):
            return False

        # A non-null link never bypasses authority just because no callback was supplied.
        with self.assertRaises(PermissionError):
            create_job_task(self.store, "fixture", "task-job", "No authority link",
                            self.future_local(), "America/Chicago", "no-authority-link",
                            application_id="application-missing")
        self.assertEqual(list_job_tasks(self.store, "fixture", "task-job"), [])
        with self.assertRaises(PermissionError):
            create_job_task(self.store, "fixture", "task-job", "Denied link",
                            self.future_local(), "America/Chicago", "denied-link",
                            application_id="application-linked",
                            authorize_application=deny)
        self.assertEqual(list_job_tasks(self.store, "fixture", "task-job"), [])

        def allow(_connection, profile_id, job_id, application_id):
            calls.append((profile_id, job_id, application_id))
            return True

        created = create_job_task(self.store, "fixture", "task-job", "Allowed link",
                                  self.future_local(), "America/Chicago", "allowed-link",
                                  application_id="application-linked",
                                  authorize_application=allow)
        self.assertEqual(calls, [("fixture", "task-job", "application-linked")])
        calls.clear()
        unlinked = create_job_task(self.store, "fixture", "task-job", "Unlinked task",
                                   self.future_local(), "America/Chicago", "unlinked-task",
                                   authorize_application=allow)
        self.assertEqual(calls, [])
        with self.assertRaises(PermissionError):
            edit_job_task(self.store, "fixture", "task-job", unlinked["id"], "no-authority-edit",
                          application_id="application-missing", authorize_application=None)
        with self.assertRaises(PermissionError):
            edit_job_task(self.store, "fixture", "task-job", unlinked["id"], "denied-edit-link",
                          application_id="application-missing", authorize_application=deny)
        self.assertIsNone(next(item for item in list_job_tasks(
            self.store, "fixture", "task-job") if item["id"] == unlinked["id"])["application_id"])

        # Clearing or relinking must authorize the existing link, not only the requested value.
        with self.assertRaises(PermissionError):
            edit_job_task(self.store, "fixture", "task-job", created["id"], "denied-clear",
                          application_id=None, authorize_application=deny)
        with self.assertRaises(PermissionError):
            edit_job_task(self.store, "fixture", "task-job", created["id"], "denied-clear-none",
                          application_id=None, authorize_application=None)

        def only_second(_connection, _profile_id, _job_id, application_id):
            return application_id == "application-second"

        with self.assertRaises(PermissionError):
            edit_job_task(self.store, "fixture", "task-job", created["id"], "denied-relink",
                          application_id="application-second",
                          authorize_application=only_second)
        with self.assertRaises(PermissionError):
            complete_job_task(self.store, "fixture", "task-job", created["id"],
                              "denied-complete-none", authorize_application=None)
        persisted = next(item for item in list_job_tasks(self.store, "fixture", "task-job")
                         if item["id"] == created["id"])
        self.assertEqual(persisted["application_id"], "application-linked")
        self.assertEqual(persisted["status"], "OPEN")
        self.assertEqual(persisted["title"], "Allowed link")

        for operation in (
                lambda: edit_job_task(self.store, "fixture", "task-job", created["id"],
                                      "denied-edit", title="Denied edit",
                                      authorize_application=deny),
                lambda: complete_job_task(self.store, "fixture", "task-job", created["id"],
                                          "denied-complete", authorize_application=deny),
                lambda: snooze_job_task(self.store, "fixture", "task-job", created["id"],
                                        self.future_local(3), "America/Chicago",
                                        "denied-snooze", authorize_application=deny)):
            with self.assertRaises(PermissionError):
                operation()
        persisted = next(item for item in list_job_tasks(self.store, "fixture", "task-job")
                         if item["id"] == created["id"])
        self.assertEqual(persisted["status"], "OPEN")
        self.assertEqual(persisted["title"], "Allowed link")

    def test_application_linked_reminders_carry_link_and_reflect_current_task_state(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        due_local = (now - timedelta(minutes=2)).astimezone(
            ZoneInfo("America/Chicago")).replace(tzinfo=None).isoformat(timespec="minutes")

        def allow(_connection, _profile_id, _job_id, _application_id):
            return True

        linked = create_job_task(self.store, "fixture", "task-job", "Linked reminder",
                                 due_local, "America/Chicago", "linked-reminder",
                                 application_id="application-linked",
                                 authorize_application=allow)
        due = due_job_task_reminders(self.store, "fixture", at=now)
        self.assertEqual([(row["task_id"], row["application_id"]) for row in due],
                         [(linked["id"], "application-linked")])
        queued = queue_due_job_task_reminders(self.store, "fixture", at=now)
        self.assertEqual(queued[0]["application_id"], "application-linked")
        pending = pending_job_task_reminders(self.store, "fixture")
        self.assertEqual(pending[0]["application_id"], "application-linked")
        edit_job_task(self.store, "fixture", "task-job", linked["id"], "unlink-reminder",
                      application_id=None, authorize_application=allow)
        self.assertIsNone(pending_job_task_reminders(self.store, "fixture")[0]["application_id"])


if __name__ == "__main__":
    unittest.main()
