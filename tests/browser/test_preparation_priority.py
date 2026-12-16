"""Real API admission, Activity readback, worker completion and browser reload."""
from pathlib import Path
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from tests.integration import test_preparation_priority as priority_fixtures
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
from cli.ui_navigation import navigate_to_tab


@unittest.skipUnless((Path(__file__).resolve().parents[2] / "apps/web/dist/index.html").is_file(),
                     "Build the production frontend before browser acceptance")
class PreparationPriorityBrowserTests(unittest.TestCase):
    def test_priority_is_grounded_profile_scoped_and_survives_worker_and_page_restart(self):
        fixture = priority_fixtures.PreparationPriorityTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.store.assert_workspace_mode("FIXTURE")
        fixture.store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile"})
        low_job = fixture.job("browser-old", age=1000)
        high_job = fixture.job("browser-fresh")
        fixture_profile = fixture.store.profile("fixture")
        other_profile = fixture.store.profile("other")
        # Manual capture initially scores the fixture profile, but fixture.job()
        # then changes synthetic job fields. Refresh through the ordinary worker
        # so these admissions use current, profile-owned match evidence instead
        # of inserting duplicate or fabricated match rows.
        for profile in (fixture_profile, other_profile):
            if profile["id"] == other_profile["id"]:
                self.assertIsNone(fixture.store.job(high_job, profile_id=profile["id"])["match"])
            scoring = fixture.client.post("/matches", json={
                "profile_id": profile["id"], "request_id": f"browser-priority-{profile['id']}"})
            self.assertEqual(scoring.status_code, 202, scoring.text)
            self.assertEqual(execute_operation(scoring.json()["operation_id"])["status"], "COMPLETED")
        for job_id in (low_job, high_job):
            match = fixture.store.job(job_id, profile_id=fixture_profile["id"])["match"]
            self.assertIsNotNone(match)
            self.assertEqual(match["profile_id"], fixture_profile["id"])
            self.assertEqual(match["profile_version"], fixture_profile["version"])
        other_match = fixture.store.job(high_job, profile_id=other_profile["id"])["match"]
        self.assertIsNotNone(other_match)
        self.assertEqual(other_match["profile_id"], other_profile["id"])
        low = fixture.admit(low_job, "old")
        high = fixture.admit(high_job, "fresh")
        fixture.admit(high_job, "other", "other")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(fixture.store, "http://127.0.0.1:8090", fixture.root, operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        external = []
        try:
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Priority test API failed to start")
                time.sleep(.02)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    page.route("**/*", local_only)
                    page.goto(origin)
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload()
                    navigate_to_tab(page, "Activity")
                    panel = page.get_by_role("region", name="Saved operation progress", exact=True)
                    # Setup scoring is durable ordinary work: each profile has one
                    # completed Discovery row, plus its own preparation rows.
                    discovery_cards = panel.get_by_role("article", name="Discovery operation", exact=True)
                    prepare_cards = panel.get_by_role("article", name="Document preparation operation", exact=True)
                    expect(discovery_cards).to_have_count(1)
                    expect(discovery_cards).to_contain_text("Completed")
                    expect(prepare_cards).to_have_count(2)
                    expect(panel.get_by_role("article")).to_have_count(3)
                    # The operation's persisted job ID resolves to this fixture's
                    # actual synthetic job title; do not substitute a guessed label.
                    high_prepare = prepare_cards.filter(has_text="Example Systems Synthetic browser-fresh")
                    low_prepare = prepare_cards.filter(has_text="Example Systems Synthetic browser-old")
                    expect(high_prepare).to_have_count(1)
                    expect(low_prepare).to_have_count(1)
                    expect(high_prepare).to_contain_text("Queued")
                    expect(high_prepare).to_contain_text("Preparation priority: Highest")
                    expect(high_prepare).to_contain_text("Waiting work moves up one tier each hour")
                    expect(low_prepare).to_contain_text("Queued")
                    expect(low_prepare).to_contain_text("Preparation priority: Low")
                    expect(low_prepare).to_contain_text("Waiting work moves up one tier each hour")
                    self.assertEqual(execute_operation(high)["status"], "COMPLETED")
                    page.reload()
                    navigate_to_tab(page, "Activity")
                    expect(discovery_cards).to_have_count(1)
                    expect(prepare_cards).to_have_count(2)
                    expect(panel.get_by_role("article")).to_have_count(3)
                    expect(high_prepare).to_contain_text("Completed")
                    expect(high_prepare).not_to_contain_text("Waiting work moves up one tier each hour")
                    expect(low_prepare).to_contain_text("Queued")
                    expect(low_prepare).to_contain_text("Waiting work moves up one tier each hour")
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    # Other owns exactly one completed Discovery and one queued
                    # preparation for the same synthetic job; no fixture rows leak.
                    expect(panel.get_by_role("article")).to_have_count(2)
                    expect(discovery_cards).to_have_count(1)
                    expect(discovery_cards).to_contain_text("Completed")
                    expect(prepare_cards).to_have_count(1)
                    other_prepare = prepare_cards.filter(has_text="Example Systems Synthetic browser-fresh")
                    expect(other_prepare).to_have_count(1)
                    expect(other_prepare).to_contain_text("Queued")
                    expect(other_prepare).to_contain_text("Preparation priority: Highest")
                    expect(other_prepare).to_contain_text("Waiting work moves up one tier each hour")
                    expect(prepare_cards).not_to_contain_text("Completed")
                    expect(panel).not_to_contain_text("Example Systems Synthetic browser-old")
                    expect(panel).not_to_contain_text("Preparation priority: Low")
                    self.assertEqual(fixture.row(low)["attempt_count"], 0)
                    self.assertEqual(external, [])
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            self.assertFalse(thread.is_alive(), "Priority test API did not stop")
