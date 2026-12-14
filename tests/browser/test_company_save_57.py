"""#57 mounted company-save proof; run only in the coordinator's serialized browser slot."""
import copy
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from urllib.parse import parse_qs, urlsplit

from fixtures.browser_ports import bound_browser_socket
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.requests import list_discovery_requests
from services.discovery.company_feed import import_company_feed_jobs
from services.tracking.jobs import read_job_tracking
from services.matching.company_preferences import get_company_preference
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
_BROWSER_SLOT = "MJOBS_COMPANY_SAVE_57_BROWSER_SLOT"


@unittest.skipUnless(os.environ.get(_BROWSER_SLOT) == "1",
                     f"set {_BROWSER_SLOT}=1 only after the coordinator allocates the serialized browser slot")
@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before mounted company-save acceptance")
class CompanySave57BrowserTests(unittest.TestCase):
    def test_profile_scoped_save_survives_reload_and_leaves_other_controls_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-save-57-") as directory, ExitStack() as fixture_cleanup:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'company-save.db').as_posix()}")
            fixture_cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            owner = copy.deepcopy(PROFILE)
            owner["id"] = "fixture"
            foreign = copy.deepcopy(PROFILE)
            foreign["id"] = " fixture "
            foreign["name"] = "Synthetic Foreign Profile"
            store.save_profile(owner)
            store.save_profile(foreign)
            owner_profile = store.profile("fixture")
            foreign_profile = store.profile(" fixture ")
            self.assertNotEqual(owner_profile["version"], foreign_profile["version"])

            company_id = "company-save-57-fixture"
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {"id": company_id,
                    "name": "Synthetic Save Company Employer", "domain": ""})
            source = upsert_company_job_source(
                store, company_id=company_id, provider="rss", tenant_identifier="save-57-fixture",
                career_url="https://fixture.example/careers", feed_url="https://fixture.example/jobs.xml",
                collection_strategy="RSS", confidence=0.65, discovered_automatically=True,
            )
            imported = import_company_feed_jobs(
                store, company_id=company_id, source_id=source["id"], provider="rss",
                tenant="save-57-fixture", endpoint=source["feed_url"], strategy="RSS",
                items=[{"guid": "company-save-57-role", "title": "Synthetic Platform Engineer",
                        "description": "Synthetic local browser fixture.", "link": "/jobs/platform-engineer"}],
                profile_id="fixture", extra_profile_ids=[" fixture "],
            )
            self.assertEqual(imported, 1)
            with store.engine.connect() as connection:
                job_ids = list(connection.execute(select(m.jobs.c.id).where(
                    m.jobs.c.company_id == company_id)).scalars())
            self.assertEqual(len(job_ids), 1)
            job_id = job_ids[0]
            detail = store.job(job_id, "fixture")
            resolution = detail["attributes"]["source_resolution"]
            candidate_id = resolution["selected_candidate_id"]
            posting_id = resolution["selected_posting_id"]
            self.assertTrue(candidate_id)
            self.assertTrue(posting_id)

            save_path = f"/profiles/fixture/companies/{company_id}/saved"
            preference_before = get_company_preference(store, "fixture", company_id)
            job_tracking_before = read_job_tracking(store, "fixture", job_id)
            self.assertEqual(preference_before["status"], "NEUTRAL")
            self.assertEqual(job_tracking_before["disposition"], "ACTIVE")
            self.assertEqual(list_discovery_requests(store, "fixture"), [])

            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            fixture_cleanup.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Owned company-save API fixture did not start")
                    time.sleep(0.02)

                external = []
                save_requests = []
                tracking_writes = []
                with sync_playwright() as playwright, ExitStack() as cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    cleanup.callback(browser.close)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    cleanup.callback(context.close)

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()

                    def capture_save_request(request):
                        path = urlsplit(request.url).path
                        if path.endswith(f"/companies/{company_id}/saved"):
                            save_requests.append((request.method, path,
                                                  request.post_data_json if request.method == "PUT" else None))
                        if path.endswith(f"/jobs/{job_id}/tracking/disposition") and request.method == "PUT":
                            tracking_writes.append(request.post_data_json)

                    def switch_profile_and_open_job(profile_id):
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == "/jobs"
                                and parse_qs(urlsplit(response.url).query).get("profile_id") == [profile_id]
                        ) as scoped_jobs:
                            page.locator("#active-profile").select_option(profile_id)
                        self.assertEqual(scoped_jobs.value.status, 200)
                        expect(page.locator("#active-profile")).to_have_value(profile_id)
                        card = page.locator(f'[data-job-id="{job_id}"]')
                        expect(card).to_be_visible()
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == f"/jobs/{job_id}"
                                and parse_qs(urlsplit(response.url).query).get("profile_id") == [profile_id]
                        ) as scoped_detail:
                            card.click()
                        self.assertEqual(scoped_detail.value.status, 200)

                    page.on("request", capture_save_request)
                    page.goto(origin, wait_until="domcontentloaded")
                    switch_profile_and_open_job("fixture")
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Company is not saved for this profile.")
                    expect(page.get_by_role("region", name="Company preference")).to_contain_text(
                        "NEUTRAL")
                    expect(page.get_by_role("region", name="Job tracking")).to_contain_text(
                        "Current status: ACTIVE")
                    self.assertEqual(save_requests, [("GET", save_path, None)])
                    self.assertEqual(list_discovery_requests(store, "fixture"), [])

                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == save_path and
                            response.request.method == "PUT") as saved_response:
                        page.get_by_role("button", name="Save company", exact=True).click()
                    receipt = saved_response.value
                    self.assertEqual(receipt.status, 200, receipt.text())
                    write_body = receipt.request.post_data_json
                    self.assertEqual(set(write_body), {"profile_version", "job_id", "posting_id",
                        "candidate_id", "request_id", "saved"})
                    self.assertEqual(write_body["profile_version"], owner_profile["version"])
                    self.assertEqual(write_body["job_id"], job_id)
                    self.assertEqual(write_body["posting_id"], posting_id)
                    self.assertEqual(write_body["candidate_id"], candidate_id)
                    self.assertTrue(write_body["saved"])
                    self.assertTrue(write_body["request_id"])
                    receipt_body = receipt.json()
                    self.assertEqual((receipt_body["profile_id"], receipt_body["company_id"],
                                      receipt_body["saved"]), ("fixture", company_id, True))
                    self.assertFalse(receipt_body["replayed"])
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Company is saved for this profile.")
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Unsave company")

                    requests_after_save = list_discovery_requests(store, "fixture")
                    self.assertEqual(len(requests_after_save), 1)
                    self.assertEqual(requests_after_save[0]["reasons"], ["USER_SAVED_COMPANY"])
                    self.assertEqual(requests_after_save[0]["status"], "NEEDS_ORIGIN_REVIEW")
                    self.assertEqual(requests_after_save[0]["reason"], "EMPLOYER_ORIGIN_UNVERIFIED")
                    self.assertEqual(list_discovery_requests(store, " fixture "), [])

                    page.reload(wait_until="domcontentloaded")
                    expect(page.locator("#active-profile")).to_have_value("fixture")
                    card = page.locator(f'[data-job-id="{job_id}"]')
                    expect(card).to_be_visible()
                    card.click()
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Company is saved for this profile.")
                    expect(page.get_by_role("button", name="Unsave company", exact=True)).to_be_enabled()
                    expect(page.get_by_role("region", name="Job tracking")).to_contain_text(
                        "Current status: ACTIVE")

                    switch_profile_and_open_job(" fixture ")
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Company is not saved for this profile.")
                    expect(page.get_by_role("button", name="Save company", exact=True)).to_be_enabled()
                    self.assertIn(("GET", f"/profiles/%20fixture%20/companies/{company_id}/saved", None),
                                  save_requests)

                    switch_profile_and_open_job("fixture")
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == save_path and
                            response.request.method == "PUT") as unsaved_response:
                        page.get_by_role("button", name="Unsave company", exact=True).click()
                    unsave_body = unsaved_response.value.request.post_data_json
                    self.assertEqual(set(unsave_body), set(write_body))
                    self.assertEqual(unsave_body["profile_version"], owner_profile["version"])
                    self.assertEqual(unsave_body["job_id"], job_id)
                    self.assertEqual(unsave_body["posting_id"], posting_id)
                    self.assertEqual(unsave_body["candidate_id"], candidate_id)
                    self.assertFalse(unsave_body["saved"])
                    self.assertNotEqual(unsave_body["request_id"], write_body["request_id"])
                    self.assertFalse(unsaved_response.value.json()["saved"])
                    expect(page.get_by_role("region", name="Company save")).to_contain_text(
                        "Company is not saved for this profile.")

                    self.assertEqual([request for request in save_requests if request[0] == "PUT"], [
                        ("PUT", save_path, write_body), ("PUT", save_path, unsave_body),
                    ])
                    self.assertEqual(get_company_preference(store, "fixture", company_id), preference_before)
                    self.assertEqual(read_job_tracking(store, "fixture", job_id), job_tracking_before)
                    self.assertEqual(len(list_discovery_requests(store, "fixture")), 1)
                    self.assertEqual(list_discovery_requests(store, " fixture "), [])
                    self.assertEqual(tracking_writes, [])
                    with store.engine.connect() as connection:
                        save_events = connection.execute(select(m.audit.c.entity_id).where(
                            m.audit.c.action == "COMPANY_SAVED_STATE")).scalars().all()
                    self.assertEqual(len(save_events), 2)
                    self.assertEqual(set(save_events), {"fixture"})
                    self.assertEqual(external, [])

            finally:
                server.should_exit = True
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive(), "Owned company-save API fixture must stop")


if __name__ == "__main__":
    unittest.main()
