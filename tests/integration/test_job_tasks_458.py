"""Issue #458 job-task persistence, lifecycle and reminder boundaries."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from packages.persistence import models as m
from packages.persistence.store import Store
from services.notifications.quiet_hours import QuietHoursPolicy
from services.tracking.job_tasks import (
    acknowledge_job_task_reminder, complete_job_task, create_job_task,
    due_job_task_reminders, edit_job_task, list_job_tasks,
    pending_job_task_reminders, queue_due_job_task_reminders, snooze_job_task,
)
from tests.integration.test_spine import PROFILE


class JobTasks458Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-job-tasks-458-")
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'tasks.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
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


if __name__ == "__main__":
    unittest.main()
