"""Headless browser acceptance for the resume outcome recording control."""

from contextlib import ExitStack
from pathlib import Path
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import func, select, update

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.resume_outcomes import bindings, events, revisions
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ResumeOutcomeRecorderBrowserTests(unittest.TestCase):
    def test_recorder_captures_applied_date_and_corrects_retracts_reports(self):
        unexpected_requests = []
        page_errors = []
        outcome_requests = []
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-resume-outcome-recorder-browser-"))
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'outcomes.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile",
                                "email": "other@example.test"})
            with fixture_server() as fixture_origin:
                discover(store, fixture_origin, "fixture")
                job = next(row for row in store.jobs("fixture")
                           if row["requisition"] == "B")
                job_title = store.job(job["id"])["title"]
                application_id = prepare(store, job["id"], "fixture", root / "outputs")
            with store.engine.begin() as connection:
                connection.execute(update(m.applications).where(
                    m.applications.c.id == application_id).values(target="REAL"))
            with store.engine.connect() as connection:
                resume = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == application_id,
                    m.documents.c.kind == "resume",
                )).mappings().one()
            initial_state = store.application(application_id)["state"]

            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=run_owned_browser_server,
                                      args=(server,), kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                sock.close()
                if thread.is_alive():
                    self.fail("Isolated resume outcome recorder API server did not stop")

            cleanup.callback(stop_server)
            base_path = f"/profiles/fixture/applications/{application_id}/resume-outcomes"

            def local_synthetic_api_only(route):
                request = route.request
                parsed = urlsplit(request.url)
                if parsed.scheme != "http" or parsed.netloc != urlsplit(origin).netloc:
                    unexpected_requests.append((request.method, parsed.netloc, parsed.path))
                    route.abort()
                    return
                if parsed.path == base_path or parsed.path.startswith(base_path + "/"):
                    outcome_requests.append((request.method, parsed.path))
                route.continue_()

            env = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            }
            with patch.dict(os.environ, env):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated resume outcome recorder API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    browser_cleanup.callback(browser.close)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    browser_cleanup.callback(context.close)
                    context.route("**/*", local_synthetic_api_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: page_errors.append(str(error)))

                    def open_recorder(target_page):
                        target_page.get_by_label("Active profile", exact=True).select_option("fixture")
                        main_nav = target_page.get_by_role("navigation", name="Main navigation")
                        main_nav.get_by_role("button").filter(has_text="Applications").click()
                        pipeline = target_page.get_by_role("region", name="Application pipeline")
                        not_tracked = pipeline.get_by_role("region", name="Not tracked", exact=True)
                        card = not_tracked.get_by_role("button", name=job_title, exact=False)
                        expect(card).to_be_visible()
                        card.click()
                        panel = target_page.get_by_role(
                            "region", name="Resume used and outcomes", exact=True)
                        expect(panel).to_be_visible()
                        panel.get_by_role(
                            "button", name="Show resume and outcome reports", exact=True).click()
                        expect(panel.get_by_role("checkbox").or_(
                            panel.get_by_role("button", name="Retract resume report", exact=True)
                        )).to_be_visible()
                        return panel

                    page.goto(origin, wait_until="domcontentloaded")
                    panel = open_recorder(page)
                    panel.get_by_label("Resume you used").select_option(resume["id"])
                    panel.get_by_label("Date you applied or used this resume").fill("2026-11-01")
                    panel.get_by_role("checkbox").check()
                    panel.get_by_role("button", name="Save resume report", exact=True).click()
                    expect(panel).to_contain_text(
                        f"You reported using resume revision {resume['version']}.")
                    expect(panel).to_contain_text("Applied on 2026-11-01.")

                    record = context.request.get(origin + base_path).json()
                    self.assertEqual(record["binding"]["document_id"], resume["id"])
                    self.assertEqual(record["binding"]["applied_on"], "2026-11-01")
                    initial_reported_at = record["binding"]["reported_at"]
                    self.assertRegex(initial_reported_at,
                                     r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00$")
                    self.assertNotIn("request_id", str(record))

                    # Record an outcome through the recording control.
                    panel.get_by_label("What happened").select_option("INTERVIEW")
                    panel.get_by_label("When it happened").fill("2026-11-02T10:00")
                    panel.get_by_role("button", name="Save outcome report", exact=True).click()
                    expect(panel.get_by_role("list", name="Reported outcomes")).to_contain_text(
                        "Interview")

                    # Correct the applied date through the recording control.
                    panel.get_by_role(
                        "button", name="Correct resume report", exact=True).click()
                    panel.get_by_label("Date you applied or used this resume").fill("2026-11-03")
                    panel.get_by_role(
                        "button", name="Save corrected resume report", exact=True).click()
                    expect(panel).to_contain_text("Applied on 2026-11-03.")
                    expect(panel).to_contain_text("Resume report corrected.")
                    record = context.request.get(origin + base_path).json()
                    self.assertEqual(record["binding"]["applied_on"], "2026-11-03")
                    # Correcting the applied date does not rewrite the time of the original report.
                    self.assertEqual(record["binding"]["reported_at"], initial_reported_at)
                    event_id = record["events"][0]["event_id"]

                    # The analytics window follows the applied date, not when the row was saved.
                    old_window = context.request.get(
                        origin + "/profiles/fixture/resume-outcomes",
                        params={"since": "2026-11-01T00:00:00Z",
                                "until": "2026-11-01T23:59:59.999999Z"}).json()
                    self.assertEqual(old_window["sample_size"], 0)
                    new_window = context.request.get(
                        origin + "/profiles/fixture/resume-outcomes",
                        params={"since": "2026-11-03T00:00:00Z",
                                "until": "2026-11-03T23:59:59.999999Z"}).json()
                    self.assertEqual(new_window["sample_size"], 1)

                    # Correct the reported outcome, then retract it.
                    panel.get_by_role("button", name="Correct outcome", exact=True).click()
                    panel.get_by_label("Corrected outcome").select_option("OFFER")
                    panel.get_by_label("Corrected observation time").fill("2026-11-03T12:30")
                    panel.get_by_role(
                        "button", name="Save corrected outcome", exact=True).click()
                    expect(panel.get_by_role("list", name="Reported outcomes")).to_contain_text(
                        "Offer")
                    expect(panel).to_contain_text("Outcome report corrected.")
                    corrected_record = context.request.get(origin + base_path).json()
                    self.assertEqual(corrected_record["events"][0]["event_id"], event_id)
                    self.assertEqual(corrected_record["events"][0]["kind"], "OFFER")
                    self.assertNotEqual(corrected_record["events"][0]["observed_at"],
                                        "2026-11-02T10:00:00.000000+00:00")

                    panel.get_by_role("button", name="Retract outcome", exact=True).click()
                    panel.get_by_role(
                        "button", name="Confirm retract outcome", exact=True).click()
                    expect(panel).to_contain_text("No outcomes reported yet.")
                    expect(panel).to_contain_text("Outcome report retracted.")
                    self.assertEqual(
                        context.request.get(origin + base_path).json()["events"], [])

                    # Record another outcome, then retract the whole resume report.
                    panel.get_by_label("What happened").select_option("RESPONSE")
                    panel.get_by_label("When it happened").fill("2026-11-04T09:00")
                    panel.get_by_role("button", name="Save outcome report", exact=True).click()
                    expect(panel.get_by_role("list", name="Reported outcomes")).to_contain_text(
                        "Employer responded")
                    panel.get_by_role("button", name="Retract resume report", exact=True).click()
                    expect(panel).to_contain_text("also removes its reported outcomes")
                    panel.get_by_role(
                        "button", name="Confirm retract resume report", exact=True).click()
                    expect(panel).to_contain_text("Resume report retracted.")
                    expect(panel).to_contain_text("Choose a revision")
                    cleared = context.request.get(origin + base_path).json()
                    self.assertIsNone(cleared["binding"])
                    self.assertEqual(cleared["events"], [])

                    # A fresh report can still be recorded after a retraction.
                    panel.get_by_label("Resume you used").select_option(resume["id"])
                    panel.get_by_label("Date you applied or used this resume").fill("2026-11-05")
                    panel.get_by_role("checkbox").check()
                    panel.get_by_role("button", name="Save resume report", exact=True).click()
                    expect(panel).to_contain_text("Applied on 2026-11-05.")
                    recreated = context.request.get(origin + base_path).json()
                    self.assertEqual(recreated["binding"]["applied_on"], "2026-11-05")

                    # A user ahead of UTC can save their local today without a false future error.
                    ahead = browser.new_context(
                        viewport={"width": 1365, "height": 1000},
                        timezone_id="Pacific/Kiritimati")
                    try:
                        ahead.route("**/*", local_synthetic_api_only)
                        ahead_page = ahead.new_page()
                        ahead_page.set_default_timeout(10000)
                        ahead_page.goto(origin, wait_until="domcontentloaded")
                        ahead_panel = open_recorder(ahead_page)
                        ahead_panel.get_by_role(
                            "button", name="Retract resume report", exact=True).click()
                        ahead_panel.get_by_role(
                            "button", name="Confirm retract resume report", exact=True).click()
                        expect(ahead_panel).to_contain_text("Choose a revision")
                        local_today = ahead_page.evaluate("""() => {
                          const d = new Date();
                          const p = n => String(n).padStart(2, '0');
                          return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
                        }""")
                        ahead_panel.get_by_label("Resume you used").select_option(resume["id"])
                        ahead_panel.get_by_label(
                            "Date you applied or used this resume").fill(local_today)
                        ahead_panel.get_by_role("checkbox").check()
                        ahead_panel.get_by_role(
                            "button", name="Save resume report", exact=True).click()
                        expect(ahead_panel).to_contain_text(f"Applied on {local_today}.")
                        ahead_record = ahead.request.get(origin + base_path).json()
                        self.assertEqual(ahead_record["binding"]["applied_on"], local_today)
                    finally:
                        ahead.close()

                    # The mounted Analytics view shows the distinct variant label.
                    page.get_by_role("button", name="Analytics", exact=True).click()
                    analytics = page.get_by_role(
                        "region", name="Resume version outcome analytics", exact=True)
                    analytics.get_by_label("Outcome window start").fill(local_today)
                    analytics.get_by_label("Outcome window end").fill(local_today)
                    analytics.get_by_role("button", name="Apply dates", exact=True).click()
                    expect(analytics).to_contain_text("1 application in this sample.")
                    version_row = analytics.get_by_role("table").get_by_role("row").filter(
                        has_text="Resume variant")
                    expect(version_row).to_be_visible()
                    expect(version_row).to_contain_text("Resume variant")

                    self.assertEqual(store.application(application_id)["state"], initial_state)
                    self.assertFalse(context.request.get(origin + "/health").json()[
                        "external_submission_enabled"])
                    with store.engine.connect() as connection:
                        self.assertEqual(connection.execute(select(func.count()).select_from(
                            bindings)).scalar_one(), 1)
                        self.assertIsNone(connection.execute(select(
                            bindings.c.retracted_at)).scalar_one())
                        event_tombstones = connection.execute(select(
                            events.c.retracted_at)).scalars().all()
                        self.assertEqual(len(event_tombstones), 2)
                        self.assertTrue(all(stamp is not None for stamp in event_tombstones))
                        self.assertGreaterEqual(connection.execute(select(func.count()).select_from(
                            revisions)).scalar_one(), 2)
                    self.assertEqual(outcome_requests.count(
                        ("DELETE", base_path + "/binding")), 2)
                    self.assertIn(
                        ("PATCH", base_path + "/binding"), outcome_requests)
                    self.assertIn(
                        ("PATCH", base_path + f"/events/{event_id}"), outcome_requests)
                    self.assertIn(
                        ("DELETE", base_path + f"/events/{event_id}"), outcome_requests)
                    self.assertEqual(page_errors, [])
                    self.assertEqual(unexpected_requests, [])


if __name__ == "__main__":
    unittest.main()
