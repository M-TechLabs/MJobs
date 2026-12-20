"""Browser proof that disabling a company source preserves its durable state."""
import copy
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from fixtures.browser_ports import bound_browser_socket
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.monitoring import configure_monitoring, source_version
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class CompanySourcePauseResume154BrowserTests(unittest.TestCase):
    def test_company_source_pause_resume_preserves_identity_monitoring_and_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'pause-resume.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            save_search_profile(store, {
                "id": "pause-resume-profile",
                "profile_id": "fixture",
                "name": "Pause Resume Fixture",
                "enabled": True,
                "include_titles": ["Engineer"],
                "remote": "ANY",
                "employment_types": [],
                "source_ids": [],
            })
            company_id = identity("public-company-origin", "https://employer.example")
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": company_id,
                    "name": "Pause Resume Fixture Employer",
                    "domain": "",
                })
            source = upsert_company_job_source(
                store,
                company_id=company_id,
                provider="json_feed",
                tenant_identifier=company_id,
                career_url="https://employer.example/careers",
                feed_url="https://employer.example/jobs.json",
                collection_strategy="PUBLIC_JSON",
                confidence=0.45,
                enabled=True,
                discovered_automatically=True,
            )
            initial_source_version = source_version(source)
            monitoring = configure_monitoring(
                store, source["id"], initial_source_version, 0, 3600,
            )
            # This fixture preserves monitoring-configuration review history only;
            # it does not represent a successful source refresh.
            monitoring_history_actions = ("COMPANY_SOURCE_MONITORING_REVIEWED",)
            with store.engine.connect() as connection:
                initial_history_ids = set(connection.execute(
                    select(m.audit.c.id).where(
                        m.audit.c.entity_id == source["id"],
                        m.audit.c.action.in_(monitoring_history_actions),
                    )
                ).scalars())
            self.assertTrue(initial_history_ids)
            initial_monitoring = {
                key: monitoring[key]
                for key in ("source_id", "authorization", "enabled", "poll_interval", "created_at")
            }
            identity_fields = (
                "id", "company_id", "provider", "tenant", "endpoint", "career_url",
                "search_url", "feed_url", "public_api_url", "collection_strategy",
                "collector_source_id",
            )
            initial_identity = {key: source[key] for key in identity_fields}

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
            reopened_store = None
            try:
                with patch.dict(os.environ, environment):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated browser API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = None
                        try:
                            context = browser.new_context(viewport={"width": 1365, "height": 1000})
                            external = []

                            def local_only(route):
                                if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                    external.append(route.request.url)
                                    route.abort()
                                else:
                                    route.continue_()

                            context.route("**/*", local_only)
                            page = context.new_page()
                            with page.expect_response(
                                lambda response: response.request.method == "GET"
                                and response.url.split("?", 1)[0].endswith("/settings")
                            ) as settings_response:
                                page.goto(origin, wait_until="domcontentloaded")
                            settings = settings_response.value.json()
                            self.assertIs(settings["external_submission_enabled"], False)
                            page.locator("#active-profile").select_option("fixture")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            card = page.locator(f'[data-source-id="{source["id"]}"]')
                            expect(card).to_be_visible()
                            expect(card.get_by_role(
                                "button", name="Disable Pause Resume Fixture Employer source", exact=True,
                            )).to_be_enabled()
                            expect(card.locator(".source-monitoring")).to_contain_text("Idle")
                            card.get_by_text("Recent discovery and company notes", exact=True).click()
                            history = card.locator(".company-source-history")
                            expect(history).to_be_visible()
                            # The persisted monitoring-review audit is retained in storage,
                            # but it is not a profile-linked discovery event in this UI.
                            expect(history).to_contain_text("No source-linked activity recorded.")
                            history_before = history.inner_text()

                            with page.expect_response(
                                lambda response: response.request.method == "PUT"
                                and response.url.endswith(f"/company-sources/{source['id']}/enabled")
                            ) as disabled_response:
                                card.get_by_role(
                                    "button", name="Disable Pause Resume Fixture Employer source", exact=True,
                                ).click()
                            self.assertFalse(disabled_response.value.json()["enabled"])
                            expect(card).to_contain_text("Disabled")
                            expect(card.get_by_role(
                                "button", name="Enable Pause Resume Fixture Employer source", exact=True,
                            )).to_be_enabled()
                            expect(card.locator(".source-monitoring")).to_contain_text("Blocked")

                            reopened_store = Store(database_url)
                            with reopened_store.engine.connect() as connection:
                                disabled_source = dict(connection.execute(
                                    select(m.company_sources).where(m.company_sources.c.id == source["id"])
                                ).mappings().one())
                                disabled_monitoring = dict(connection.execute(
                                    select(m.company_source_monitoring).where(
                                        m.company_source_monitoring.c.source_id == source["id"]
                                    )
                                ).mappings().one())
                                disabled_history_ids = set(connection.execute(
                                    select(m.audit.c.id).where(
                                        m.audit.c.entity_id == source["id"],
                                        m.audit.c.action.in_(monitoring_history_actions),
                                    )
                                ).scalars())
                            self.assertFalse(disabled_source["enabled"])
                            self.assertEqual(
                                {key: disabled_source[key] for key in identity_fields},
                                initial_identity,
                            )
                            self.assertEqual(source_version(disabled_source), initial_source_version)
                            self.assertEqual(disabled_monitoring["status"], "BLOCKED")
                            self.assertEqual(
                                {key: disabled_monitoring[key] for key in initial_monitoring},
                                initial_monitoring,
                            )
                            self.assertTrue(initial_history_ids.issubset(disabled_history_ids))

                            disabled_tick = schedule_due_sources(
                                reopened_store, datetime.now(timezone.utc) + timedelta(seconds=5),
                            )
                            self.assertEqual(disabled_tick["company_sources"]["scheduled"], [])

                            with page.expect_response(
                                lambda response: response.request.method == "PUT"
                                and response.url.endswith(f"/company-sources/{source['id']}/enabled")
                            ) as enabled_response:
                                card.get_by_role(
                                    "button", name="Enable Pause Resume Fixture Employer source", exact=True,
                                ).click()
                            self.assertTrue(enabled_response.value.json()["enabled"])
                            expect(card).to_contain_text("Enabled")
                            expect(card.locator(".source-monitoring")).to_contain_text("Idle")
                            self.assertEqual(history.inner_text(), history_before)

                            with reopened_store.engine.connect() as connection:
                                resumed_source = dict(connection.execute(
                                    select(m.company_sources).where(m.company_sources.c.id == source["id"])
                                ).mappings().one())
                                resumed_monitoring = dict(connection.execute(
                                    select(m.company_source_monitoring).where(
                                        m.company_source_monitoring.c.source_id == source["id"]
                                    )
                                ).mappings().one())
                                resumed_history_ids = set(connection.execute(
                                    select(m.audit.c.id).where(
                                        m.audit.c.entity_id == source["id"],
                                        m.audit.c.action.in_(monitoring_history_actions),
                                    )
                                ).scalars())
                            self.assertTrue(resumed_source["enabled"])
                            self.assertEqual(
                                {key: resumed_source[key] for key in identity_fields},
                                initial_identity,
                            )
                            self.assertEqual(source_version(resumed_source), initial_source_version)
                            self.assertEqual(resumed_monitoring["status"], "IDLE")
                            self.assertEqual(
                                {key: resumed_monitoring[key] for key in initial_monitoring},
                                initial_monitoring,
                            )
                            self.assertTrue(initial_history_ids.issubset(resumed_history_ids))

                            resumed_tick = schedule_due_sources(
                                reopened_store, datetime.now(timezone.utc) + timedelta(seconds=5),
                            )
                            scheduled_sources = resumed_tick["company_sources"]["scheduled"]
                            self.assertEqual(len(scheduled_sources), 1, resumed_tick)
                            self.assertEqual(scheduled_sources[0]["source_id"], source["id"])
                            second_resumed_tick = schedule_due_sources(
                                reopened_store, datetime.now(timezone.utc) + timedelta(seconds=6),
                            )
                            self.assertEqual(second_resumed_tick["company_sources"]["scheduled"], [])
                            with reopened_store.engine.connect() as connection:
                                active_refresh_ids = list(connection.execute(select(m.operations.c.id).where(
                                    m.operations.c.kind == "COMPANY_SOURCE_REFRESH",
                                    m.operations.c.entity_id == source["id"],
                                    m.operations.c.state.in_(("QUEUED", "RUNNING")),
                                )).scalars())
                            self.assertEqual(active_refresh_ids, [scheduled_sources[0]["operation_id"]])
                            self.assertEqual(page.locator(".layout").get_attribute("data-operation-mode"), "PERSONAL")
                            page.get_by_role("button", name="Automation", exact=True).click()
                            automation = page.get_by_role("region", name="Automation overview")
                            expect(automation).to_contain_text("External application submission")
                            expect(automation).to_contain_text("OFF")
                            self.assertEqual(external, [])
                        finally:
                            try:
                                if context is not None:
                                    context.close()
                            finally:
                                browser.close()
            finally:
                if reopened_store is not None:
                    reopened_store.engine.dispose()
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated test API must stop")


if __name__ == "__main__":
    unittest.main()
