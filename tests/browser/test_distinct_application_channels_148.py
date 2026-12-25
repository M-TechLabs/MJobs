"""Connected headless browser E2E for MJ-REQ-148 distinct application channels."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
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
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]
LEVER_REQUISITION = "123e4567-e89b-12d3-a456-426614174000"


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class DistinctApplicationChannelsBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-distinct-channels-148-browser-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'distinct-channels-148.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.profile = deepcopy(PROFILE)
        self.store.save_profile(self.profile)
        self.company_id = "company-148-browser"
        self.job_id = identity("distinct-channels-148-browser", "platform-engineer")
        self.route_gh = "route-gh-148-browser"
        self.route_lever = "route-lever-148-browser"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id,
                "name": "Distinct Channel Co",
                "domain": "acme.test",
            })
            upsert(connection, m.company_domains, {
                "id": "domain-148-browser",
                "company_id": self.company_id,
                "domain": "acme.test",
                "verified": True,
                "confidence": 1.0,
                "verification_method": "MANUAL",
                "first_seen_at": "2026-01-01T00:00:00Z",
                "evidence": ["https://acme.test"],
            })
            for tenant_id, provider, tenant in (
                ("tenant-gh-148-browser", "greenhouse", "acme"),
                ("tenant-lever-148-browser", "lever", "global:acme"),
            ):
                upsert(connection, m.company_ats_tenants, {
                    "id": tenant_id,
                    "company_id": self.company_id,
                    "provider": provider,
                    "tenant_identifier": tenant,
                    "organization_identifier": tenant,
                    "board_identifier": tenant,
                    "confidence": 0.95,
                    "evidence": [f"https://{provider}.example/{tenant}"],
                    "first_seen_at": "2026-01-01T00:00:00Z",
                    "last_seen_at": "2026-01-01T00:00:00Z",
                })
            upsert(connection, m.jobs, {
                "id": self.job_id,
                "company_id": self.company_id,
                "requisition": "424242",
                "title": "Platform Engineer 148",
                "description": "Build synthetic Python and SQL services.",
                "skills": ["Python", "SQL"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            for route_id, provider, tenant, requisition, url in (
                (
                    self.route_gh,
                    "greenhouse",
                    "acme",
                    "424242",
                    "https://job-boards.greenhouse.io/acme/jobs/424242",
                ),
                (
                    self.route_lever,
                    "lever",
                    "global:acme",
                    LEVER_REQUISITION,
                    f"https://jobs.lever.co/acme/{LEVER_REQUISITION.upper()}/apply",
                ),
            ):
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": self.job_id,
                    "company_id": self.company_id,
                    "provider": provider,
                    "tenant": tenant,
                    "requisition": requisition,
                    "url": url,
                })
        verify_job_company(self.store, self.store.job(self.job_id))
        self.env = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _start_server(self):
        app = create_app(
            self.store,
            "http://127.0.0.1:1",
            ROOT,
            "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [sock]},
            daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                sock.close()
                self.fail("Isolated distinct-channels API did not start")
            time.sleep(0.02)

        def shutdown():
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()

        self.addCleanup(shutdown)
        return origin

    def _wait_for_queued_operation(self, expected_route_mode):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.store.engine.connect() as connection:
                ops = connection.execute(
                    select(m.operations).where(m.operations.c.kind == "PREPARE")
                ).mappings().all()
            if ops:
                operation = ops[0]
                params = operation["params"]
                if isinstance(params, str):
                    params = json.loads(params)
                self.assertEqual(params.get("route_mode"), expected_route_mode)
                return operation["id"]
            time.sleep(0.05)
        self.fail("Timed out waiting for queued PREPARE_APPLICATION operation")

    def _execute_prepare_operation(self, operation_id):
        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("Preparation must never submit"),
        ):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        return result

    def _launch_local_page(self, playwright, origin):
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        external, errors, application_posts, match_posts = [], [], [], []

        def local_only(route):
            parsed = urlsplit(route.request.url)
            if parsed.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            if route.request.method == "POST" and parsed.path == "/applications":
                application_posts.append(route.request.post_data_json)
            if route.request.method == "POST" and parsed.path == "/matches":
                match_posts.append(route.request.post_data_json)
            route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        page.get_by_label("Active profile", exact=True).select_option(str(self.profile["id"]))
        return browser, page, external, errors, application_posts, match_posts

    def _expected_channel_label(self, route_id):
        if route_id == self.route_gh:
            return "Channel: Greenhouse · acme"
        return "Channel: Lever · global:acme"

    def test_default_single_channel_policy_shows_one_channel_on_list_and_board(self):
        origin = self._start_server()
        with sync_playwright() as playwright:
            browser, page, external, errors, application_posts, _ = (
                self._launch_local_page(playwright, origin)
            )
            try:
                navigate_to_tab(page, "Profile")
                policy_select = page.locator("#application-channel-policy")
                expect(policy_select).to_be_visible()
                expect(policy_select).to_have_value("SINGLE_APPLICATION")
                expect(
                    page.get_by_label("Application channel policy", exact=True)
                ).to_contain_text("This preference never submits an application.")

                navigate_to_tab(page, "Jobs")
                page.get_by_role("button", name=re.compile("Platform Engineer 148")).click()
                with page.expect_response(
                    lambda response: (
                        response.request.method == "POST"
                        and urlsplit(response.url).path == "/applications"
                    )
                ) as app_resp_info:
                    page.get_by_role("button", name="Apply via Distinct Routes (2)").click()
                app_resp = app_resp_info.value
                self.assertEqual(
                    app_resp.status, 202, f"POST /applications returned {app_resp.status}: {app_resp.text()}"
                )
                operation_id = self._wait_for_queued_operation("ALL_DISTINCT")
                self._execute_prepare_operation(operation_id)

                with self.store.engine.connect() as connection:
                    applications = connection.execute(select(m.applications)).mappings().all()
                    attempts = connection.execute(select(m.attempts)).mappings().all()
                self.assertEqual(len(applications), 1)
                self.assertEqual(len(attempts), 0)
                self.assertEqual(len(application_posts), 1)
                self.assertEqual(application_posts[0]["route_mode"], "ALL_DISTINCT")

                expected_label = self._expected_channel_label(applications[0]["route_id"])
                other_label = (
                    "Channel: Lever · global:acme"
                    if applications[0]["route_id"] == self.route_gh
                    else "Channel: Greenhouse · acme"
                )

                navigate_to_tab(page, "Applications")
                list_btn = page.get_by_role("button", name="List view", exact=True)
                expect(list_btn).to_have_attribute("aria-pressed", "true")
                list_channels = page.locator(".app-ledger-channel")
                expect(list_channels).to_have_count(1)
                expect(list_channels.first).to_have_text(expected_label)
                expect(page.locator("body")).not_to_contain_text(other_label)

                board_btn = page.get_by_role("button", name="Board view", exact=True)
                board_btn.click()
                expect(board_btn).to_have_attribute("aria-pressed", "true")
                board_channels = page.locator(".app-ledger-channel")
                expect(board_channels).to_have_count(1)
                expect(board_channels.first).to_have_text(expected_label)
                expect(page.locator("body")).not_to_contain_text(other_label)
            finally:
                browser.close()
            self.assertEqual(external, [])
            self.assertEqual(errors, [])

    def test_opt_in_separate_channels_shows_both_labels_on_list_and_board(self):
        origin = self._start_server()
        with sync_playwright() as playwright:
            browser, page, external, errors, application_posts, match_posts = (
                self._launch_local_page(playwright, origin)
            )
            try:
                navigate_to_tab(page, "Profile")
                policy_select = page.locator("#application-channel-policy")
                expect(policy_select).to_be_visible()
                expect(policy_select).to_have_value("SINGLE_APPLICATION")
                policy_select.select_option("SEPARATE_APPLICATIONS")
                expect(policy_select).to_have_value("SEPARATE_APPLICATIONS")
                with page.expect_response(
                    lambda response: (
                        response.request.method == "PUT"
                        and urlsplit(response.url).path == "/profiles"
                        and response.status == 200
                    )
                ):
                    page.get_by_role("button", name="Save profile", exact=True).click()

                page.reload(wait_until="domcontentloaded")
                page.get_by_label("Active profile", exact=True).select_option(str(self.profile["id"]))
                navigate_to_tab(page, "Profile")
                expect(page.locator("#application-channel-policy")).to_have_value(
                    "SEPARATE_APPLICATIONS"
                )
                saved = self.store.profile(str(self.profile["id"]))
                self.assertEqual(
                    saved["preferences"]["application_channel_policy"],
                    "SEPARATE_APPLICATIONS",
                )
                self.assertEqual(match_posts, [])

                navigate_to_tab(page, "Jobs")
                page.get_by_role("button", name=re.compile("Platform Engineer 148")).click()
                with page.expect_response(
                    lambda response: (
                        response.request.method == "POST"
                        and urlsplit(response.url).path == "/applications"
                    )
                ) as app_resp_info:
                    page.get_by_role("button", name="Apply via Distinct Routes (2)").click()
                app_resp = app_resp_info.value
                self.assertEqual(
                    app_resp.status, 202, f"POST /applications returned {app_resp.status}: {app_resp.text()}"
                )
                operation_id = self._wait_for_queued_operation("ALL_DISTINCT")
                self._execute_prepare_operation(operation_id)

                with self.store.engine.connect() as connection:
                    applications = connection.execute(select(m.applications)).mappings().all()
                    attempts = connection.execute(select(m.attempts)).mappings().all()
                self.assertEqual(len(applications), 2)
                self.assertEqual(
                    {row["route_id"] for row in applications},
                    {self.route_gh, self.route_lever},
                )
                self.assertEqual(len(attempts), 0)
                self.assertEqual(len(application_posts), 1)
                self.assertEqual(application_posts[0]["route_mode"], "ALL_DISTINCT")

                expected_labels = [
                    "Channel: Greenhouse · acme",
                    "Channel: Lever · global:acme",
                ]

                navigate_to_tab(page, "Applications")
                list_btn = page.get_by_role("button", name="List view", exact=True)
                expect(list_btn).to_have_attribute("aria-pressed", "true")
                list_channels = page.locator(".app-ledger-channel")
                expect(list_channels).to_have_count(2)
                self.assertEqual(
                    sorted(list_channels.all_text_contents()),
                    expected_labels,
                )

                board_btn = page.get_by_role("button", name="Board view", exact=True)
                board_btn.click()
                expect(board_btn).to_have_attribute("aria-pressed", "true")
                board_channels = page.locator(".app-ledger-channel")
                expect(board_channels).to_have_count(2)
                self.assertEqual(
                    sorted(board_channels.all_text_contents()),
                    expected_labels,
                )
            finally:
                browser.close()
            self.assertEqual(external, [])
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
