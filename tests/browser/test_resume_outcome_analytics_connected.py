"""Mounted local Analytics reads exact user-reported resume outcomes."""

from contextlib import ExitStack
from pathlib import Path
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ResumeOutcomeAnalyticsBrowserTests(unittest.TestCase):
    def test_user_reported_resume_outcome_is_durable_windowed_and_profile_scoped(self):
        unexpected_requests = []
        report_queries = []
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-resume-outcome-analytics-browser-"))
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'outcomes.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile",
                                "email": "other@example.test"})

            # Reuse the normal local synthetic discovery and document preparation flow. The
            # outcome itself is recorded later through the mounted user-report API contract.
            with fixture_server() as fixture_origin:
                discover(store, fixture_origin, "fixture")
                job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root / "outputs")
            # Outcomes are recorded only for real applications. Mark this synthetic one REAL;
            # nothing is submitted, and the mounted API still performs the recording.
            with store.engine.begin() as connection:
                connection.execute(update(m.applications).where(
                    m.applications.c.id == application_id).values(target="REAL"))
            with store.engine.connect() as connection:
                resume = connection.execute(select(m.documents).where(
                    m.documents.c.application_id == application_id,
                    m.documents.c.kind == "resume",
                )).mappings().one()

            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

            def stop_server():
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                if thread.is_alive():
                    self.fail("Isolated resume outcome analytics API server did not stop")

            cleanup.callback(stop_server)
            allowed_post_paths = {
                f"/profiles/fixture/applications/{application_id}/resume-outcomes/binding",
                f"/profiles/fixture/applications/{application_id}/resume-outcomes/events",
            }

            def local_synthetic_api_only(route):
                request = route.request
                parsed = urlsplit(request.url)
                allowed = (parsed.scheme == "http" and parsed.netloc == urlsplit(origin).netloc
                           and (request.method == "GET"
                                or (request.method == "POST" and parsed.path in allowed_post_paths)))
                if not allowed:
                    unexpected_requests.append((request.method, parsed.netloc, parsed.path))
                    route.abort()
                    return
                if (request.method == "GET"
                        and parsed.path == "/profiles/fixture/resume-outcomes"):
                    report_queries.append(parse_qs(parsed.query, keep_blank_values=True))
                route.continue_()

            env = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
            }
            with patch.dict(os.environ, env):
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated resume outcome analytics API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    browser_cleanup.callback(browser.close)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    browser_cleanup.callback(context.close)
                    context.route("**/*", local_synthetic_api_only)
                    page = context.new_page()

                    def open_analytics(profile_id):
                        page.locator("#active-profile").select_option(profile_id)
                        page.get_by_role("button", name="Analytics", exact=True).click()
                        expect(page.get_by_role(
                            "heading", name="Resume version outcomes", exact=True)).to_be_visible()

                    page.goto(origin, wait_until="domcontentloaded")
                    open_analytics("fixture")

                    base = f"/profiles/fixture/applications/{application_id}/resume-outcomes"
                    binding = page.evaluate("""async ([path, body]) => {
                      const response = await fetch(path, {method:'POST',
                        headers:{'content-type':'application/json'}, body:JSON.stringify(body)});
                      const value=await response.json();
                      return {status:response.status, document_version:value.document_version,
                        applied_on:value.applied_on, attribution:value.attribution};
                    }""", [base + "/binding", {
                        "document_id": resume["id"],
                        "reported_at": "2026-11-01T10:00:00+00:00",
                        "request_id": "synthetic-resume-binding-466",
                    }])
                    self.assertEqual(binding["status"], 200)
                    self.assertEqual(binding["document_version"], resume["version"])
                    self.assertEqual(binding["applied_on"], "2026-11-01")
                    self.assertEqual(binding["attribution"], "USER_REPORTED")

                    observed = page.evaluate("""async ([path, body]) => {
                      const response = await fetch(path, {method:'POST',
                        headers:{'content-type':'application/json'}, body:JSON.stringify(body)});
                      const value=await response.json();
                      return {status:response.status, kind:value.kind,
                        attribution:value.attribution};
                    }""", [base + "/events", {
                        "kind": "RESPONSE",
                        "observed_at": "2026-11-03T23:59:59.999999+00:00",
                        "request_id": "synthetic-resume-response-466",
                    }])
                    self.assertEqual(observed["status"], 200)
                    self.assertEqual(observed["kind"], "RESPONSE")
                    self.assertEqual(observed["attribution"], "USER_REPORTED")

                    offer = page.evaluate("""async ([path, body]) => {
                      const response = await fetch(path, {method:'POST',
                        headers:{'content-type':'application/json'}, body:JSON.stringify(body)});
                      const value=await response.json();
                      return {status:response.status, kind:value.kind,
                        attribution:value.attribution};
                    }""", [base + "/events", {
                        "kind": "OFFER",
                        "observed_at": "2026-11-02T10:00:00+00:00",
                        "request_id": "synthetic-resume-offer-466",
                    }])
                    self.assertEqual(offer["status"], 200)
                    self.assertEqual(offer["kind"], "OFFER")
                    self.assertEqual(offer["attribution"], "USER_REPORTED")

                    next_day = page.evaluate("""async ([path, body]) => {
                      const response = await fetch(path, {method:'POST',
                        headers:{'content-type':'application/json'}, body:JSON.stringify(body)});
                      return response.status;
                    }""", [base + "/events", {
                        "kind": "SCREEN",
                        "observed_at": "2026-11-04T00:00:00+00:00",
                        "request_id": "synthetic-next-day-screen-466",
                    }])
                    self.assertEqual(next_day, 200)

                    # Reopen through the mounted page so the assertions exercise durable API
                    # readback instead of the setup receipt objects above.
                    page.reload(wait_until="domcontentloaded")
                    open_analytics("fixture")
                    analytics = page.get_by_role(
                        "region", name="Resume version outcome analytics", exact=True)
                    analytics.get_by_label("Outcome window start").fill("2026-11-01")
                    analytics.get_by_label("Outcome window end").fill("2026-11-03")
                    analytics.get_by_role("button", name="Apply dates", exact=True).click()
                    expect(analytics).to_contain_text("1 application in this sample.")
                    table = analytics.get_by_role("table")
                    version_row = table.get_by_role("row").filter(
                        has_text="Resume variant")
                    expect(version_row).to_be_visible()
                    expect(table.get_by_role("columnheader")).to_have_count(9)
                    expect(table).to_contain_text("Offers")
                    expect(table).to_contain_text("Rejections")
                    expect(table).to_contain_text("Withdrawals")
                    cells = version_row.get_by_role("cell")
                    expect(cells).to_have_count(8)
                    expect(cells.nth(0)).to_have_text(str(resume["version"]))
                    expect(cells.nth(1)).to_have_text("1")
                    expect(cells.nth(2)).to_have_text("1 observed · 0 unknown · rate withheld")
                    expect(cells.nth(5)).to_have_text("1 observed · 0 unknown · rate withheld")
                    for index in (3, 4, 6, 7):
                        expect(cells.nth(index)).to_have_text(
                            "0 observed · 1 unknown · rate withheld")
                    expect(analytics).to_contain_text("All comparisons are observational")
                    expect(analytics).to_contain_text(
                        "does not verify employer receipt or submission")
                    self.assertIn({
                        "since": ["2026-11-01T00:00:00Z"],
                        "until": ["2026-11-03T23:59:59.999999Z"],
                    }, report_queries)

                    # A second profile has no reported resume binding, so no sample or version
                    # history may be borrowed from the first profile.
                    open_analytics("other")
                    other_analytics = page.get_by_role(
                        "region", name="Resume version outcome analytics", exact=True)
                    expect(other_analytics).to_contain_text("0 applications in this sample.")
                    expect(other_analytics).to_contain_text(
                        "No user-reported resume versions or outcomes are available")
                    expect(other_analytics.get_by_role("table")).to_have_count(0)

                    open_analytics("fixture")
                    restored = page.get_by_role(
                        "region", name="Resume version outcome analytics", exact=True)
                    expect(restored).to_contain_text("1 application in this sample.")
                    restored_row = restored.get_by_role("table").get_by_role("row").filter(
                        has_text="Resume variant")
                    expect(restored_row.get_by_role("cell").nth(0)).to_have_text(
                        str(resume["version"]))
                    self.assertEqual(unexpected_requests, [])
