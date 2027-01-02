"""Connected browser witness for the read-only company advisor report (#391).

Drives the Company Sources advisor panel through the normal create_app wiring
with a fictional PERSONAL SQLite fixture. Seeds use the same record shapes and
user-reported milestone helper as the synthetic advisor API contract test.
Only loopback browser traffic is allowed, and the flow must not mutate state.
"""
from copy import deepcopy
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
WINDOW_START = "2026-01-01"
WINDOW_END = "2026-01-07"
ALPHA = ("advisor-alpha", "Synthetic Advisor Alpha")
BETA = ("advisor-beta", "Synthetic Advisor Beta")


def _seed_application(store, connection, *, key, company, created_at):
    company_id, company_name = company
    upsert(connection, m.companies, {
        "id": company_id, "name": company_name,
        "domain": f"{company_id}.synthetic-advisor.example",
    })
    upsert(connection, m.jobs, {
        "id": f"advisor-{key}-job", "company_id": company_id,
        "requisition": f"advisor-{key}-role", "title": f"Synthetic {key} Role",
        "description": "Synthetic advisor browser witness job.", "skills": [],
        "location": "Remote", "remote_type": "REMOTE", "attributes": {},
    })
    upsert(connection, m.routes, {
        "id": f"advisor-{key}-route", "job_id": f"advisor-{key}-job",
        "company_id": company_id, "provider": "fixture",
        "tenant": f"advisor-{key}", "requisition": f"advisor-{key}-role",
        "url": f"https://{company_id}.synthetic-advisor.example/jobs/{key}",
    })
    upsert(connection, m.applications, {
        "id": f"advisor-{key}-application", "job_id": f"advisor-{key}-job",
        "route_id": f"advisor-{key}-route", "profile_id": "fixture",
        "profile_version": "", "state": "PREPARED", "target": "LOCAL",
        "fact_ids": [], "trace": {}, "document_version": 1, "confirmation": None,
        "created_at": created_at, "submitted_at": None,
    })
    return f"advisor-{key}-application"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CompanyAdvisorReportConnectedTests(unittest.TestCase):
    def test_date_window_deduplicates_milestones_and_stays_read_only(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-advisor-report-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'advisor.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("PERSONAL")
                store.save_profile(deepcopy(PROFILE))
                profile_version = store.profile("fixture")["version"]
                with store.engine.begin() as connection:
                    # In-window applications for Alpha; one Alpha status is repeated.
                    alpha_one = _seed_application(
                        store, connection, key="alpha-1", company=ALPHA,
                        created_at="2026-01-02T12:00:00Z")
                    _seed_application(
                        store, connection, key="alpha-2", company=ALPHA,
                        created_at="2026-01-03T12:00:00Z")
                    beta_one = _seed_application(
                        store, connection, key="beta-1", company=BETA,
                        created_at="2026-01-06T12:00:00Z")
                    # Outside the chosen inclusive window: created after 2026-01-07.
                    _seed_application(
                        store, connection, key="beta-2", company=BETA,
                        created_at="2026-01-09T12:00:00Z")
                    connection.execute(m.applications.update().values(
                        profile_version=profile_version))

                events = [
                    (alpha_one, "APPLIED", "2026-01-03T10:00:00Z", "adv-a1-applied"),
                    (alpha_one, "INTERVIEW", "2026-01-04T10:00:00Z", "adv-a1-interview-1"),
                    (alpha_one, "INTERVIEW", "2026-01-05T10:00:00Z", "adv-a1-interview-2"),
                    # Outside the window: must not appear in the January 1-7 report.
                    (alpha_one, "REJECTED", "2026-01-08T10:00:00Z", "adv-a1-outside"),
                    (beta_one, "OFFER", "2026-01-06T15:00:00Z", "adv-b1-offer"),
                ]
                for application_id, status, timestamp, request_id in events:
                    with patch("services.tracking.applications.now", return_value=timestamp):
                        set_application_pipeline_status(
                            store, "fixture", application_id, status, request_id)

                before = self._mutation_snapshot(store)

                app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                                 operation_mode="PERSONAL")
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", timeout_graceful_shutdown=10))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                external_requests = []
                mutating_requests = []
                advisor_gets = []
                page_errors = []
                try:
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated advisor report API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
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

                        def record(request):
                            if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                                return
                            if request.method != "GET":
                                mutating_requests.append((request.method, request.url))
                            elif urlsplit(request.url).path.endswith("/advisor/company-report"):
                                advisor_gets.append(request.url)

                        page.on("request", record)

                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()

                        page.get_by_text(
                            "Company advisor report and date filters", exact=True
                        ).click()
                        report = page.get_by_role(
                            "region", name="Company advisor report", exact=True)
                        expect(report).to_be_visible()
                        # Mounting uses the default trailing window, which holds none of the seeds.
                        expect(report).to_contain_text(
                            "No company applications or reported milestones in this UTC window.")

                        report.get_by_label("Advisor report start date", exact=True).fill(WINDOW_START)
                        report.get_by_label("Advisor report end date", exact=True).fill(WINDOW_END)
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path
                                .endswith("/advisor/company-report")
                                and parse_qs(urlsplit(response.url).query).get("start_date")
                                == [WINDOW_START]
                                and parse_qs(urlsplit(response.url).query).get("end_date")
                                == [WINDOW_END]) as loaded:
                            report.get_by_role(
                                "button", name="Load advisor report", exact=True).click()
                        self.assertEqual(loaded.value.status, 200)
                        expect(report).to_contain_text(
                            f"Window: {WINDOW_START} to {WINDOW_END} (UTC, inclusive).")

                        alpha = report.locator('[data-advisor-company-id="advisor-alpha"]')
                        beta = report.locator('[data-advisor-company-id="advisor-beta"]')
                        expect(report.locator("[data-advisor-company-id]")).to_have_count(2)
                        expect(alpha).to_contain_text(f"{ALPHA[1]}")
                        expect(alpha).to_contain_text("Applications created: 2")
                        expect(alpha).to_contain_text("Applications with reported milestones: 1")
                        alpha_milestones = alpha.get_by_label(
                            f"Reported milestones for {ALPHA[1]}", exact=True)
                        expect(alpha_milestones).to_contain_text("APPLIED: 1")
                        expect(alpha_milestones).to_contain_text("INTERVIEW: 1")
                        expect(alpha_milestones).not_to_contain_text("REJECTED")
                        expect(beta).to_contain_text("Applications created: 1")
                        expect(beta).to_contain_text("Applications with reported milestones: 1")
                        expect(beta.get_by_label(
                            f"Reported milestones for {BETA[1]}", exact=True)).to_contain_text("OFFER: 1")

                        browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)

                self.assertEqual(external_requests, [])
                self.assertEqual(mutating_requests, [])
                self.assertEqual(len(advisor_gets), 2)  # mount default + explicit load
                self.assertEqual(page_errors, [])
                self.assertEqual(self._mutation_snapshot(store), before)
            finally:
                store.engine.dispose()

    def _mutation_snapshot(self, store):
        with store.engine.connect() as connection:
            applications = [dict(row) for row in connection.execute(
                select(m.applications).order_by(m.applications.c.id)).mappings()]
        return {"applications": applications, "audit_events": store.count("audit_events")}
