"""Connected browser witness for issue #465 one-click prepare rejection and recovery.

Runs the built web UI and real local API on an isolated temporary SQLite
database with synthetic records and loopback-only routing. A transient server
failure while preparing shows the fixed safe alert, leaves no false persisted
kit, keeps review-only controls available, and a retry creates version 1. A
later failure preserves the already loaded immutable version, and an
idempotent retry clears the alert without duplicating the manifest.
"""
from copy import deepcopy
import json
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
from packages.persistence.store import Store, upsert
from sqlalchemy import select
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
JOB_ID = "kit-465-prepare-recovery-job"
COMPANY_ID = "kit-465-prepare-recovery-company"
ROUTE_ID = "kit-465-prepare-recovery-route"
APPLICATION_ID = "kit-465-prepare-recovery-app"
TITLE = "Synthetic Kit Prepare Recovery Engineer"
PREPARE_ERROR = "The application kit could not be prepared. Try again."
PRIVATE_FAILURE = "PRIVATE_SYNTHETIC_PREPARE_FAILURE"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationKitPrepareRecovery465BrowserTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory(
            prefix="mjobs-application-kit-prepare-recovery-465-")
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
                "requisition": "kit-465-prepare-recovery",
                "title": TITLE,
                "description": "Synthetic role for prepare failure recovery.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "fixture",
                "tenant": "kit-465-prepare-recovery",
                "requisition": "kit-465-prepare-recovery",
                "url": "https://jobs.example.test/kit-465-prepare-recovery",
            })
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id=JOB_ID,
                route_id=ROUTE_ID,
                profile_id=PROFILE_ID,
                profile_version=self.version,
                state="PREPARED",
                target="REAL",
                fact_ids=[],
                trace=[],
                created_at="2026-12-27T00:00:00Z",
            ))

    def tearDown(self):
        self.store.engine.dispose()
        self._directory.cleanup()

    def _kit_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.application_kit_manifests).where(
                    m.application_kit_manifests.c.application_id == APPLICATION_ID,
                ).order_by(m.application_kit_manifests.c.manifest_version)
            ).mappings()]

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

    def _download_manifest(self, page, region):
        with page.expect_download() as observed:
            region.get_by_role(
                "button", name="Download kit manifest", exact=True).click()
        download = observed.value
        self.assertIsNone(download.failure())
        self.assertEqual(
            download.suggested_filename, "application-kit-manifest-v1.json")
        return Path(download.path()).read_text(encoding="utf-8")

    def test_prepare_failures_show_fixed_alert_preserve_review_only_and_retry(
            self):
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
            manifest_path = (
                f"/profiles/{PROFILE_ID}/applications/"
                f"{APPLICATION_ID}/application-kit-manifest")
            fail_next = {"count": 0}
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
                                    (request.method, parsed.netloc,
                                     parsed.path))
                                route.abort()
                                return
                            local_requests.append(
                                (request.method, request.url,
                                 request.post_data))
                            if (fail_next["count"] > 0
                                    and request.method == "POST"
                                    and parsed.path == manifest_path):
                                fail_next["count"] -= 1
                                served_failures["count"] += 1
                                route.fulfill(
                                    status=503,
                                    headers={"Content-Type": "application/json"},
                                    body=json.dumps({"detail": PRIVATE_FAILURE}),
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
                        prepare_button = region.get_by_role(
                            "button", name="Prepare kit for review", exact=True)
                        expect(prepare_button).to_be_enabled()
                        expect(region).not_to_contain_text("Saved kit version")
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply",
                                                re.IGNORECASE),
                            ).count(),
                            0,
                        )

                        fail_next["count"] = 1
                        with page.expect_response(
                            lambda response: (
                                urlsplit(response.url).path == manifest_path
                                and response.request.method == "POST"
                            )
                        ) as failed_info:
                            prepare_button.click()
                        failed_response = failed_info.value
                        self.assertEqual(failed_response.status, 503)
                        expect(region.get_by_role("alert")).to_have_text(
                            PREPARE_ERROR)
                        expect(prepare_button).to_be_enabled()
                        expect(region).not_to_contain_text("Saved kit version")
                        expect(region.get_by_role(
                            "button", name="Download kit manifest",
                            exact=True)).to_have_count(0)
                        self.assertNotIn(PRIVATE_FAILURE, region.inner_text())
                        self.assertNotIn(PRIVATE_FAILURE, page.content())
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply",
                                                re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        self.assertEqual(self._kit_rows(), [])

                        with page.expect_response(
                            lambda response: (
                                urlsplit(response.url).path == manifest_path
                                and response.request.method == "POST"
                            )
                        ) as created_info:
                            prepare_button.click()
                        created_response = created_info.value
                        self.assertEqual(created_response.status, 200)
                        created = created_response.json()
                        self.assertEqual(created["manifest_version"], 1)
                        self.assertEqual(created["application_id"], APPLICATION_ID)
                        self.assertEqual(created["mode"], "PREPARATION_ONLY")
                        self.assertIs(created["submission_authorized"], False)
                        self.assertIs(created["send_authorized"], False)
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        expect(region.get_by_role("alert")).to_have_count(0)
                        expect(prepare_button).to_be_enabled()
                        expect(region.get_by_role(
                            "button", name="Download kit manifest",
                            exact=True)).to_be_enabled()
                        self.assertEqual(
                            region.get_by_role(
                                "button",
                                name=re.compile("submit|send|apply",
                                                re.IGNORECASE),
                            ).count(),
                            0,
                        )
                        first_text = self._download_manifest(page, region)
                        self.assertEqual(json.loads(first_text), created)
                        self.assertEqual(len(downloads), 1)
                        rows = self._kit_rows()
                        self.assertEqual(
                            [row["manifest_version"] for row in rows], [1])

                        fail_next["count"] = 1
                        with page.expect_response(
                            lambda response: (
                                urlsplit(response.url).path == manifest_path
                                and response.request.method == "POST"
                            )
                        ) as second_failed_info:
                            prepare_button.click()
                        self.assertEqual(second_failed_info.value.status, 503)
                        expect(region.get_by_role("alert")).to_have_text(
                            PREPARE_ERROR)
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        expect(prepare_button).to_be_enabled()
                        self.assertEqual(
                            json.loads(self._download_manifest(page, region)),
                            created,
                        )
                        self.assertEqual(len(downloads), 2)
                        self.assertEqual(len(self._kit_rows()), 1)

                        with page.expect_response(
                            lambda response: (
                                urlsplit(response.url).path == manifest_path
                                and response.request.method == "POST"
                            )
                        ) as repeated_info:
                            prepare_button.click()
                        repeated_response = repeated_info.value
                        self.assertEqual(repeated_response.status, 200)
                        repeated = repeated_response.json()
                        self.assertEqual(repeated, created)
                        expect(region.get_by_role("alert")).to_have_count(0)
                        expect(region.get_by_role("status")).to_contain_text(
                            "Saved kit version 1")
                        self.assertEqual(
                            [row["manifest_version"]
                             for row in self._kit_rows()], [1])
                        self.assertEqual(served_failures["count"], 2)
                        self.assertEqual(external_requests, [])
                        self.assertEqual(page_errors, [])
                        writes = [
                            (method, urlsplit(url).path, body)
                            for method, url, body in local_requests
                            if method not in {"GET", "HEAD"}
                        ]
                        self.assertEqual(
                            [(method, path) for method, path, _ in writes],
                            [("POST", manifest_path)] * 4,
                        )
                        self.assertTrue(all(body is None for _, _, body in writes))
                        self.assertFalse(any(
                            re.search(r"/(submit|send|apply)(?:/|$|\?)",
                                      urlsplit(url).path, re.IGNORECASE)
                            for _, url, _ in local_requests
                        ))
                    finally:
                        context.close()
                finally:
                    browser.close()

            rows = self._kit_rows()
            self.assertEqual([row["manifest_version"] for row in rows], [1])
            with self.store.engine.connect() as connection:
                audits = connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == APPLICATION_ID,
                    m.audit.c.action == "APPLICATION_KIT_PREPARED",
                )).mappings().all()
                self.assertEqual(
                    [row["payload"]["manifest_version"] for row in audits], [1])
                application = connection.execute(select(m.applications).where(
                    m.applications.c.id == APPLICATION_ID)).mappings().one()
                self.assertEqual(application["state"], "PREPARED")
                self.assertIsNone(application["submitted_at"])
                operations = connection.execute(select(m.operations).where(
                    m.operations.c.entity_id == APPLICATION_ID)).all()
                self.assertEqual(operations, [])
        finally:
            server.should_exit = True
            if thread.ident is not None:
                thread.join(timeout=5)
            sock.close()
            self.assertFalse(thread.is_alive(),
                             "Application kit isolated API did not stop")


if __name__ == "__main__":
    unittest.main()
