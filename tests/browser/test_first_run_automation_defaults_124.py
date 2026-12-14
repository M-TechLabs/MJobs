"""Mounted synthetic proof for first-run tailoring default and explicit opt-out."""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from packages.domain.safety import SubmissionContext, evaluate_submission
from services.applications.configuration import configured_submission_policy
from services.discovery.pipeline import discover
from services.documents.history import application_documents
from services.documents.templates import BASE_TEMPLATE
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class FirstRunAutomationDefaults124Tests(unittest.TestCase):
    def test_mounted_prepare_defaults_to_tailoring_and_preserves_explicit_off(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-first-run-124-") as directory:
            root = Path(directory)
            output = root / "output"
            store = Store(f"sqlite:///{(root / 'first-run.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            source = PROFILE["facts"][0]
            approved = dict(source, id="approved-python", kind="skill", text="Python")
            unapproved = dict(source, id="unapproved-private", kind="responsibility",
                              text="UNAPPROVED_PRIVATE_FACT", verified=False,
                              user_approved=False)
            profile = deepcopy(PROFILE)
            profile["facts"] = [approved, unapproved]
            store.save_profile(profile)

            # The ordinary fixture source only creates a synthetic job. It does
            # not enroll or activate any company career source or scheduler.
            with fixture_server() as fixture:
                discover(store, fixture, "fixture")
            job = store.jobs("fixture")[0]
            with store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job["id"]).values(
                    skills=["Python"],
                    description="Responsibilities:\n- Maintain Python platform services.\n",
                ))
            job = store.job(job["id"])
            self.assertIsNotNone(job["match_score"], "The deterministic fixture job must be scored")
            with store.engine.connect() as connection:
                self.assertEqual(connection.execute(
                    m.company_sources.select().with_only_columns(m.company_sources.c.id)
                ).all(), [])
            self.assertTrue(store.profile("fixture")["preferences"]["company_discovery"]
                            ["company_discovery_enabled"])

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", output,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("First-run policy API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(accept_downloads=True)

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_label("Active profile", exact=True).select_option("fixture")

                    settings = page.request.get(origin + "/settings")
                    self.assertEqual(settings.status, 200)
                    self.assertIs(settings.json()["external_submission_enabled"], False)
                    submission_policy = configured_submission_policy({})
                    self.assertEqual((submission_policy.hourly_limit,
                                      submission_policy.daily_limit,
                                      submission_policy.company_limit), (3, 10, 1))
                    evaluated = datetime.now(UTC)
                    denied = evaluate_submission(SubmissionContext(
                        target="EXTERNAL", state="READY_TO_SUBMIT", user_enabled=True,
                        actual_user_intended_job=True, job_id="synthetic-job",
                        intent_receipt_id="synthetic-intent", intent_job_id="synthetic-job",
                        intent_granted_at=evaluated - timedelta(seconds=1),
                        intent_expires_at=evaluated + timedelta(minutes=1),
                        evaluated_at=evaluated, match_score=100, confidence=100,
                        quality_approved=True, facts_verified=True, source_allowed=True,
                        sensitive_answers_approved=True,
                        hourly_count=submission_policy.hourly_limit,
                        daily_count=submission_policy.daily_limit,
                        company_count=submission_policy.company_limit,
                    ), submission_policy)
                    self.assertFalse(denied.allowed)
                    self.assertCountEqual(denied.reasons, (
                        "EXTERNAL_SUBMISSION_DISABLED", "HOURLY_LIMIT_REACHED",
                        "DAILY_LIMIT_REACHED", "COMPANY_LIMIT_REACHED",
                    ))

                    navigate_to_tab(page, "Profile")
                    expect(page.get_by_label("Enable company discovery", exact=False)).to_be_checked()

                    navigate_to_tab(page, "Jobs")
                    card = page.locator(".job-grid .job-list .job-card").first
                    expect(card).to_be_visible()
                    expect(card).to_contain_text("Match Score")
                    self.assertNotIn("Unscored", card.inner_text())
                    card.click()

                    tailoring = page.get_by_label("Order approved skills for this job", exact=True)
                    expect(tailoring).to_be_checked()
                    page.get_by_role("button", name="Preview keyword alignment", exact=True).click()
                    preview = page.get_by_role("region", name="Resume keyword alignment preview", exact=True)
                    expect(preview).to_be_visible()
                    prepare = page.get_by_role("button", name="Prepare Application", exact=True)
                    expect(prepare).to_be_enabled()

                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/applications"
                            and response.request.method == "POST") as first_request:
                        prepare.click()
                    first_response = first_request.value
                    self.assertEqual(first_response.status, 202, first_response.text())
                    first_payload = first_response.request.post_data_json
                    self.assertIs(first_payload["tailor_resume"], True)
                    operation_id = first_response.json()["operation_id"]
                    with patch.dict("os.environ", {
                        "MJOBS_DATABASE_URL": store.url,
                        "MJOBS_OUTPUT_DIR": str(output),
                        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                    }):
                        self.assertEqual(execute_operation(operation_id)["status"], "COMPLETED")

                    application_id = first_response.json()["application_id"]
                    documents = application_documents(store, application_id, output)
                    resume = next(row for row in documents if row["kind"] == "resume")
                    letter = next(row for row in documents if row["kind"] == "cover-letter")
                    self.assertNotEqual(resume["template"], BASE_TEMPLATE)
                    resume_text = (output / application_id / resume["files"]["txt"]).read_text(
                        encoding="utf-8")
                    letter_text = (output / application_id / letter["files"]["txt"]).read_text(
                        encoding="utf-8")
                    self.assertIn("Python", resume_text)
                    self.assertIn("Python", letter_text)
                    self.assertNotIn("UNAPPROVED_PRIVATE_FACT", resume_text + letter_text)
                    self.assertEqual(store.application(application_id)["state"], "PREPARED")

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Applications")
                    pipeline = page.get_by_role("region", name="Application pipeline", exact=True)
                    application_card = pipeline.get_by_role(
                        "button", name=f"{job['company']} {job['title']}", exact=True)
                    application_card.click()
                    expect(page.get_by_role("region", name="resume version 1", exact=True)).to_be_visible()
                    expect(page.get_by_role(
                        "region", name="Review cover letter for existing application", exact=True
                    )).to_be_visible()

                    # A direct UI opt-out remains explicit on the ordinary
                    # prepare request after the first default-on generation.
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Jobs")
                    page.locator(".job-grid .job-list .job-card").first.click()
                    tailoring = page.get_by_label("Order approved skills for this job", exact=True)
                    tailoring.uncheck()
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/applications"
                            and response.request.method == "POST") as opt_out:
                        page.get_by_role("button", name="Prepare Application", exact=True).click()
                    self.assertEqual(opt_out.value.status, 202, opt_out.value.text())
                    self.assertIs(opt_out.value.request.post_data_json["tailor_resume"], False)
                    with patch.dict("os.environ", {
                        "MJOBS_DATABASE_URL": store.url,
                        "MJOBS_OUTPUT_DIR": str(output),
                        "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                    }):
                        self.assertEqual(execute_operation(
                            opt_out.value.json()["operation_id"])["status"], "COMPLETED")
                    latest_resume = max(
                        (row for row in application_documents(store, application_id, output)
                         if row["kind"] == "resume"),
                        key=lambda row: row["version"],
                    )
                    self.assertEqual(latest_resume["template"], BASE_TEMPLATE)

                    # No user action in this fixture submits an application;
                    # the deployment policy stays OFF and network is loopback-only.
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "First-run fixture server must stop")


if __name__ == "__main__":
    unittest.main()
