"""Built UI -> scoped API -> durable outbox -> real Chromium mock worker acceptance."""
from pathlib import Path
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import sync_playwright, expect
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import record_approvals

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before connected acceptance")
class MockRunBrowserHarness(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="mjobs-run-controls-"))
        self.root = Path(directory)
        self.fixture = self.enterContext(fixture_server())
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate(); self.store.bind_workspace_mode("FIXTURE"); self.store.save_profile(dict(PROFILE)); record_approvals(self.store, "fixture")
        self.seed_workflow()
        app = create_app(self.store, self.fixture, self.root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        self.socket = bound_browser_socket()
        self.origin = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        self.thread = threading.Thread(target=run_owned_browser_server, args=(self.server,), kwargs={"sockets":[self.socket]}, daemon=True)
        self.thread.start(); self.addCleanup(self.stop_server)
        deadline = time.monotonic()+10
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic()>deadline:
                self.fail("Isolated run-controls API did not start")
            time.sleep(0.02)
        self.playwright = self.enterContext(sync_playwright())
        self.external = []
        self.posts = []
        self.addCleanup(self.close_browser_ui)
        self.open_browser_ui()
        self.open_initial_view()

    def open_browser_ui(self):
        # Reopening reuses the one Playwright handle owned by setUp and restores any in-memory
        # browser-local state captured by close_browser_ui(preserve_state=True).
        browser = self.playwright.chromium.launch(headless=True)
        self.browser = browser
        state = getattr(self, "_preserved_storage_state", None)
        self._preserved_storage_state = None
        options = {"storage_state": state} if state is not None else {}
        self.context = browser.new_context(**options)
        self.context.route("**/*", self._local_only)
        self.page = self.context.new_page(); self.page.set_default_timeout(12000)
        self.page.on("request", self._track_mock_run)
        self.page.goto(self.origin, wait_until="domcontentloaded")
        self.page.evaluate("localStorage.setItem('mjobs-profile','fixture')")

    def close_browser_ui(self, preserve_state=False):
        # Idempotent: closes only a still-connected browser and therefore only the current pair.
        browser = getattr(self, "browser", None)
        if browser is None or not browser.is_connected():
            return
        if preserve_state:
            self._preserved_storage_state = self.context.storage_state()
        browser.close()

    def _local_only(self, route):
        if urlsplit(route.request.url).netloc != urlsplit(self.origin).netloc:
            self.external.append(route.request.url); route.abort()
        else:
            route.continue_()

    def _track_mock_run(self, request):
        if request.method == "POST" and urlsplit(request.url).path.endswith("/mock-run"):
            self.posts.append(request.post_data_json)

    def seed_workflow(self):
        discover(self.store, self.fixture, "fixture")
        self.job = self.store.jobs("fixture")[0]
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)

    def open_initial_view(self):
        self.open_application()

    def stop_server(self):
        self.server.should_exit=True; self.thread.join(timeout=10); self.socket.close()
        self.assertFalse(self.thread.is_alive(), "Test-owned API did not stop")

    def open_application(self, run_controls=True):
        self.page.reload(wait_until="domcontentloaded")
        navigate_to_tab(self.page, "Applications")
        self.page.get_by_role("region", name="Application pipeline").get_by_role(
            "button", name=self.job["title"], exact=False).click()
        self.panel = self.page.get_by_role("region", name="Recoverable mock run", exact=True)
        if run_controls:
            expect(self.panel).to_be_visible()

    def operations(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "APPLY_MOCK", m.operations.c.entity_id == self.app_id)).mappings()]

    def counts(self):
        return httpx.get(self.fixture+"/_test/request-counts", trust_env=False).json()

    def run_worker(self, operation_id, expected_status="COMPLETED", refresh_panel=True,
                   expected_receipt_state=None):
        env={**os.environ, "MJOBS_DATABASE_URL":self.store.url, "MJOBS_OUTPUT_DIR":str(self.root),
             "MJOBS_MOCK_ORIGIN":self.fixture, "MJOBS_OPERATION_MODE":"FIXTURE", "PYTHONUTF8":"1"}
        code="import json,sys;from workers.tasks import execute_operation;print(json.dumps(execute_operation(sys.argv[1])))"
        child=subprocess.run([sys.executable,"-c",code,operation_id],cwd=ROOT,env=env,capture_output=True,text=True,timeout=90)
        self.assertEqual(child.returncode,0,child.stderr[-2000:])
        result=json.loads(child.stdout.strip().splitlines()[-1])
        self.assertEqual(result["status"],expected_status,result)
        if not refresh_panel:
            return result
        expect(self.panel.get_by_role("button",name="Refresh run status",exact=True)).to_be_enabled()
        self.panel.get_by_role("button",name="Refresh run status",exact=True).click()
        expect(self.panel).to_contain_text(expected_receipt_state or expected_status)



