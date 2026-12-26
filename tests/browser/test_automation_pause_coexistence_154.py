"""Mounted cross-scope regression for the two independent pause controls (Refs #154)."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.sources import upsert_company_job_source
from services.discovery import scheduler
from services.discovery.pause import COMPANY_PAUSED_CODE
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from services.tracking.job_tasks import create_job_task
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations
from workers.operations import claim


@unittest.skipUnless((Path(__file__).resolve().parents[2] / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AutomationPauseCoexistence154Tests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mjobs-pauses-154-")))
        self.store = store = Store(f"sqlite:///{(root / 'preview.db').as_posix()}")
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile = deepcopy(PROFILE)
        profile.setdefault("preferences", {})["automation_switches"] = {
            "document_generation_enabled": False,
        }
        store.save_profile(profile)
        self.company = identity("public-company-origin", "https://employer.example")
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=self.company, name="Synthetic Monitor", domain=""))
        source = upsert_company_job_source(
            store, company_id=self.company, provider="json_feed", tenant_identifier=self.company,
            career_url="https://employer.example/careers", feed_url="https://employer.example/jobs.json",
            collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
            discovered_automatically=True, profile_id="fixture",
        )
        configure_monitoring(store, source["id"], source_version(source), 0, 3600)
        self.company_source = source["id"]
        self.board = configure_source(store, "synthetic-independent-board", jitter_seconds=0)
        save_search_profile(store, {
            "id": "preview-search", "profile_id": "fixture", "name": "Independent search",
            "enabled": True, "include_titles": ["Analyst"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.board],
        })

        app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                         redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")
        sock = self.enterContext(bound_browser_socket())
        self.origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=run_owned_browser_server, args=(server,),
                                  kwargs={"sockets": [sock]}, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Loopback API did not start")
            time.sleep(0.02)

    def test_company_pause_survives_profile_pause_manual_capture_reminder_and_resume(self):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        context = browser.new_context(service_workers="block")
        self.addCleanup(context.close)
        external = []

        def loopback_only(route):
            url = urlsplit(route.request.url)
            if f"{url.scheme}://{url.netloc}" != self.origin:
                external.append(url.netloc)
                route.abort()
            else:
                route.continue_()

        context.route("**/*", loopback_only)
        page = context.new_page()
        page.set_default_timeout(8000)

        def read(path):
            response = context.request.get(self.origin + path, max_redirects=0)
            self.assertEqual(response.status, 200, response.text())
            return response.json()

        def tab(name):
            page.get_by_role("button", name=name, exact=True).click()

        def tick():
            # Only the Redis health heartbeat is replaced. Both schedulers use the live DB.
            with patch.object(scheduler, "publish_scheduler_heartbeat"):
                return scheduler.scheduler_tick(
                    self.store, object(), at=datetime(2026, 10, 1, 17, tzinfo=timezone.utc))

        switches = "/profiles/fixture/automation-switches"
        company = f"/profiles/fixture/companies/{self.company}/pause"
        before = read(switches)
        self.assertFalse(before["switches"]["document_generation_enabled"])
        self.assertTrue(before["switches"]["discovery_enabled"])
        page.goto(self.origin, wait_until="domcontentloaded")
        page.locator("#active-profile").select_option("fixture")
        tab("Automation")
        automation = page.get_by_role("region", name="Automation overview")
        pause = automation.get_by_role("checkbox", name="Pause all automation", exact=True)
        resume_company = automation.get_by_role("button", name="Resume all automation for Synthetic Monitor")
        save = automation.get_by_role("button", name="Save automation switches")
        expect(pause).to_be_visible()
        expect(pause).not_to_be_checked()
        expect(automation).to_contain_text("In-app due-date reminders will still appear.")
        automation.get_by_role("button", name="Pause all automation for Synthetic Monitor").click()
        expect(resume_company).to_be_enabled()
        paused_company = read(company)
        self.assertTrue(paused_company["paused"])
        self.assertEqual(read(switches), before)

        pause.check()
        save.click()
        expect(automation).to_contain_text("Automation switches saved and reloaded.")
        self.assertEqual(read(switches)["switches"], {**before["switches"], "paused": True})
        self.assertEqual(read(company), paused_company)
        expect(automation).to_contain_text("External submission OFF")
        expect(automation).to_contain_text("manual review")
        self.assertFalse(read("/settings")["external_submission_enabled"])

        # This API writes a current profile match directly. No worker or provider is needed.
        captured = context.request.post(self.origin + "/jobs/manual", data={
            "request_id": "manual-preview", "profile_id": "fixture", "title": "Deadline Analyst",
            "company": "Review Example", "description": "Review synthetic service reports.",
            "reference_url": "https://manual.example/deadline",
        }, max_redirects=0)
        self.assertEqual(captured.status, 201, captured.text())
        job_id = captured.json()["job"]["id"]
        task = create_job_task(self.store, "fixture", job_id, "Check analyst deadline",
                               "2026-10-01T16:55", "UTC", "combined-reminder")
        self.assertEqual(read("/profiles/fixture/task-reminders"), [])
        paused = tick()
        self.assertEqual(paused["scheduled"], [])
        self.assertEqual(self.store.count(m.operations.name), 0)
        self.assertEqual([r["task_id"] for r in read("/profiles/fixture/task-reminders")], [task["id"]])
        tab("Dashboard")
        reminders = page.get_by_role("list", name="Due reminders for this profile")
        expect(reminders.get_by_role("listitem")).to_have_count(1)
        reminders.get_by_role("button", name="Open job for Check analyst deadline").click()
        expect(page.locator(".job-detail")).to_contain_text("Review synthetic service reports.")
        self.assertEqual(self.store.count(m.operations.name), 0)

        # The mounted capture flow additionally requests a separate profile rescore.
        # Verify that any such manual follow-up stays off the dispatch and claim paths.
        page.get_by_role("button", name="Capture a job", exact=True).first.click()
        capture = page.get_by_role("form", name="Manual job capture")
        capture.get_by_label("Job title", exact=True).fill("Synthetic Analyst")
        capture.get_by_label("Company", exact=True).fill("Manual Review Example")
        capture.get_by_label("Job description", exact=True).fill("Review synthetic service reports.")
        capture.get_by_label("Job reference URL", exact=True).fill("https://manual.example/analyst")
        with (page.expect_response(lambda r: r.url == self.origin + "/matches") as refresh,
              page.expect_response(lambda r: r.url == self.origin + "/jobs/manual"
                                  and r.request.method == "POST") as response):
            capture.get_by_role("button", name="Save captured job", exact=True).click()
        self.assertEqual(response.value.status, 201, response.value.text())
        self.assertEqual(refresh.value.status, 202, refresh.value.text())
        followup = refresh.value.json()["operation_id"]
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations)).mappings().one()
            self.assertEqual((row["id"], row["kind"], row["state"]), (followup, "DISCOVER", "QUEUED"))
            self.assertTrue(row["params"]["rescore_only"])
            self.assertEqual(_pending_operations(connection), [])
        self.assertIsNone(claim(self.store, followup))
        page.reload(wait_until="domcontentloaded")
        page.locator("#active-profile").select_option("fixture")
        tab("Automation")
        expect(pause).to_be_checked()
        expect(resume_company).to_be_enabled()
        pause.uncheck()
        save.click()
        expect(automation).to_contain_text("Automation switches saved and reloaded.")
        expect(resume_company).to_be_enabled()
        self.assertEqual(read(switches), before)
        self.assertEqual(read(company), paused_company)
        resumed = tick()
        self.assertEqual([row["source_id"] for row in resumed["scheduled"]], [self.board])
        self.assertIn({"source_id": self.company_source, "company_id": self.company,
                       "reason": COMPANY_PAUSED_CODE}, resumed["company_sources"]["skipped"])
        with self.store.engine.connect() as connection:
            self.assertEqual({r["id"] for r in _pending_operations(connection)},
                             {followup, resumed["scheduled"][0]["operation_id"]})
        self.assertFalse(read("/settings")["external_submission_enabled"])
        self.assertEqual(external, [])
