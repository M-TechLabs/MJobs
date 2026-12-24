"""A local browser can save, dismiss, annotate, and reload a job safely."""
from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab


class JobTrackingBrowserTests(unittest.TestCase):
    def test_save_hide_notes_and_history_survive_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-tracking-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'trial.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Synthetic Applicant",
                                "email": "other@example.invalid", "answers": [], "facts": [
                                    {"id": "other-private-fact", "kind": "experience",
                                     "text": "Other profile confidential fact", "source": "synthetic",
                                     "confidence": 100, "verified": True, "user_approved": True}
                                ]})
            captured = capture_manual_job(store, {
                "request_id": "synthetic-tracking-role",
                "title": "Systems Administrator",
                "company": "Example Infrastructure",
                "description": "Required skills: Python and SQL. Build and support data systems.",
                "location": "Tulsa, OK",
                "remote_type": "UNKNOWN",
                "reference_url": "https://jobs.example.invalid/role/42",
                "application_url": "https://apply.example.invalid/role/42",
                "source_details": {"synthetic": True},
            })
            recalculate(store, "fixture")
            job_id = captured["job"]["id"]
            with store.engine.begin() as connection:
                upsert(connection, m.routes, {
                    "id": "synthetic-distinct-route", "job_id": job_id,
                    "company_id": captured["job"]["company_id"], "provider": "job-board",
                    "tenant": "synthetic-board", "requisition": "SYNTHETIC-ROLE-ALT",
                    "url": "https://board.example.invalid/roles/42/apply",
                })
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated tracking API did not start")
                    time.sleep(0.02)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    lost_note_response = {"pending": True}
                    application_requests = []

                    def queue_distinct_route_preparation(route):
                        if route.request.method != "POST":
                            route.continue_()
                            return
                        application_requests.append(json.loads(route.request.post_data or "{}"))
                        route.fulfill(status=202, content_type="application/json",
                                      body=json.dumps({"operation_id": "synthetic-job-prepare"}))

                    def complete_distinct_route_preparation(route):
                        route.fulfill(status=200, content_type="application/json",
                                      body=json.dumps({"id": "synthetic-job-prepare",
                                                       "state": "COMPLETED", "error": None}))

                    page.route("**/applications", queue_distinct_route_preparation)
                    page.route("**/operations/synthetic-job-prepare",
                               complete_distinct_route_preparation)

                    def drop_first_note_response(route):
                        response = route.fetch()
                        if lost_note_response["pending"]:
                            lost_note_response["pending"] = False
                            route.abort()
                        else:
                            route.fulfill(response=response)

                    page.route("**/tracking/notes", drop_first_note_response)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_text("External submission OFF", exact=True)).to_be_visible()
                    card = page.locator(".job-card").filter(has_text="Systems Administrator")
                    expect(card).to_be_visible()
                    score = card.locator(".score").inner_text()
                    self.assertGreaterEqual(float(score.split("/100", 1)[0]), 75)
                    self.assertRegex(score, r"(Strong|Excellent|Exceptional)")
                    card.click()
                    detail = page.locator(".job-detail")
                    expect(detail.get_by_role("region", name="Job tracking")).to_contain_text("ACTIVE")
                    # This fixture exercises route preparation without tailored documents.
                    tailoring = detail.get_by_role("checkbox", name="Order approved skills for this job")
                    expect(tailoring).to_be_checked()
                    tailoring.uncheck()
                    distinct_apply = page.get_by_role(
                        "button", name="Apply via Distinct Routes (2)", exact=True)
                    expect(distinct_apply).to_be_enabled()
                    distinct_apply.click()
                    expect(page.get_by_text("Completed. Your workspace has been updated.",
                                            exact=True)).to_be_visible()
                    self.assertEqual(len(application_requests), 1)
                    self.assertEqual(application_requests[0]["route_mode"], "ALL_DISTINCT")
                    self.assertEqual(application_requests[0]["job_id"], job_id)
                    self.assertEqual(external, [])
                    detail.get_by_role("button", name="Save job", exact=True).click()
                    expect(detail.get_by_text("Current status:")).to_contain_text("SAVED")

                    # Prove the saved disposition itself survives reload before any
                    # later Hide action can replace the current status.
                    page.reload(wait_until="domcontentloaded")
                    card = page.locator(".job-card").filter(has_text="Systems Administrator")
                    expect(card).to_be_visible()
                    score = card.locator(".score").inner_text()
                    self.assertGreaterEqual(float(score.split("/100", 1)[0]), 75)
                    self.assertRegex(score, r"(Strong|Excellent|Exceptional)")
                    card.click()
                    detail = page.locator(".job-detail")
                    expect(detail.get_by_text("Current status:")).to_contain_text("SAVED")
                    saved_history = detail.get_by_role("list", name="Job tracking history")
                    expect(saved_history.get_by_role("listitem").filter(has_text="SAVED")).to_have_count(1)

                    page.get_by_label("Job note", exact=True).fill("Ask about the on-call rotation.")
                    page.get_by_role("button", name="Add note", exact=True).click()
                    expect(detail.get_by_role("list", name="Job tracking history").get_by_text(
                        "Ask about the on-call rotation.", exact=True)).to_have_count(0)
                    page.get_by_role("button", name="Add note", exact=True).click()
                    expect(detail).to_contain_text("Ask about the on-call rotation.")
                    expect(detail.get_by_role("list", name="Job tracking history").get_by_text(
                        "Ask about the on-call rotation.", exact=True)).to_have_count(1)
                    detail.get_by_role("button", name="Hide job", exact=True).click()
                    expect(detail.get_by_text("Current status:")).to_contain_text("HIDDEN")
                    expect(page.locator(".job-card").filter(has_text="Systems Administrator")).to_have_count(0)

                    page.reload(wait_until="domcontentloaded")
                    expect(page.locator(".job-card").filter(has_text="Systems Administrator")).to_have_count(0)
                    page.get_by_label("Show hidden and not interested", exact=True).check()
                    card = page.locator(".job-card").filter(has_text="Systems Administrator")
                    expect(card).to_be_visible()
                    card.click()
                    detail = page.locator(".job-detail")
                    expect(detail).to_contain_text("Current status:")
                    expect(detail).to_contain_text("HIDDEN")
                    expect(detail).to_contain_text("Ask about the on-call rotation.")
                    expect(detail.get_by_role("list", name="Job tracking history")).to_contain_text("SAVED")
                    expect(detail.get_by_role("list", name="Job tracking history")).to_contain_text("HIDDEN")
                    detail.get_by_role("button", name="Restore hidden job", exact=True).click()
                    expect(detail.get_by_text("Current status:")).to_contain_text("ACTIVE")
                    detail.get_by_role("button", name="Not interested", exact=True).click()
                    expect(detail.get_by_text("Current status:")).to_contain_text("NOT_INTERESTED")
                    page.get_by_label("Show hidden and not interested", exact=True).uncheck()
                    expect(page.locator(".job-card").filter(has_text="Systems Administrator")).to_have_count(0)
                    page.get_by_label("Show hidden and not interested", exact=True).check()
                    card = page.locator(".job-card").filter(has_text="Systems Administrator")
                    expect(card).to_be_visible()
                    card.click()
                    detail = page.locator(".job-detail")
                    expect(detail.get_by_text("Current status:")).to_contain_text("NOT_INTERESTED")
                    detail.get_by_role("button", name="Clear not interested", exact=True).click()
                    expect(detail.get_by_text("Current status:")).to_contain_text("ACTIVE")
                    page.get_by_label("Job note", exact=True).fill("Unsaved private draft on first profile.")
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(page.locator(".job-detail")).not_to_contain_text(
                        "Unsaved private draft on first profile.")
                    card = page.locator(".job-card").filter(has_text="Systems Administrator")
                    expect(card).to_be_visible()
                    card.click()
                    detail = page.locator(".job-detail")
                    expect(detail.get_by_text("Current status:")).to_contain_text("ACTIVE")
                    expect(page.get_by_label("Job note", exact=True)).to_have_value("")
                    expect(detail.get_by_role("list", name="Job tracking history").get_by_text(
                        "Ask about the on-call rotation.", exact=True)).to_have_count(0)

                    navigate_to_tab(page, "Profile")
                    expect(page.get_by_label("Fact text").first).to_have_value(
                        "Other profile confidential fact")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    page.get_by_label("Search name", exact=True).fill("Other profile private search")
                    page.get_by_label("Include titles", exact=True).fill("OtherProfilePrivateTitle")
                    remote_preference = page.locator("label").filter(
                        has_text="Remote preference").locator("select")
                    employment_type = page.locator("label").filter(
                        has_text="Employment type").locator("select")
                    remote_preference.select_option("REQUIRED")
                    employment_type.select_option("CONTRACT")
                    stalled_profile_reads = []
                    page.route(f"{origin}/profiles/fixture",
                               lambda route: stalled_profile_reads.append(route))
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    expect(page.get_by_label("Search name", exact=True)).to_have_value("")
                    expect(page.get_by_label("Include titles", exact=True)).to_have_value("")
                    expect(remote_preference).to_have_value("ANY")
                    expect(employment_type).to_have_value("FULL_TIME")
                    self.assertEqual(len(stalled_profile_reads), 1)
                    navigate_to_tab(page, "Profile")
                    expect(page.get_by_label("Fact text", exact=True)).to_have_count(0)
                    expect(page.get_by_label("Answer text", exact=True)).to_have_count(0)
                    stalled_profile_reads.pop().continue_()
                    expect(page.get_by_label("Fact text").first).to_have_value("Python")
                    first_answer = page.locator("fieldset.fact").filter(
                        has_text="Answer 1").get_by_label("Answer text")
                    expect(first_answer).to_have_value("United States")
                    self.assertEqual(external, [])
                    self.assertEqual(store.count("applications"), 0)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
