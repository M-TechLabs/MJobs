"""Connected browser witness for the company intelligence workspace panel (#391).

Drives GET /profiles/{profile_id}/companies/{company_id}/workspace through the
normal create_app wiring using a fictional PERSONAL SQLite fixture. Only
loopback browser traffic is allowed; optional visual captures are saved when
MJOBS_SCREENSHOT_DIR is set.
"""
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.tracking.applications import set_application_pipeline_status
from services.tracking.companies import add_company_note
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
COMPANY_ID = "workspace-synthetic"
COMPANY_NAME = "Synthetic Workspace Systems"
COMPANY_DOMAIN = "workspace-synthetic.example"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CompanyIntelligenceWorkspaceConnectedTests(unittest.TestCase):
    def test_workspace_composition_lazy_loads_and_shows_provenance(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-workspace-391-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'workspace.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("PERSONAL")
                profile_version = store.save_profile(deepcopy(PROFILE))
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": COMPANY_ID, "name": COMPANY_NAME, "domain": "",
                    })
                    upsert(connection, m.jobs, {
                        "id": "ws-job-1", "company_id": COMPANY_ID,
                        "requisition": "ws-req-1", "title": "Synthetic Platform Lead",
                        "description": "Build fictional internal reliability tooling.",
                        "skills": ["python"], "location": "Remote",
                        "remote_type": "REMOTE", "attributes": {},
                    })
                    upsert(connection, m.matches, {
                        "id": "ws-match-1", "job_id": "ws-job-1",
                        "profile_id": "fixture", "profile_version": profile_version,
                        "score": 82.5,
                        "missing": ["Terraform"],
                        "components": {"skills": 45.0, "remote": 20.0, "title": 17.5},
                    })
                    upsert(connection, m.routes, {
                        "id": "ws-route-1", "job_id": "ws-job-1",
                        "company_id": COMPANY_ID, "provider": "fixture",
                        "tenant": "ws-synthetic", "requisition": "ws-req-1",
                        "url": f"https://careers.{COMPANY_DOMAIN}/jobs/ws-req-1",
                    })
                    upsert(connection, m.applications, {
                        "id": "ws-app-1", "job_id": "ws-job-1",
                        "route_id": "ws-route-1", "profile_id": "fixture",
                        "profile_version": profile_version, "state": "PREPARED",
                        "target": "LOCAL", "fact_ids": [], "trace": {},
                        "document_version": 1, "confirmation": None,
                        "created_at": "2026-12-18T12:00:00Z", "submitted_at": None,
                    })
                    upsert(connection, m.company_domains, {
                        "id": "ws-domain-candidate",
                        "company_id": COMPANY_ID,
                        "domain": "unverified-ws.example",
                        "verification_method": "CANDIDATE_DOMAIN_UNVERIFIED",
                        "verified": False,
                        "confidence": 0.35,
                        "evidence": ["synthetic candidate link"],
                        "first_seen_at": "2026-12-15T00:00:00Z",
                        "last_verified_at": None,
                    })

                record_company_domain(
                    store, COMPANY_ID, COMPANY_DOMAIN,
                    "VERIFIED_EXISTING_DOMAIN", ["synthetic verified record"],
                )
                source = upsert_company_job_source(
                    store, company_id=COMPANY_ID, provider="rss",
                    tenant_identifier="ws-synthetic",
                    career_url=f"https://careers.{COMPANY_DOMAIN}/jobs",
                    feed_url=f"https://careers.{COMPANY_DOMAIN}/jobs.xml",
                    collection_strategy="RSS", confidence=0.92,
                    profile_id="fixture",
                )
                set_application_pipeline_status(
                    store, "fixture", "ws-app-1", "APPLIED", "ws-milestone-1",
                )
                add_company_note(
                    store, "fixture", COMPANY_ID,
                    "Synthetic note verifying workspace note snapshot.", "ws-note-1",
                )

                app = create_app(
                    store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                    operation_mode="PERSONAL",
                )
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", timeout_graceful_shutdown=10))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                external_requests = []
                workspace_gets = []
                page_errors = []
                screenshot_dir = os.environ.get("MJOBS_SCREENSHOT_DIR")
                try:
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated workspace API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        try:
                            context = browser.new_context(viewport={"width": 1365, "height": 1000})
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture')")

                            def loopback_only(route):
                                if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                    external_requests.append(route.request.url)
                                    route.abort()
                                else:
                                    route.continue_()

                            context.route("**/*", loopback_only)
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))
                            page.on("request", lambda req: workspace_gets.append(req.url)
                                    if req.method == "GET" and urlsplit(req.url).path.endswith("/workspace")
                                    else None)

                            page.goto(origin, wait_until="domcontentloaded")
                            expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                            expect(card).to_be_visible()

                            # Lazy loading: no /workspace request until disclosure is opened.
                            self.assertEqual(workspace_gets, [])

                            with page.expect_response(lambda response:
                                    response.request.method == "GET"
                                    and urlsplit(response.url).path.endswith("/workspace")) as ws_resp:
                                card.locator("summary", has_text="Company intelligence workspace").click()
                            self.assertEqual(ws_resp.value.status, 200)
                            self.assertEqual(len(workspace_gets), 1)

                            panel = card.get_by_role(
                                "region",
                                name=f"Company intelligence workspace for {COMPANY_NAME}",
                                exact=True,
                            )
                            expect(panel).to_be_visible()
                            expect(panel).to_contain_text(COMPANY_DOMAIN)
                            expect(panel).to_contain_text("unverified-ws.example")
                            expect(panel).to_contain_text("Unverified candidate")
                            expect(panel).to_contain_text("Synthetic Platform Lead")
                            expect(panel).to_contain_text("Match score: 82.5")
                            expect(panel).to_contain_text("Terraform")
                            expect(panel).to_contain_text("APPLIED (USER_REPORTED)")
                            expect(panel).to_contain_text(
                                "Synthetic note verifying workspace note snapshot.")

                            if screenshot_dir:
                                out = Path(screenshot_dir)
                                out.mkdir(parents=True, exist_ok=True)
                                panel.scroll_into_view_if_needed()
                                panel.screenshot(path=str(out / "workspace-panel-desktop-light.png"))
                                page.evaluate("document.documentElement.dataset.theme = 'dark'")
                                page.wait_for_timeout(150)
                                panel.screenshot(path=str(out / "workspace-panel-desktop-dark.png"))
                                page.evaluate("document.documentElement.dataset.theme = 'light'")

                            page.set_viewport_size({"width": 390, "height": 844})
                            page.wait_for_timeout(150)
                            overflow = page.evaluate(
                                "document.documentElement.scrollWidth > window.innerWidth + 1")
                            self.assertFalse(overflow, "Horizontal overflow on mobile viewport")

                            if screenshot_dir:
                                panel.scroll_into_view_if_needed()
                                panel.screenshot(path=str(out / "workspace-panel-mobile-light.png"))
                        finally:
                            browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    sock.close()

                self.assertEqual(external_requests, [])
                self.assertEqual(page_errors, [])
            finally:
                store.engine.dispose()
