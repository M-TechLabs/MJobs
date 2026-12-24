"""Connected acceptance for the job task, history and in-app reminder workflow (Refs #458)."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.notifications.configuration import NotificationConfig
from services.notifications.quiet_hours import QuietHoursPolicy
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
ZONE = "America/Chicago"
JOB_TITLE = "Synthetic Task Workflow Role"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class JobTaskWorkflowBrowserTests(unittest.TestCase):
    @contextmanager
    def serve(self, database_url, root, sock):
        """Run one API process lifetime over the durable database, then release it."""
        store = Store(database_url)
        server = uvicorn.Server(uvicorn.Config(
            create_app(store, "http://127.0.0.1:1", root,
                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
            log_level="error", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated job-task API did not start")
                time.sleep(0.02)
            yield store
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated job-task API did not stop")

    def test_task_history_and_reminders_survive_restart(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-job-tasks-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'tasks.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            capture_manual_job(store, {
                "request_id": "job-tasks-workflow",
                "title": JOB_TITLE,
                "company": "Synthetic Task Employer",
                "description": "Fictional job for planning follow-up work.",
                "reference_url": "https://jobs.example.test/job-tasks-workflow",
                "profile_id": PROFILE["id"],
            })
            recalculate(store, PROFILE["id"])
            store.engine.dispose()

            now = datetime.now(timezone.utc)
            quiet_now = QuietHoursPolicy(
                enabled=True, time_zone="UTC",
                start_local=(now - timedelta(hours=2)).strftime("%H:%M"),
                end_local=(now + timedelta(hours=2)).strftime("%H:%M"))
            settings = {"config": NotificationConfig(quiet_hours=quiet_now)}
            external = []

            def count(open_store, table, *where):
                with open_store.engine.connect() as connection:
                    return connection.execute(
                        select(func.count()).select_from(table).where(*where)).scalar_one()

            def open_job(page):
                page.locator(".job-card").filter(has_text=JOB_TITLE).click()
                panel = page.get_by_role("region", name="Job tasks", exact=True)
                expect(panel).to_be_visible()
                expect(panel.get_by_text("Loading job tasks")).to_have_count(0)
                return panel

            def add_task(panel, title, due_local):
                panel.get_by_label("New task title").fill(title)
                panel.get_by_label("New task due date").fill(due_local)
                panel.get_by_label("New task timezone").fill(ZONE)
                panel.get_by_role("button", name="Add task").click()

            def check_reminders(page, panel):
                button = panel.get_by_role("button", name="Check due reminders")
                with page.expect_response(
                        lambda response: response.url.endswith("/task-reminders/scan")) as scan:
                    button.click()
                self.assertEqual(scan.value.status, 200)
                expect(button).to_be_enabled()

            def history(panel, title):
                return panel.get_by_role("list", name=f"Task history for {title}").get_by_role(
                    "listitem")

            def open_app(browser, sock):
                """A new context per server lifetime: nothing cached survives the restart."""
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                context = browser.new_context(viewport={"width": 1365, "height": 1000})

                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(8000)
                return context, page, origin

            def start_on_jobs(page, origin):
                page.goto(origin, wait_until="domcontentloaded")
                page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                page.reload(wait_until="domcontentloaded")

            with patch("services.notifications.configuration.load_config",
                       lambda: settings["config"]), sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                first_socket = bound_browser_socket()
                context, page, origin = open_app(browser, first_socket)
                with self.serve(database_url, root, first_socket) as live:
                    start_on_jobs(page, origin)
                    panel = open_job(page)
                    reminders = panel.get_by_role("list", name="Due reminders for this job")

                    # A wall-clock time skipped by spring-forward is refused, not guessed.
                    add_task(panel, "Gap task", "2026-03-08T02:30")
                    expect(panel.get_by_role("alert")).to_contain_text("could not be created")
                    expect(panel.get_by_text("No tasks are saved for this job.")).to_have_count(0)
                    expect(panel.locator("li[data-task-id]")).to_have_count(0)

                    add_task(panel, "Follow up", "2026-03-09T09:00")
                    expect(panel.locator("li[data-task-id]")).to_have_count(1)
                    expect(panel).to_contain_text(f"Due 2026-03-09T09:00 ({ZONE})")
                    expect(history(panel, "Follow up")).to_have_text([re.compile("^created")])

                    check_reminders(page, panel)
                    expect(reminders).to_have_count(0)
                    settings["config"] = NotificationConfig()
                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    self.assertEqual(count(
                        live, m.audit, m.audit.c.action == "JOB_TASK_REMINDER_QUEUED"), 1)

                    panel.get_by_label("Snooze Follow up until").fill("2099-01-05T09:00")
                    panel.get_by_role("button", name="Snooze task").click()
                    expect(panel).to_contain_text("snoozed")
                    expect(reminders).to_have_count(0)
                    check_reminders(page, panel)
                    expect(reminders).to_have_count(0)

                    panel.get_by_label("Task title for Follow up").fill("Send follow up")
                    panel.get_by_label("Due date for Follow up").fill("2026-03-10T10:15")
                    panel.get_by_role("button", name="Save task").click()
                    expect(history(panel, "Send follow up")).to_have_text([
                        re.compile("^created"), re.compile("^snoozed until"),
                        re.compile("^edited")])
                    expect(panel).not_to_contain_text("· snoozed")
                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    expect(reminders).to_contain_text("Send follow up")
                    context.close()

                restarted_socket = bound_browser_socket()
                context, page, origin = open_app(browser, restarted_socket)
                with self.serve(database_url, root, restarted_socket) as live:
                    start_on_jobs(page, origin)
                    # The profile-wide list shows the reminder without opening its job first.
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Dashboard", exact=True).click()
                    everywhere = page.get_by_role("region", name="All task reminders")
                    expect(everywhere).to_contain_text(f"{JOB_TITLE} at Synthetic Task Employer")
                    everywhere.get_by_role("button", name="Open job for Send follow up").click()
                    panel = open_job(page)
                    reminders = panel.get_by_role("list", name="Due reminders for this job")
                    expect(panel).to_contain_text(f"Due 2026-03-10T10:15 ({ZONE})")
                    expect(history(panel, "Send follow up")).to_have_count(3)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    self.assertEqual(count(
                        live, m.audit, m.audit.c.action == "JOB_TASK_REMINDER_QUEUED"), 2)

                    panel.get_by_role(
                        "button", name="Dismiss reminder for Send follow up").click()
                    expect(reminders).to_have_count(0)
                    check_reminders(page, panel)
                    expect(reminders).to_have_count(0)

                    add_task(panel, "Interview prep", "2026-03-11T08:00")
                    expect(panel.locator("li[data-task-id]")).to_have_count(2)
                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    prep = panel.locator("li[data-task-id]").filter(
                        has=page.get_by_label("Task title for Interview prep"))
                    prep.get_by_role("button", name="Complete task").click()
                    expect(prep).to_contain_text("Status: Completed")
                    expect(reminders).to_have_count(0)

                    # The repeated autumn hour is refused until an occurrence is chosen.
                    add_task(panel, "Call back", "2026-11-01T01:30")
                    expect(panel.get_by_role("alert")).to_contain_text("could not be created")
                    panel.get_by_label("New task repeated time choice").select_option("1")
                    panel.get_by_role("button", name="Add task").click()
                    call = panel.locator("li[data-task-id]").filter(
                        has=page.get_by_label("Task title for Call back"))
                    expect(call).to_contain_text(f"Due 2026-11-01T01:30 ({ZONE})")

                    check_reminders(page, panel)
                    expect(reminders.get_by_role("listitem")).to_have_count(1)
                    call.get_by_role("button", name="Cancel task").click()
                    expect(call).to_contain_text("Status: Cancelled")
                    expect(reminders).to_have_count(0)
                    expect(history(panel, "Call back")).to_have_text([
                        re.compile("^created"), re.compile("^cancelled")])

                    page.reload(wait_until="domcontentloaded")
                    panel = open_job(page)
                    prep = panel.locator("li[data-task-id]").filter(
                        has=page.get_by_label("Task title for Interview prep"))
                    expect(prep).to_contain_text("Status: Completed")
                    expect(prep.get_by_role(
                        "list", name="Completion history for Interview prep").get_by_role(
                            "listitem")).to_have_count(1)
                    expect(history(panel, "Interview prep")).to_have_text([
                        re.compile("^created"), re.compile("^completed")])
                    check_reminders(page, panel)
                    expect(panel.get_by_role(
                        "list", name="Due reminders for this job")).to_have_count(0)

                    # A task never prepares or authorizes an application.
                    self.assertEqual(count(live, m.applications), 0)
                    context.close()

                browser.close()
            self.assertEqual(external, [])


if __name__ == "__main__":
    unittest.main()