class MockRunControlsBrowserTests(MockRunBrowserHarness):
    def test_reviewed_answer_reprepare_requires_explicit_fresh_run_after_terminal_dry_run(self):
        # Review-always: the dry-run stops at the preflight review gate. Saving a
        # reviewed answer to the Answer Bank and repreparing still prepares fresh
        # documents, but a fresh dry-run again stops at review_required without
        # auto-filling the saved answer or submitting.
        profile = copy.deepcopy(PROFILE)
        uncertain = next(row for row in profile["answers"] if row["id"] == "fixture_question")
        uncertain["question"] = "Approved fixture answer"
        uncertain["verified"] = False
        uncertain["user_approved"] = False
        self.store.save_profile(profile)
        self.seed_workflow()

        initial_run = self.panel.get_by_role("button", name="Run dry-run", exact=True)
        expect(initial_run).to_be_enabled()
        initial_run.click()
        expect(self.panel).to_contain_text("QUEUED")
        first_operation = self.operations()[0]
        self.run_worker(first_operation["id"], expected_status="BLOCKED",
                        expected_receipt_state="BLOCKED")
        expect(self.page.get_by_role("status", name="Application state", exact=True)).to_have_text(
            "REVIEW_REQUIRED")
        first_receipt = self.client_receipt(self.posts[0]["request_id"])
        self.assertEqual(first_receipt["state"], "BLOCKED")
        self.assertEqual(first_receipt["error_code"], "REVIEW_REQUIRED")
        first_application = self.client_application()
        self.assertEqual(first_application["question_preflight"]["result"], "UNKNOWN")
        self.assertEqual(first_application["question_preflight"]["reason"],
                         "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertTrue(first_application["question_preflight"]["is_current"])
        self.assertTrue(first_application["question_preflight"]["answer_review"][0]["review_required"])
        self.assertEqual(len(self.operations()), 1)
        self.assertEqual(self.posts, [{"request_id": self.posts[0]["request_id"], "submit": False}])

        preflight = self.page.get_by_role("region", name="ATS question preflight", exact=True)
        preflight.get_by_role("button", name="Review this question", exact=True).click()
        answers = self.page.get_by_role("region", name="Application answers", exact=True)
        question = answers.get_by_role("group", name="Question 1")
        question.get_by_role("textbox", name="Answer", exact=True).fill(
            "Controlled fictional test application, reviewed for this job.")
        question.get_by_label("I reviewed this exact answer for this job", exact=True).check()
        question.get_by_role("button", name="Save to Answer Bank", exact=True).click()
        confirmation = self.page.locator(
            '[aria-label="Answer Bank confirmation for question 1"]')
        confirmation.get_by_label(
            "I confirm this answer is accurate and may be suggested for review", exact=True).check()
        with self.page.expect_response(lambda response:
                response.request.method == "PUT" and urlsplit(response.url).path == "/profiles") as saved:
            confirmation.get_by_role(
                "button", name="Confirm and save to Answer Bank", exact=True).click()
        self.assertEqual(saved.value.status, 200, saved.value.text())
        saved_profile = self.client_profile()
        reviewed = next(row for row in saved_profile["answers"]
                        if row["text"] == "Controlled fictional test application, reviewed for this job.")
        self.assertTrue(reviewed["verified"] and reviewed["user_approved"])
        self.assertEqual(reviewed["text"], "Controlled fictional test application, reviewed for this job.")
        prior_pins = self.client_application()
        prior_documents = self.client_documents()

        with self.page.expect_response(lambda response:
                response.request.method == "POST" and urlsplit(response.url).path.endswith("/reprepare")) as resumed:
            self.page.get_by_role("button", name="Resume and prepare current revision", exact=True).click()
        self.assertEqual(resumed.value.status, 200, resumed.value.text())
        current = resumed.value.json()
        self.assertEqual(current["profile_version"], saved_profile["version"])
        self.assertEqual(current["document_version"], prior_pins["document_version"] + 1)
        self.assertEqual(current["id"], self.app_id)
        self.assertEqual(current["question_preflight"]["is_current"], False)
        self.assertEqual(len(self.operations()), 1)
        self.assertEqual(self.operations()[0]["state"], "BLOCKED")
        self.assertGreaterEqual(len(self.client_documents()), len(prior_documents) + 2)

        expect(self.panel.get_by_role("button", name="Run dry-run", exact=True)).to_have_count(0)
        start_new = self.panel.get_by_role("button", name="Start a new reviewed run", exact=True)
        expect(start_new).to_be_enabled()
        start_new.click()
        expect(self.panel.get_by_role("button", name="Run dry-run", exact=True)).to_be_enabled()
        storage_key = f"mjobs-mock-run-v1:fixture:{self.app_id}"
        self.assertIsNone(self.page.evaluate("key => localStorage.getItem(key)", storage_key))
        self.assertEqual(len(self.operations()), 1, "Clearing a terminal UI intent changed durable history")
        self.assertEqual(self.client_application()["question_preflight"]["is_current"], False)
        expect(self.panel.get_by_role("button", name="Submit to local mock", exact=True)).to_be_disabled()

        with self.page.expect_response(lambda response:
                response.request.method == "POST" and urlsplit(response.url).path.endswith("/mock-run")) as fresh:
            self.panel.get_by_role("button", name="Run dry-run", exact=True).click()
        self.assertEqual(fresh.value.status, 202, fresh.value.text())
        self.assertFalse(fresh.value.json().get("submit", False))
        self.assertEqual(len(self.operations()), 2)
        self.assertEqual(sorted(row["state"] for row in self.operations()), ["BLOCKED", "QUEUED"])
        self.run_worker(fresh.value.json()["operation_id"], expected_status="BLOCKED",
                        expected_receipt_state="BLOCKED")
        self.assertEqual(sorted(row["state"] for row in self.operations()), ["BLOCKED", "BLOCKED"])
        final = self.client_application()
        self.assertEqual(final["state"], "REVIEW_REQUIRED")
        self.assertEqual(final["question_preflight"]["result"], "UNKNOWN")
        self.assertEqual(final["question_preflight"]["reason"],
                         "ANSWER_REVIEW_REVIEW_REQUIRED")
        self.assertTrue(final["question_preflight"]["is_current"])
        self.assertIsNone(final["confirmation"])
        self.assertEqual(self.counts()["submit"], 0)
        self.assertFalse(self.external)

    def client_application(self):
        response = self.context.request.get(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}")
        self.assertEqual(response.status, 200, response.text())
        return response.json()

    def client_documents(self):
        response = self.context.request.get(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/documents")
        self.assertEqual(response.status, 200, response.text())
        return response.json()["documents"]

    def client_profile(self):
        response = self.context.request.get(f"{self.origin}/profiles/fixture")
        self.assertEqual(response.status, 200, response.text())
        return response.json()

    def client_receipt(self, request_id):
        response = self.context.request.get(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}")
        self.assertEqual(response.status, 200, response.text())
        return response.json()

    def test_acceptance_waits_for_owned_delayed_worker_and_real_receipt(self):
        from cli.ui_e2e import MockRunTerminalError, wait_for_mock_run

        path = f"/profiles/fixture/applications/{self.app_id}/mock-run"
        self.panel.get_by_label("I approve one fictional mock submission").check()
        with self.page.expect_response(lambda response: response.request.method == "POST"
                                       and response.url == self.origin + path) as admission:
            self.panel.get_by_role("button", name="Submit to local mock", exact=True).click()
        self.assertEqual(admission.value.status, 202)
        operation_id = admission.value.json()["operation_id"]
        request_id = self.posts[0]["request_id"]
        errors = []

        def delayed_worker():
            try:
                time.sleep(6)  # Exceeds the old assertion's five-second budget.
                self.run_worker(operation_id, expected_status="BLOCKED",
                                expected_receipt_state="BLOCKED", refresh_panel=False)
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=delayed_worker)
        worker.start()
        try:
            def request(url):
                response = self.context.request.get(self.origin + url)
                self.assertEqual(response.status, 200)
                return response.json()

            with self.assertRaisesRegex(MockRunTerminalError, "BLOCKED"):
                wait_for_mock_run(request, path + "s/" + request_id, operation_id, timeout_seconds=90)
        finally:
            worker.join(timeout=100)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        receipt = self.client_receipt(request_id)
        self.assertEqual(receipt["state"], "BLOCKED")
        self.assertEqual(receipt["error_code"], "REVIEW_REQUIRED")
        self.assertEqual(self.store.application(self.app_id)["state"], "REVIEW_REQUIRED")
        self.assertIsNone(self.store.application(self.app_id)["confirmation"])
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.external)

    def test_late_terminal_refresh_does_not_navigate_away_from_documents(self):
        button = self.panel.get_by_role("button", name="Run dry-run", exact=True)
        expect(button).to_be_enabled(); button.click()
        expect(self.panel).to_contain_text("QUEUED")
        held = []
        def delay_application(route):
            held.append((route, route.fetch()))
        self.page.route(f"{self.origin}/profiles/fixture/applications/{self.app_id}", delay_application)
        self.run_worker(self.operations()[0]["id"], expected_status="BLOCKED", refresh_panel=False)
        expect(self.panel).to_contain_text("BLOCKED")
        deadline = time.monotonic() + 5
        while not held and time.monotonic() < deadline:
            self.page.wait_for_timeout(20)
        self.assertEqual(len(held), 1)
        self.page.get_by_role("navigation").get_by_role("button", name="Documents", exact=True).click()
        library = self.page.get_by_role("region", name="Document library", exact=True)
        expect(library).to_be_visible()
        with self.page.expect_response(lambda response: urlsplit(response.url).path == "/profiles"):
            held[0][0].fulfill(response=held[0][1])
        expect(library).to_be_visible()
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertFalse(self.external)

    def test_lost_acknowledgement_reload_and_explicit_new_intent_are_distinct(self):
        committed=[]
        def lose_acknowledgement(route):
            response=route.fetch()
            self.assertEqual(response.status,202)
            committed.append(response.json())
            route.abort("failed")
        endpoint=f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-run"
        self.page.route(endpoint,lose_acknowledgement,times=1)
        button=self.panel.get_by_role("button",name="Run dry-run",exact=True)
        expect(button).to_be_enabled(); button.click()
        expect(self.panel.get_by_role("alert")).to_be_visible()
        self.assertEqual(len(committed),1)
        self.assertEqual(len(self.operations()),1)
        request_id=self.posts[0]["request_id"]
        expect(self.panel).to_contain_text(request_id)
        expect(self.panel.get_by_role("button",name="Resend same request",exact=True)).to_be_visible()
        self.open_application()
        expect(self.panel).to_contain_text("QUEUED")
        expect(self.panel).to_contain_text(request_id)
        self.assertEqual(len(self.posts),1, "Reload sent another POST")
        first=committed[0]["operation_id"]
        self.run_worker(first, expected_status="BLOCKED", expected_receipt_state="BLOCKED")
        expect(self.page.get_by_role("status",name="Application state",exact=True)).to_have_text("REVIEW_REQUIRED")
        self.assertEqual(self.counts(),{"review":0,"submit":0})
        self.assertEqual(len(read_attempt_history(self.store,"fixture",self.app_id)["attempts"]),0)
        next_button=self.panel.get_by_role("button",name="Start a new reviewed run",exact=True)
        expect(next_button).to_be_enabled(); next_button.click()
        run=self.panel.get_by_role("button",name="Run dry-run",exact=True)
        expect(run).to_be_enabled()
        run.evaluate("button=>{button.click();button.click();}")
        expect(self.panel).to_contain_text("QUEUED")
        self.assertEqual(len(self.posts),2, "Rapid clicks admitted more than one new intent")
        self.assertNotEqual(self.posts[1]["request_id"],request_id)
        operations=self.operations(); self.assertEqual(len(operations),2)
        second=next(row["id"] for row in operations if row["id"]!=first)
        self.run_worker(second, expected_status="BLOCKED", expected_receipt_state="BLOCKED")
        self.assertEqual(self.counts(),{"review":0,"submit":0})
        self.assertEqual(len(read_attempt_history(self.store,"fixture",self.app_id)["attempts"]),0)
        self.assertEqual(self.store.application(self.app_id)["state"], "REVIEW_REQUIRED")
        self.assertFalse(self.external)

    def test_queued_cancel_is_visible_and_survives_reload_without_work(self):
        run=self.panel.get_by_role("button",name="Run dry-run",exact=True)
        expect(run).to_be_enabled();run.click()
        expect(self.panel).to_contain_text("QUEUED")
        cancel=self.panel.get_by_role("button",name="Cancel queued or running test",exact=True)
        expect(cancel).to_be_enabled();cancel.click()
        expect(self.panel).to_contain_text("CANCELLED")
        request_id=self.posts[0]["request_id"]
        self.open_application()
        expect(self.panel).to_contain_text("CANCELLED")
        expect(self.panel).to_contain_text(request_id)
        self.assertEqual(len(self.posts),1)
        self.assertEqual(self.operations()[0]["state"],"CANCELLED")
        self.assertEqual(self.store.count("application_attempts"),0)
        self.assertEqual(self.counts(),{"review":0,"submit":0})
        self.assertFalse(self.external)

    def test_explicit_fictional_submission_consent_and_reload_never_duplicate_submit(self):
        submit=self.panel.get_by_role("button",name="Submit to local mock",exact=True)
        expect(submit).to_be_disabled()
        consent=self.panel.get_by_role("checkbox",name="I approve one fictional mock submission",exact=True)
        expect(consent).to_be_enabled();consent.check();submit.click()
        expect(self.panel).to_contain_text("QUEUED")
        self.assertTrue(self.posts[0]["submit"])
        self.open_application()
        expect(self.panel).to_contain_text("QUEUED")
        self.assertEqual(len(self.posts),1)
        self.run_worker(self.operations()[0]["id"], expected_status="BLOCKED",
                        expected_receipt_state="BLOCKED")
        self.assertEqual(self.store.application(self.app_id)["state"],"REVIEW_REQUIRED")
        expect(self.page.get_by_role("status",name="Application state",exact=True)).to_have_text("REVIEW_REQUIRED")
        self.assertIsNone(self.store.application(self.app_id)["confirmation"])
        self.open_application()
        expect(self.panel).to_contain_text("BLOCKED")
        expect(self.panel.get_by_role("button",name="Start a new reviewed run",exact=True)).to_be_enabled()
        self.assertEqual(len(self.posts),1)
        self.assertEqual(self.counts(),{"review":0,"submit":0})
        self.assertEqual(len(read_attempt_history(self.store,"fixture",self.app_id)["attempts"]),0)
        self.assertFalse(self.external)

if __name__ == "__main__":
    unittest.main()
