"""Synthetic loopback route-remount regression for shared company pause writes (Refs #154)."""
import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

import apps.api.company_pause as company_pause_api
from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.audit_history import record_company_discovered
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


def _table_rows(store, table):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(
            select(table).order_by(table.c.id)
        ).mappings()]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CompanyPauseAutomationRemount154BrowserTests(unittest.TestCase):
    def test_route_remount_keeps_pending_shared_write_disabled_and_reloads_peer(self):
        temp = tempfile.TemporaryDirectory(prefix="mjobs-company-pause-remount-154-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database_url = f"sqlite:///{(root / 'company-pause-remount.db').as_posix()}"
        store = Store(database_url)
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(copy.deepcopy(PROFILE))
        store.save_profile({
            **copy.deepcopy(PROFILE),
            "id": "peer-154",
            "name": "Peer Synthetic Applicant",
            "email": "peer@example.test",
            "facts": [dict(fact) for fact in PROFILE["facts"]],
            "answers": [dict(answer) for answer in PROFILE["answers"]],
        })
        target_company_id = identity("public-company-origin", "https://employer.example")
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=target_company_id, name="Pause Automation Fixture Employer", domain="",
            ))
        source = upsert_company_job_source(
            store, company_id=target_company_id, provider="json_feed",
            tenant_identifier=target_company_id,
            career_url="https://employer.example/careers",
            feed_url="https://employer.example/jobs.json",
            collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
            discovered_automatically=True, profile_id="fixture",
        )
        configure_monitoring(store, source["id"], source_version(source), 0, 3600)
        with store.engine.begin() as connection:
            record_company_discovered(connection, "peer-154", target_company_id)
        baseline_sources = _table_rows(store, m.company_sources)
        baseline_monitoring = _table_rows(store, m.company_source_monitoring)

        environment = {
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            "MJOBS_MOCK_ORIGIN": "",
        }
        app = create_app(
            store, "http://127.0.0.1:1", root / "outputs",
            redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        client = httpx.Client(base_url=origin, timeout=5.0, trust_env=False)
        put_started = threading.Event()
        release_put = threading.Event()
        original_pause_company = company_pause_api.pause_company

        def delayed_pause_company(store_arg, company_id, *, reason=None, expected_revision=None):
            if company_id == target_company_id:
                put_started.set()
                if not release_put.wait(10):
                    raise RuntimeError("delayed pause PUT was not released")
            return original_pause_company(
                store_arg, company_id, reason=reason, expected_revision=expected_revision,
            )

        try:
            with patch.object(
                company_pause_api, "pause_company", side_effect=delayed_pause_company,
            ), patch.dict(os.environ, environment):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated loopback API did not start")
                    time.sleep(0.02)
                self.assertIs(
                    client.get("/settings").json()["external_submission_enabled"], False,
                )

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        external = []
                        pause_requests = []

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()

                        def record_pause_request(request):
                            if "/pause" in urlsplit(request.url).path:
                                pause_requests.append({
                                    "method": request.method,
                                    "url": request.url,
                                    "body": request.post_data,
                                })

                        page.on("request", record_pause_request)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        page.get_by_role("button", name="Automation", exact=True).click()
                        automation = page.get_by_role("region", name="Automation overview")
                        expect(automation).to_be_visible()
                        expect(automation).to_contain_text("External submission OFF")
                        table = automation.get_by_role("table", name="Company discovery schedule")
                        target_rows = table.get_by_role("row").filter(
                            has_text="Pause Automation Fixture Employer")
                        expect(target_rows).to_have_count(1)
                        pause_button = target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer")
                        expect(pause_button).to_be_enabled()
                        pause_button.click()
                        self.assertTrue(put_started.wait(5), "delayed PUT did not reach the service")
                        expect(target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer",
                        )).to_be_disabled()
                        expect(target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer",
                        )).to_have_attribute("aria-busy", "true")

                        page.get_by_role("button", name="Jobs", exact=True).click()
                        expect(page.get_by_role("region", name="Automation overview")).to_have_count(0)
                        page.locator("#active-profile").select_option("peer-154")
                        page.get_by_role("button", name="Automation", exact=True).click()
                        automation = page.get_by_role("region", name="Automation overview")
                        expect(automation).to_be_visible()
                        table = automation.get_by_role("table", name="Company discovery schedule")
                        target_rows = table.get_by_role("row").filter(
                            has_text="Pause Automation Fixture Employer")
                        expect(target_rows).to_have_count(1)
                        expect(target_rows.first).to_contain_text("Enabled")
                        peer_button = target_rows.first.get_by_role(
                            "button", name="Pause all automation for Pause Automation Fixture Employer")
                        expect(peer_button).to_be_disabled()
                        expect(peer_button).to_have_attribute("aria-busy", "true")

                        # Deliberately invoke the peer action while the original shared
                        # write is still pending; the guard must not issue a second PUT.
                        peer_button.evaluate(
                            "(el) => { el.disabled = false; "
                            "el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true})); }"
                        )
                        page.evaluate("() => new Promise(resolve => setTimeout(resolve, 100))")
                        first_put_url = f"{origin}/profiles/fixture/companies/{target_company_id}/pause"
                        pending_puts = [
                            row for row in pause_requests if row["method"] == "PUT"
                        ]
                        self.assertEqual(len(pending_puts), 1)
                        self.assertEqual(pending_puts[0]["url"], first_put_url)
                        self.assertEqual(json.loads(pending_puts[0]["body"]), {
                            "paused": True, "expected_revision": 0,
                        })
                        self.assertTrue(put_started.is_set())

                        release_put.set()
                        peer_path = f"/profiles/peer-154/companies/{target_company_id}/pause"
                        expect(target_rows.first).to_contain_text("Company paused")
                        expect(target_rows.first).to_contain_text("PAUSED")
                        expect(table.locator('[role="alert"]')).to_have_count(0)
                        expect(target_rows.first).not_to_contain_text("could not be confirmed")
                        resume = target_rows.first.get_by_role(
                            "button", name="Resume all automation for Pause Automation Fixture Employer")
                        expect(resume).to_be_enabled()
                        puts = [row for row in pause_requests if row["method"] == "PUT"]
                        self.assertEqual(len(puts), 1)
                        self.assertEqual(json.loads(puts[0]["body"]), {
                            "paused": True, "expected_revision": 0,
                        })
                        peer_gets = [
                            row for row in pause_requests
                            if row["method"] == "GET" and row["url"].endswith(peer_path)
                        ]
                        self.assertGreaterEqual(len(peer_gets), 2)
                        self.assertEqual(client.get(peer_path).json()["paused"], True)
                        self.assertEqual(client.get(peer_path).json()["revision"], 1)

                        with page.expect_response(
                            lambda response: response.request.method == "PUT"
                            and response.url.endswith(peer_path)
                        ) as resumed_info:
                            resume.click()
                        resumed_body = resumed_info.value.json()
                        self.assertIs(resumed_body["paused"], False)
                        self.assertEqual(resumed_body["revision"], 2)
                        expect(target_rows.first).to_contain_text("Enabled")
                        self.assertEqual(
                            [json.loads(row["body"]) for row in pause_requests
                             if row["method"] == "PUT"],
                            [
                                {"paused": True, "expected_revision": 0},
                                {"paused": False, "expected_revision": 1},
                            ],
                        )
                        self.assertEqual(_table_rows(store, m.company_sources), baseline_sources)
                        self.assertEqual(
                            _table_rows(store, m.company_source_monitoring), baseline_monitoring,
                        )
                        self.assertEqual(external, [])
                    finally:
                        release_put.set()
                        try:
                            if context is not None:
                                context.close()
                        finally:
                            browser.close()
        finally:
            release_put.set()
            client.close()
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            self.assertFalse(thread.is_alive(), "Isolated loopback API must stop")


if __name__ == "__main__":
    unittest.main()
