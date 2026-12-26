"""M9 application detail state copy browser coverage (item 67).

Isolated loopback FastAPI app, disposable synthetic SQLite fixture, headless
Chromium and local-only request routing. Verifies the detail header shows the
mapped, localized application state label while the exact internal state stays
available to machine assertions outside visible text, and that an unrecognized
state falls back to the localized unknown-state label.
"""
from pathlib import Path
import json
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from cli.ui_e2e import application_state_matches, application_state_status
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class ApplicationStateCopyBrowserTests(unittest.TestCase):
    def test_detail_state_label_is_mapped_localized_and_fallback_safe(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-m9-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            job = store.jobs("fixture")[0]
            application_id = prepare(store, job["id"], "fixture", root)
            app = create_app(
                store,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            origin_netloc = urlsplit(origin).netloc
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3)
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            external: list[str] = []
            writes: list[tuple[str, str]] = []
            page_errors: list[str] = []
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated M9 application API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for state, locale, expected_label, override_state, external_report in (
                            ("PREPARED", "en", "Prepared", None, False),
                            ("REVIEW_REQUIRED", "en", "Needs review", None, False),
                            ("DRY_RUN_COMPLETE", "en", "Dry run complete", None, False),
                            ("CONFIRMED", "en", "Confirmed", None, False),
                            ("REVIEW_REQUIRED", "es", "Necesita revisión", None, False),
                            (
                                "REVIEW_REQUIRED",
                                "es",
                                "Estado desconocido",
                                "UNMAPPED_STATE",
                                False,
                            ),
                            ("PREPARED", "en", "Prepared", None, True),
                        ):
                            with store.engine.begin() as connection:
                                connection.execute(
                                    update(m.applications)
                                    .where(m.applications.c.id == application_id)
                                    .values(state=state)
                                )
                            context = browser.new_context(
                                viewport={"width": 1440, "height": 900},
                                color_scheme="light",
                                service_workers="block",
                                locale="es-MX" if locale == "es" else "en-US",
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture');"
                                "localStorage.setItem('mjobs-theme', 'light');"
                                f"localStorage.setItem('mjobs.ui.locale', '{locale}');"
                            )

                            def make_route_handler(override_state, external_report):
                                def local_only(route):
                                    request = route.request
                                    parsed = urlsplit(request.url)
                                    if parsed.netloc != origin_netloc:
                                        external.append(request.url)
                                        route.abort()
                                        return
                                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                        writes.append((request.method, parsed.path))
                                    if (
                                        override_state
                                        and parsed.path
                                        == f"/profiles/fixture/applications/{application_id}"
                                    ):
                                        response = route.fetch()
                                        body = response.json()
                                        body["state"] = override_state
                                        route.fulfill(
                                            response=response,
                                            body=json.dumps(body),
                                            content_type="application/json",
                                        )
                                        return
                                    if (
                                        external_report
                                        and parsed.path
                                        == f"/profiles/fixture/applications/{application_id}/tracking"
                                    ):
                                        response = route.fetch()
                                        body = response.json()
                                        body["status"] = "APPLIED"
                                        body["attribution"] = "EXTERNAL_USER_REPORTED"
                                        body["external_reports"] = [
                                            {
                                                "source": "REFERRAL",
                                                "applied_at": "2026-10-03T09:30:00Z",
                                                "sequence": 1,
                                                "timestamp": "2026-10-03T09:30:00Z",
                                            }
                                        ]
                                        route.fulfill(
                                            response=response,
                                            body=json.dumps(body),
                                            content_type="application/json",
                                        )
                                        return
                                    route.continue_()

                                return local_only

                            context.route(
                                "**/*",
                                make_route_handler(override_state, external_report),
                            )
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.on(
                                "pageerror",
                                lambda error: page_errors.append(str(error)),
                            )
                            page.goto(origin, wait_until="domcontentloaded")
                            nav = page.get_by_role(
                                "navigation",
                                name="Navegación principal"
                                if locale == "es"
                                else "Main navigation",
                            )
                            nav.get_by_role(
                                "button",
                                name=re.compile(r"^Applications|^Solicitudes"),
                            ).click()
                            pipeline = page.get_by_role(
                                "region", name="Application pipeline", exact=True
                            )
                            card = pipeline.get_by_role(
                                "button", name=job["title"], exact=False
                            )
                            expect(card).to_be_visible()
                            card.click()
                            expect(
                                page.get_by_role(
                                    "heading",
                                    name="Application details",
                                    exact=True,
                                )
                            ).to_be_visible()
                            state_status = page.get_by_role(
                                "status", name="Application state", exact=True
                            )
                            if locale == "en" and override_state is None:
                                state_status = application_state_status(
                                    page, state, timeout=10000
                                )
                                self.assertTrue(application_state_matches(page, state))
                            else:
                                expect(state_status).to_have_text(expected_label)
                                expect(state_status).to_have_attribute(
                                    "data-application-state",
                                    override_state or state,
                                )
                            expect(state_status).not_to_have_text(
                                override_state or state
                            )
                            expect(
                                page.locator(".app-detail-status")
                            ).to_contain_text(expected_label)
                            header = page.locator(".app-detail-header")
                            header_lines = [
                                line.strip()
                                for line in header.inner_text().splitlines()
                                if line.strip()
                            ]
                            self.assertEqual(
                                header_lines.count(expected_label), 1, header_lines
                            )
                            status_group = page.locator(".app-detail-status")
                            group_lines = [
                                line.strip()
                                for line in status_group.inner_text().splitlines()
                                if line.strip()
                            ]
                            self.assertEqual(
                                group_lines.count(expected_label), 1, group_lines
                            )
                            header_snapshot = header.aria_snapshot()
                            self.assertEqual(
                                header_snapshot.count(expected_label), 1, header_snapshot
                            )
                            self.assertIn(
                                f'status "Application state": {expected_label}',
                                header_snapshot,
                            )
                            first_chip = page.locator(
                                ".app-detail-status > .status-chip:first-child"
                            )
                            if override_state is None:
                                expect(first_chip).to_be_visible()
                                self.assertEqual(first_chip.inner_text().strip(), "")
                                self.assertEqual(first_chip.locator("svg").count(), 1)
                            else:
                                expect(first_chip).to_be_hidden()
                            if external_report:
                                expect(
                                    status_group.get_by_text(
                                        "Externally reported", exact=True
                                    )
                                ).to_be_visible()
                                self.assertEqual(
                                    status_group.locator(":scope > .status-chip").count(), 2
                                )
                            else:
                                self.assertEqual(
                                    status_group.locator(":scope > .status-chip").count(), 1
                                )
                            self.assertIn(
                                f"{state} · documents v1",
                                pipeline.inner_text(),
                            )
                            kit_region = page.get_by_role(
                                "region", name="Application kit review", exact=True
                            )
                            expect(kit_region).to_be_visible()
                            expect(
                                kit_region.get_by_role(
                                    "button",
                                    name="Prepare kit for review",
                                    exact=True,
                                )
                            ).to_be_visible()
                            context.close()
                    finally:
                        browser.close()
                self.assertEqual(external, [], external)
                self.assertEqual(page_errors, [], page_errors)
                self.assertEqual(writes, [], writes)
            finally:
                server.should_exit = True
                try:
                    thread.join(timeout=10)
                finally:
                    sock.close()
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
