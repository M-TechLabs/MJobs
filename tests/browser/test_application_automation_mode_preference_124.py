"""Mounted FIXTURE browser proof for application-scoped mode preferences."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationAutomationModePreferenceBrowserTests(unittest.TestCase):
    def test_normal_application_pipeline_saves_scoped_assisted_preference_without_submission(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-automation-mode-124-browser-") as temporary, ExitStack() as resources:
            root = Path(temporary)
            database_url = f"sqlite:///{(root / 'mode-browser.db').as_posix()}"
            store = Store(database_url)
            resources.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other-profile", "name": "Other synthetic applicant",
                                "email": "other@example.invalid"})
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            application_id = prepare(store, job["id"], "fixture", root)
            path = f"/profiles/fixture/applications/{application_id}/automation-mode"

            application_before = store.application(application_id)
            with store.engine.connect() as connection:
                attempts_before = connection.execute(select(func.count()).select_from(
                    m.attempts).where(m.attempts.c.application_id == application_id)).scalar_one()
                operations_before = connection.execute(select(func.count()).select_from(
                    m.operations)).scalar_one()
                applications_before = connection.execute(select(func.count()).select_from(
                    m.applications)).scalar_one()
            self.assertEqual(application_before["state"], "PREPARED")
            self.assertEqual(attempts_before, 0)

            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            resources.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True,
            )

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "Isolated automation-mode API did not stop")

            resources.callback(stop_server)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated automation-mode API did not start")
                time.sleep(0.02)

            external_requests = []
            unexpected_writes = []
            mode_writes = []
            page_errors = []
            with sync_playwright() as playwright, ExitStack() as browser_resources:
                browser = playwright.chromium.launch(headless=True)
                browser_resources.callback(browser.close)
                context = browser.new_context(service_workers="block")
                browser_resources.callback(context.close)

                def local_only(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    if parsed.netloc != urlsplit(origin).netloc:
                        external_requests.append((request.method, request.url))
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        if request.method != "PUT" or parsed.path != path:
                            unexpected_writes.append((request.method, parsed.path))
                            route.abort()
                            return
                        mode_writes.append(request.post_data_json)
                    route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.goto(origin, wait_until="domcontentloaded")
                page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                page.reload(wait_until="domcontentloaded")
                expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                navigate_to_tab(page, "Applications")
                pipeline = page.get_by_role("region", name="Application pipeline", exact=True)
                card = pipeline.get_by_role("button", name=f"{job['company']} {job['title']}", exact=True)
                expect(card).to_be_visible()
                card.click()

                page.get_by_role(
                    "button", name="Advanced preparation", exact=True
                ).click()
                preference = page.get_by_role("region", name="Application automation preference", exact=True)
                mode = preference.get_by_label("Preferred application mode", exact=True)
                expect(mode).to_have_value("")
                expect(preference).to_contain_text("No automation mode preference is saved.")
                automatic = mode.locator("option[value='AUTO_SUBMIT']")
                expect(automatic).to_be_disabled()
                expect(preference).to_contain_text(
                    "Auto-submit is unavailable in MJobs 1.0.")
                expect(preference).to_contain_text("Greenhouse, Lever and Ashby")
                expect(preference).to_contain_text("80/100")
                expect(preference).to_contain_text("96/100")
                expect(preference).to_contain_text("submit it yourself")
                expect(preference).to_contain_text("This setting saves your preference.")

                mode.select_option("ASSISTED")
                with page.expect_response(lambda response:
                        response.request.method == "PUT" and urlsplit(response.url).path == path) as saved:
                    preference.get_by_role("button", name="Save preference", exact=True).click()
                self.assertEqual(saved.value.status, 200, saved.value.text())
                self.assertEqual(saved.value.json()["mode"], "ASSISTED")
                self.assertEqual(saved.value.json()["revision"], 1)
                expect(preference).to_contain_text("Preference saved.")
                expect(mode).to_have_value("ASSISTED")

                foreign_path = f"/profiles/other-profile/applications/{application_id}/automation-mode"
                foreign = page.evaluate("async path => { const r = await fetch(path); return r.status; }",
                                        foreign_path)
                self.assertEqual(foreign, 404)
                self.assertEqual(store.application(application_id), application_before)
                with store.engine.connect() as connection:
                    self.assertEqual(connection.execute(select(func.count()).select_from(
                        m.attempts).where(m.attempts.c.application_id == application_id)).scalar_one(),
                        attempts_before)
                    self.assertEqual(connection.execute(select(func.count()).select_from(
                        m.operations)).scalar_one(), operations_before)
                    self.assertEqual(connection.execute(select(func.count()).select_from(
                        m.applications)).scalar_one(), applications_before)
                    changes = connection.execute(select(m.application_automation_mode_changes).where(
                        m.application_automation_mode_changes.c.profile_id == "fixture",
                        m.application_automation_mode_changes.c.application_id == application_id,
                    )).mappings().all()
                    self.assertEqual(len(changes), 1)
                    self.assertEqual(changes[0]["mode"], "ASSISTED")
                    self.assertEqual(changes[0]["revision"], 1)

                page.reload(wait_until="domcontentloaded")
                navigate_to_tab(page, "Applications")
                pipeline = page.get_by_role("region", name="Application pipeline", exact=True)
                pipeline.get_by_role("button", name=f"{job['company']} {job['title']}", exact=True).click()
                page.get_by_role(
                    "button", name="Advanced preparation", exact=True
                ).click()
                persisted = page.get_by_role("region", name="Application automation preference", exact=True)
                expect(persisted.get_by_label("Preferred application mode", exact=True)).to_have_value("ASSISTED")
                expect(persisted).to_contain_text(
                    "Auto-submit is unavailable in MJobs 1.0.")
                expect(page.get_by_role("region", name="Application pipeline", exact=True)).to_be_visible()
                self.assertEqual(external_requests, [])
                self.assertEqual(unexpected_writes, [])
                self.assertEqual(len(mode_writes), 1)
                self.assertEqual(mode_writes[0]["mode"], "ASSISTED")
                self.assertEqual(mode_writes[0]["expected_revision"], 0)
                self.assertTrue(mode_writes[0]["request_id"])
                self.assertEqual(page_errors, [])

            resources.close()
            reopened = Store(database_url)
            try:
                api = create_app(reopened, "http://127.0.0.1:1", root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                from fastapi.testclient import TestClient
                with TestClient(api) as client:
                    readback = client.get(path)
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["mode"], "ASSISTED")
                self.assertEqual(readback.json()["revision"], 1)
                self.assertFalse(readback.json()["external_submission_enabled"])
            finally:
                reopened.engine.dispose()
