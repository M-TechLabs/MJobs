"""Connected browser witness for issue #465 mounted kit download refusal and recovery.

Runs the built web UI and real local API on an isolated temporary SQLite
database with synthetic records and loopback-only routing. It verifies that
tampered bytes, a wrong MIME type and an HTTP failure each show the fixed
no-file-saved alert and never save a file, then a retried request downloads
the exact manifest bytes and clears the alert. Submission and sending remain
absent and the persisted application stays PREPARED.
"""
from copy import deepcopy
import hashlib
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.tracking.applications import set_application_pipeline_status
from sqlalchemy import select
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "kit-465-download-failure-job"
COMPANY_ID = "kit-465-download-failure-company"
ROUTE_ID = "kit-465-download-failure-route"
APPLICATION_ID = identity(JOB_ID, PROFILE_ID)
TITLE = "Synthetic Kit Download Failure Engineer"
DOWNLOAD_ERROR = (
    "The selected kit artifact could not be downloaded. "
    "No file was saved. Reload the kit and try again."
)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitDownloadFailure465BrowserTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory(
            prefix="mjobs-application-kit-download-failures-465-")
        self.root = Path(self._directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'kit.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["id"] = PROFILE_ID
        profile["name"] = "Synthetic Kit Applicant"
        self.store.save_profile(profile)
        self.version = self.store.profile(PROFILE_ID)["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": "Synthetic Kit Systems",
                "domain": "kit.example.test",
            })
            upsert(connection, m.jobs, {
                "id": JOB_ID,
                "company_id": COMPANY_ID,
                "requisition": "kit-465-download-failures",
                "title": TITLE,
                "description": "Responsibilities: Build and maintain Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "mock-ats",
                "tenant": "kit-465-download-failures",
                "requisition": "kit-465-download-failures",
                "url": "http://127.0.0.1:1/jobs/kit-465-download-failures",
            })
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id=JOB_ID,
                route_id=ROUTE_ID,
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="MOCK",
                fact_ids=[],
                trace=[],
                created_at="2026-12-27T00:00:00Z",
            ))
        verify_job_company(self.store, {
            "id": JOB_ID,
            "company_id": COMPANY_ID,
            "company": "Synthetic Kit Systems",
        })
        set_application_pipeline_status(
            self.store, PROFILE_ID, APPLICATION_ID, "APPLIED",
            "kit-download-failure-status",
        )

    def tearDown(self):
        self.store.engine.dispose()
        self._directory.cleanup()

    def _open_application(self, page, origin):
        page.goto(origin, wait_until="domcontentloaded")
        page.get_by_role(
            "navigation", name="Main navigation"
        ).get_by_role("button", name="Applications").click()
        card = page.locator(
            ".application-pipeline .job-card"
        ).filter(has_text=TITLE)
        expect(card).to_be_visible()
        card.click()
        region = page.get_by_role(
            "region", name="Application kit review", exact=True)
        expect(region).to_be_visible()
        return region

    def test_download_failures_show_fixed_alert_save_no_file_and_retry_succeeds(self):
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", timeout_graceful_shutdown=3))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Application kit isolated API did not start")
                time.sleep(0.02)

            local_requests = []
            external_requests = []
            page_errors = []
            downloads = []
            base = f"/profiles/{PROFILE_ID}/applications/{APPLICATION_ID}"
            manifest_path = base + "/application-kit-manifest"
            follow_up_path = base + "/application-kit-manifests/1/follow-up"
            next_failure = {"response": None}
            served_failures = {"count": 0}

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        accept_downloads=True,
                        viewport={"width": 1440, "height": 900},
                    )
                    try:
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture');")
                        origin_netloc = urlsplit(origin).netloc

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.scheme in {"blob", "data"}:
                                route.continue_()
                                return
                            if parsed.netloc != origin_netloc:
                                external_requests.append(
                                    (request.method, parsed.netloc, parsed.path))
                                route.abort()
                                return
                            local_requests.append(
                                (request.method, request.url, request.post_data))
                            failure = next_failure["response"]
                            if (failure is not None
                                    and request.method == "GET"
                                    and parsed.path == follow_up_path):
                                next_failure["response"] = None
                                served_failures["count"] += 1
                                route.fulfill(
                                    status=failure["status"],
                                    headers={"Content-Type": failure["mime"]},
                                    body=failure["body"],
                                )
                                return
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror",
                                lambda error: page_errors.append(str(error)))
                        page.on("download",
                                lambda download: downloads.append(download))
                        region = self._open_application(page, origin)

                        with page.expect_response(
                            lambda response: response.url.endswith(manifest_path)
                            and response.request.method == "POST"
                        ) as first_response_info:
                            region.get_by_role(
                                "button", name="Prepare kit for review",
                                exact=True).click()
                        first_response = first_response_info.value
                        self.assertEqual(first_response.status, 200)
                        first = first_response.json()
                        self.assertEqual(first["manifest_version"], 1)
                        self.assertEqual(first["mode"], "PREPARATION_ONLY")
                        self.assertIs(first["submission_authorized"], False)
                        self.assertIs(first["send_authorized"], False)
                        follow_up = first["artifacts"]["follow_up"]
                        self.assertEqual(follow_up["state"], "review_required")
                        self.assertIn("pending_fact", follow_up["states"])
                        self.assertRegex(
                            follow_up["sha256"]["txt"], r"^[0-9a-f]{64}$")

                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        expect(region).to_contain_text(
                            "Submission and sending are not authorized from this review.")
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply", re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        prepare_button = region.get_by_role(
                            "button", name="Prepare kit for review", exact=True)
                        download_button = region.get_by_role(
                            "button", name="Download Follow-up draft TXT",
                            exact=True)
                        expect(prepare_button).to_be_enabled()
                        expect(download_button).to_be_enabled()

                        failures = [
                            {
                                "label": "tampered bytes",
                                "status": 200,
                                "mime": "text/plain",
                                "body": "TAMPERED_SYNTHETIC_KIT_BYTES",
                            },
                            {
                                "label": "wrong MIME",
                                "status": 200,
                                "mime": "application/json",
                                "body": '{"synthetic":"wrong-mime"}',
                            },
                            {
                                "label": "HTTP failure",
                                "status": 503,
                                "mime": "text/plain",
                                "body": "synthetic unavailable",
                            },
                        ]
                        for failure in failures:
                            next_failure["response"] = {
                                key: failure[key]
                                for key in ("status", "mime", "body")
                            }
                            with page.expect_response(
                                lambda response: (
                                    urlsplit(response.url).path == follow_up_path
                                    and response.request.method == "GET"
                                )
                            ) as observed:
                                download_button.click()
                            response = observed.value
                            self.assertEqual(
                                response.status, failure["status"],
                                failure["label"])
                            self.assertEqual(
                                response.headers.get("content-type", "")
                                .split(";", 1)[0].strip().lower(),
                                failure["mime"],
                                failure["label"],
                            )
                            expect(region.get_by_role("alert")).to_have_text(
                                DOWNLOAD_ERROR)
                            self.assertEqual(
                                len(downloads), 0, failure["label"])
                            expect(prepare_button).to_be_enabled()
                            expect(download_button).to_be_enabled()
                            expect(region.get_by_role("status")).to_contain_text(
                                "Saved kit version 1")
                            self.assertNotIn(
                                "TAMPERED_SYNTHETIC_KIT_BYTES",
                                page.content(),
                                failure["label"],
                            )
                        self.assertEqual(served_failures["count"], 3)
                        self.assertIsNone(next_failure["response"])

                        with page.expect_download() as observed_download:
                            download_button.click()
                        download = observed_download.value
                        self.assertIsNone(download.failure())
                        self.assertEqual(
                            download.suggested_filename,
                            f"follow-up-kit-v{first['manifest_version']}.txt",
                        )
                        content = Path(download.path()).read_bytes()
                        self.assertEqual(
                            hashlib.sha256(content).hexdigest(),
                            follow_up["sha256"]["txt"],
                        )
                        self.assertIn(
                            f"I applied for the {TITLE} position".encode(),
                            content,
                        )
                        expect(region.get_by_role("alert")).to_have_count(0)
                        self.assertEqual(len(downloads), 1)
                        expect(prepare_button).to_be_enabled()
                        expect(download_button).to_be_enabled()

                        follow_attempts = [
                            (method, url)
                            for method, url, _ in local_requests
                            if method == "GET"
                            and urlsplit(url).path == follow_up_path
                        ]
                        self.assertEqual(len(follow_attempts), 4)
                        writes = [
                            (method, urlsplit(url).path, body)
                            for method, url, body in local_requests
                            if method not in {"GET", "HEAD"}
                        ]
                        self.assertEqual(
                            [(method, path) for method, path, _ in writes],
                            [("POST", manifest_path)],
                        )
                        self.assertFalse(writes[0][2])
                        self.assertFalse(any(
                            re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                      urlsplit(url).path, re.IGNORECASE)
                            for _, url, _ in local_requests
                        ))
                        self.assertEqual(external_requests, [])
                        self.assertEqual(page_errors, [])
                    finally:
                        context.close()
                finally:
                    browser.close()

            with self.store.engine.connect() as connection:
                application = connection.execute(select(m.applications).where(
                    m.applications.c.id == APPLICATION_ID)).mappings().one()
                self.assertEqual(application["state"], "PREPARED")
                self.assertIsNone(application["submitted_at"])
                operations = connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == APPLICATION_ID)).all()
                self.assertEqual(operations, [])
                rows = connection.execute(select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == APPLICATION_ID,
                ).order_by(m.application_kit_manifests.c.manifest_version)).mappings().all()
                self.assertEqual([row["manifest_version"] for row in rows], [1])
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=5)
            sock.close()
            self.assertFalse(thread.is_alive(),
                             "Application kit isolated API did not stop")


if __name__ == "__main__":
    unittest.main()
