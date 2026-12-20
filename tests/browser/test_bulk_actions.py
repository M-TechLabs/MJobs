"""Owned local browser proof for selected bulk operations and partial failure."""
import hashlib
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence.store import Store
from services.discovery.manual_capture import capture_manual_job
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class BulkActionsBrowserTests(unittest.TestCase):
    def test_selected_actions_preserve_other_items_and_partial_failure_is_retryable(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-bulk-actions-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'bulk.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile",
                                "email": "other@example.invalid"})
            jobs = []
            for index in range(1, 6):
                jobs.append(capture_manual_job(store, {
                    "request_id": f"bulk-fixture-{index}",
                    "title": f"Bulk Role {index}",
                    "company": f"Bulk Employer {index}",
                    "description": "Responsibilities: Maintain Python automation and SQL reporting for local systems.",
                    "location": "Tulsa, OK",
                    "remote_type": "UNKNOWN",
                    "reference_url": f"https://jobs.example.invalid/role/{index}",
                    "application_url": (None if index == 4 else
                                        f"https://apply.example.invalid/role/{index}"),
                    "source_details": {"synthetic": True},
                })["job"])
            unselected_application = prepare(store, jobs[2]["id"], "fixture", root)
            untouched_before = store.application(unselected_application)
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,),
                                      kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Owned bulk fixture API did not start")
                    time.sleep(0.02)
                external, browser_errors, prepared_requests = [], [], []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)

                    preview_mismatches = set()
                    preview_requests = []

                    def preview_response(route):
                        request = route.request
                        job_id = urlsplit(request.url).path.split("/")[-2]
                        preview_requests.append(job_id)
                        response = route.fetch()
                        if job_id in preview_mismatches:
                            payload = response.json()
                            payload["job_id"] = "different-synthetic-job"
                            route.fulfill(response=response, json=payload)
                        else:
                            route.fulfill(response=response)

                    context.route("**/resume-alignment-preview", preview_response)

                    def execute_preparation(route):
                        self.assertEqual(urlsplit(route.request.url).netloc,
                                         urlsplit(origin).netloc)
                        if route.request.method != "POST":
                            route.continue_()
                            return
                        prepared_requests.append(route.request.post_data_json)
                        response = route.fetch()
                        if response.ok:
                            operation = response.json()
                            with patch.dict("os.environ", MJOBS_DATABASE_URL=store.url,
                                            MJOBS_MOCK_ORIGIN="http://127.0.0.1:1",
                                            MJOBS_OUTPUT_DIR=str(root),
                                            MJOBS_OPERATION_MODE="FIXTURE"):
                                from workers.tasks import execute_operation
                                outcome = execute_operation(operation["operation_id"])
                            self.assertEqual(outcome["status"], "COMPLETED", outcome)
                        route.fulfill(response=response)

                    context.route("**/applications", execute_preparation)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: browser_errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    expect(page.get_by_text("External submission OFF", exact=True)).to_be_visible()

                    def checkbox(index):
                        return page.get_by_role(
                            "checkbox",
                            name=f"Select Bulk Employer {index} Bulk Role {index} for bulk actions",
                            exact=True,
                        )

                    def select_pair():
                        checkbox(1).check()
                        checkbox(2).check()

                    def notice(text):
                        expect(page.get_by_text(text, exact=True)).to_be_visible()

                    select_pair()
                    page.get_by_role("button", name="Save selected jobs", exact=True).click()
                    notice("2 of 2 selected jobs completed setting saved status.")
                    rows = context.request.get(
                        origin + "/jobs?profile_id=fixture&include_dismissed=true").json()["jobs"]
                    dispositions = {row["id"]: row.get("tracking", {}).get("disposition", "ACTIVE")
                                    for row in rows}
                    self.assertEqual(dispositions[jobs[0]["id"]], "SAVED")
                    self.assertEqual(dispositions[jobs[1]["id"]], "SAVED")
                    self.assertEqual(dispositions[jobs[2]["id"]], "ACTIVE")

                    select_pair()
                    page.get_by_role("button", name="Hide selected jobs", exact=True).click()
                    notice("2 of 2 selected jobs completed setting hidden status.")
                    expect(checkbox(1)).to_have_count(0)
                    expect(checkbox(2)).to_have_count(0)
                    expect(checkbox(3)).to_be_visible()
                    page.get_by_label("Show hidden and not interested", exact=True).check()
                    select_pair()
                    page.get_by_role("button", name="Queue applications for selected jobs",
                                     exact=True).click()
                    notice("2 of 2 selected jobs completed queueing application preparation.")
                    selected_apps = {row["job_id"]: row for row in store.applications("fixture")
                                     if row["job_id"] in {jobs[0]["id"], jobs[1]["id"]}}
                    self.assertEqual(set(selected_apps), {jobs[0]["id"], jobs[1]["id"]})
                    self.assertEqual({request["job_id"] for request in prepared_requests},
                                     set(selected_apps))
                    self.assertEqual(set(preview_requests), set(selected_apps))
                    self.assertTrue(all(request["profile_id"] == "fixture"
                                        for request in prepared_requests))
                    self.assertEqual(store.applications("other"), [])
                    old_documents = {p: hashlib.sha256(p.read_bytes()).hexdigest()
                                     for p in root.rglob("*")
                                     if p.is_file() and p.suffix in {".pdf", ".docx", ".txt"}}
                    self.assertTrue(old_documents)
                    # A new saved profile revision makes regeneration observable;
                    # preparing the same revision is intentionally idempotent.
                    store.save_profile({**PROFILE, "facts": [*PROFILE["facts"], {
                        "id": "bulk-new-python-fact", "kind": "experience",
                        "text": "Built Python reporting tools for SQL workloads.",
                        "source": "synthetic bulk fixture", "confidence": 100,
                        "verified": True, "user_approved": True,
                    }]})

                    nav = page.get_by_role("navigation", name="Main navigation")
                    nav.get_by_role("button").filter(has_text="Applications").click()
                    select_pair()
                    page.get_by_role("button", name="Generate documents for selected applications",
                                     exact=True).click()
                    notice("2 of 2 selected applications completed regenerating documents.")
                    for before in selected_apps.values():
                        after = store.application(before["id"])
                        self.assertEqual(after["document_version"], before["document_version"] + 1)
                        self.assertIsNone(after["confirmation"])
                        self.assertEqual(after["state"], "PREPARED")
                    self.assertEqual(store.application(unselected_application)["document_version"],
                                     untouched_before["document_version"])
                    for old_path, old_digest in old_documents.items():
                        self.assertTrue(old_path.is_file(), old_path)
                        self.assertEqual(hashlib.sha256(old_path.read_bytes()).hexdigest(),
                                         old_digest, old_path)

                    select_pair()
                    page.get_by_label("Bulk application status", exact=True).select_option("READY")
                    page.get_by_role("button", name="Change status for selected applications",
                                     exact=True).click()
                    notice("2 of 2 selected applications completed changing reported application status.")
                    for application in selected_apps.values():
                        tracking = context.request.get(
                            origin + f"/profiles/fixture/applications/{application['id']}/tracking"
                        ).json()
                        self.assertEqual(tracking["status"], "READY")
                        self.assertEqual(tracking["attribution"], "USER_REPORTED")
                    untouched = context.request.get(
                        origin + f"/profiles/fixture/applications/{unselected_application}/tracking"
                    ).json()
                    self.assertIsNone(untouched["status"])

                    nav.get_by_role("button").filter(has_text="Jobs").click()
                    preview_mismatches.add(jobs[4]["id"])
                    checkbox(4).check()  # No application route: this item must fail.
                    checkbox(5).check()  # A mismatched preview must fail closed.
                    page.get_by_role("button", name="Queue applications for selected jobs",
                                     exact=True).click()
                    notice("0 of 2 selected jobs completed queueing application preparation.")
                    expect(checkbox(4)).to_be_checked()
                    expect(checkbox(5)).to_be_checked()
                    application_jobs = {row["job_id"] for row in store.applications("fixture")}
                    self.assertNotIn(jobs[3]["id"], application_jobs)
                    self.assertNotIn(jobs[4]["id"], application_jobs)

                    # The same selected job can be retried after its preview identity
                    # is corrected; the unrelated missing-route job remains isolated.
                    preview_mismatches.remove(jobs[4]["id"])
                    checkbox(4).uncheck()
                    page.get_by_role("button", name="Queue applications for selected jobs",
                                     exact=True).click()
                    notice("1 of 1 selected jobs completed queueing application preparation.")
                    expect(checkbox(4)).not_to_be_checked()
                    expect(checkbox(5)).not_to_be_checked()
                    application_jobs = {row["job_id"] for row in store.applications("fixture")}
                    self.assertNotIn(jobs[3]["id"], application_jobs)
                    self.assertIn(jobs[4]["id"], application_jobs)
                    self.assertEqual(store.applications("other"), [])
                    self.assertFalse(context.request.get(origin + "/health").json()[
                        "external_submission_enabled"])
                    self.assertEqual(external, [])
                    self.assertEqual(browser_errors, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Owned bulk fixture API must stop")
