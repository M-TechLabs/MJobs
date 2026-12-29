"""Headless current-main fixture for mounted campaign-run continuous-flow readback.

Seeds one isolated temporary SQLite store with synthetic, sanitized records and
opens the normal create_app application (including the current built web app)
on a bounded loopback socket. No provider, employer, credential or live site is
contacted. The fixture verifies that the already-mounted campaign analytics
component displays persisted ``stage_status`` blocks and associated application
identifiers from the existing read-only flow route only on explicit request,
and that a legacy run without a discovery operation reports absence truthfully.
"""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.applications.attempt_history import attempt_id_for_request
from services.discovery.pipeline_execution import (
    ACTION_MOCK_RUN_LINKED,
    ACTION_TRACKING_LINKED,
    CONFIRMATION_PHASES,
    FORM_FILL_PHASES,
    VALIDATION_PHASES,
)
from services.discovery.search_history import record_search_history
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
STAMP = "2026-10-08T12:00:00.000000+00:00"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class MountedCampaignFlowReadback156Tests(unittest.TestCase):
    def test_mounted_campaign_run_shows_persisted_flow_readback_and_identifiers(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-mounted-flow-readback-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'mounted-flow.db').as_posix()}")
            sock = None
            server = None
            thread = None
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(deepcopy(PROFILE))
                store.save_profile({**deepcopy(PROFILE), "id": "other",
                                    "email": "other@example.test"})
                profile_version = store.profile("fixture")["version"]
                discover_op = identity("DISCOVER", "fixture", {
                    "profile_id": "fixture", "source_id": "feed-a",
                    "search_profile_id": "search-a",
                })
                eval_op = identity("operation-task", "AI_EVALUATE_QUEUED",
                                   "mounted-flow-readback-eval")
                run_op = identity("operation-task", "APPLY_MOCK",
                                  "mounted-flow-readback-run")
                job_id = "job-mounted-flow-156"
                app_id = "app-mounted-flow-156"
                company_id = "company-mounted-flow-156"
                route_id = "route-mounted-flow-156"

                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": company_id, "name": "Example Systems Inc.",
                        "domain": "http://127.0.0.1:1/company",
                    })
                    upsert(connection, m.jobs, {
                        "id": job_id, "company_id": company_id,
                        "requisition": "mounted-flow-156", "title": "Data Engineer",
                        "description": "Synthetic sanitized fixture role",
                        "skills": ["Python"], "location": "Remote",
                        "remote_type": "REMOTE", "attributes": {"fictional": True},
                    })
                    upsert(connection, m.routes, {
                        "id": route_id, "job_id": job_id, "company_id": company_id,
                        "provider": "mock-ats", "tenant": "fixture",
                        "requisition": "mounted-flow-156",
                        "url": "http://127.0.0.1:1/ats/apply/mounted-flow-156",
                    })
                    upsert(connection, m.operations, {
                        "id": discover_op, "kind": "DISCOVER", "entity_id": "fixture",
                        "params": {
                            "profile_id": "fixture", "source_id": "feed-a",
                            "search_profile_id": "search-a",
                        },
                        "state": "COMPLETED", "error": None, "updated_at": STAMP,
                    })
                    upsert(connection, m.operations, {
                        "id": eval_op, "kind": "AI_EVALUATE_QUEUED",
                        "entity_id": "fixture", "params": {},
                        "state": "COMPLETED", "error": None, "updated_at": STAMP,
                    })
                    upsert(connection, m.operations, {
                        "id": run_op, "kind": "APPLY_MOCK", "entity_id": "fixture",
                        "params": {}, "state": "COMPLETED", "error": None,
                        "updated_at": STAMP,
                    })
                    upsert(connection, m.applications, {
                        "id": app_id, "job_id": job_id, "profile_id": "fixture",
                        "profile_version": profile_version, "route_id": route_id,
                        "target": "MOCK", "state": "CONFIRMED",
                        "document_version": 1, "fact_ids": [], "trace": [],
                        "confirmation": {
                            "reference_number": "MOCK-156", "submission_count": 1,
                        },
                        "created_at": STAMP, "submitted_at": STAMP,
                    })
                    attempt_id = attempt_id_for_request(app_id, run_op)
                    upsert(connection, m.attempts, {
                        "id": attempt_id, "application_id": app_id,
                        "state": "CONFIRMED", "started_at": STAMP,
                        "steps": [
                            f"{phase}:COMPLETED" for phase in (
                                *FORM_FILL_PHASES, *VALIDATION_PHASES,
                                *CONFIRMATION_PHASES,
                            )
                        ],
                    })
                    upsert(connection, m.audit, {
                        "id": identity("mounted-flow-fixture", "eval", discover_op),
                        "entity_id": discover_op,
                        "action": "PIPELINE_EVALUATION_REQUESTED",
                        "timestamp": STAMP,
                        "payload": {
                            "profile_id": "fixture", "operation_id": eval_op,
                            "request_id": "mounted-flow-readback-eval-req",
                        },
                    })
                    upsert(connection, m.audit, {
                        "id": identity("mounted-flow-fixture", "run", discover_op),
                        "entity_id": discover_op,
                        "action": ACTION_MOCK_RUN_LINKED,
                        "timestamp": STAMP,
                        "payload": {
                            "profile_id": "fixture", "application_id": app_id,
                            "job_id": job_id, "operation_id": run_op,
                            "request_id": "mounted-flow-readback-run-req",
                            "mode": "MOCK_SUBMISSION",
                            "external_submission_enabled": False,
                        },
                    })
                    upsert(connection, m.audit, {
                        "id": identity("mounted-flow-fixture", "track", discover_op),
                        "entity_id": discover_op,
                        "action": ACTION_TRACKING_LINKED,
                        "timestamp": STAMP,
                        "payload": {
                            "profile_id": "fixture", "application_id": app_id,
                            "job_id": job_id,
                            "request_id": "mounted-flow-readback-track-req",
                            "application_state": "CONFIRMED",
                            "confirmation_reference": "MOCK-156",
                            "pipeline_tracking_status": "APPLIED",
                            "pipeline_tracking_attribution": "USER_REPORTED",
                            "external_submission_enabled": False,
                        },
                    })
                    upsert(connection, m.audit, {
                        "id": identity("application-tracking-event", "fixture",
                                       app_id, "mounted-flow-156"),
                        "entity_id": identity("application-tracking", "fixture", app_id),
                        "action": "APPLICATION_PIPELINE_STATUS",
                        "timestamp": STAMP,
                        "payload": {
                            "status": "APPLIED", "attribution": "USER_REPORTED",
                            "sequence": 1,
                        },
                    })

                snapshot = {
                    "id": "search-a", "name": "Systems roles",
                    "criteria": {"include_titles": ["Systems Administrator"]},
                    "source_ids": ["feed-a"], "updated_at": "2026-10-07T09:00:00Z",
                }
                record_search_history(store, {
                    "run_id": f"{discover_op}:1", "profile_id": "fixture",
                    "source": "feed-a", "query": "systems administrator",
                    "filters": {"remote": "REQUIRED"},
                    "started_at": "2026-10-08T11:55:00Z",
                    "finished_at": "2026-10-08T12:00:00Z",
                    "status": "COMPLETED", "results": 3, "new_jobs": 1,
                    "duplicates": 1, "errors": [],
                    "campaign_id": "search-a", "campaign_snapshot": snapshot,
                })
                record_search_history(store, {
                    "run_id": "legacy-run-no-operation", "profile_id": "fixture",
                    "source": "feed-a", "query": "systems administrator",
                    "filters": {"remote": "REQUIRED"},
                    "started_at": "2026-10-09T11:55:00Z",
                    "finished_at": "2026-10-09T12:00:00Z",
                    "status": "COMPLETED", "results": 2, "new_jobs": 1,
                    "duplicates": 0, "errors": [],
                    "campaign_id": "search-a", "campaign_snapshot": snapshot,
                })

                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    create_app(store, "http://127.0.0.1:1", root,
                               "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                    log_level="error", timeout_graceful_shutdown=3,
                ))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                                          daemon=True)
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated mounted-flow API did not start")
                    time.sleep(0.02)

                flow_path = f"/profiles/fixture/pipeline/{discover_op}/flow"
                external_requests = []
                observed_requests = []
                page_errors = []
                console_errors = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        def local_only(route):
                            request = route.request
                            parts = urlsplit(request.url)
                            if (parts.scheme in ("http", "https")
                                    and parts.netloc != urlsplit(origin).netloc):
                                external_requests.append(request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        context.on("request", lambda request: observed_requests.append(
                            (request.method, urlsplit(request.url).path)))
                        page = context.new_page()
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.on("console", lambda message: console_errors.append(message.text)
                                if message.type == "error" else None)
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                            "fixture")

                        flow_api = page.request.get(f"{origin}{flow_path}")
                        self.assertEqual(flow_api.status, 200, flow_api.text())
                        flow_body = flow_api.json()
                        self.assertFalse(flow_body["external_submission_enabled"])
                        self.assertEqual(flow_body["stage_status"], {
                            "discovery": True, "evaluation": True,
                            "preparation": True, "form_fill": True,
                            "validation": True, "confirmation": True,
                            "tracking": True,
                        })
                        self.assertEqual(
                            [row["application_id"] for row in flow_body["mock_runs"]],
                            [app_id],
                        )
                        other = page.request.get(
                            f"{origin}/profiles/other/pipeline/{discover_op}/flow")
                        self.assertEqual(other.status, 404)

                        page.get_by_role("button", name="Sources", exact=True).click()
                        region = page.get_by_role("region", name="Campaign analytics")
                        expect(region.get_by_role(
                            "heading", name="Systems roles", exact=True)).to_be_visible()
                        daily = region.get_by_role(
                            "region", name="Daily campaign event totals")
                        daily.get_by_text("Search run records", exact=True).click()
                        runs = daily.get_by_role("list", name="Search runs")
                        expect(runs.get_by_role("listitem")).to_have_count(2)
                        flow_run = runs.get_by_role("listitem").filter(
                            has_text=f"{discover_op}:1")
                        legacy_run = runs.get_by_role("listitem").filter(
                            has_text="legacy-run-no-operation")
                        expect(legacy_run).to_contain_text(
                            "Continuous-flow readback unavailable: this run record does not identify a discovery operation."
                        )
                        expect(legacy_run.get_by_role("button")).to_have_count(0)
                        self.assertEqual(
                            [path for _, path in observed_requests if path == flow_path],
                            [],
                        )

                        show = flow_run.get_by_role(
                            "button",
                            name=f"Show continuous-flow readback for run {discover_op}:1",
                        )
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == flow_path) as readback:
                            show.click()
                        self.assertEqual(readback.value.status, 200, readback.value.text())
                        details = flow_run.get_by_role(
                            "group",
                            name=f"Persisted continuous-flow readback for run {discover_op}:1",
                        )
                        expect(details).to_be_visible()
                        expect(details).to_contain_text(
                            f"Persisted readback for discovery operation {discover_op}. External submission: off."
                        )
                        stages = details.locator(".campaign-flow-stage")
                        expect(stages).to_have_count(7)
                        for stage in (
                            "discovery", "evaluation", "preparation", "form_fill",
                            "validation", "confirmation", "tracking",
                        ):
                            expect(details.locator(
                                f"[data-flow-stage='{stage}']"
                            )).to_have_attribute("data-flow-recorded", "true")
                            expect(details.locator(
                                f"[data-flow-stage='{stage}']"
                            )).to_contain_text("Recorded")
                        expect(details).to_contain_text("Associated application identifiers")
                        expect(details).to_contain_text(
                            f"Application {app_id} · job {job_id}")
                        expect(details).to_contain_text("Mock run: MOCK_SUBMISSION")
                        expect(details).to_contain_text(
                            "Confirmation: CONFIRMED · reference MOCK-156 · submission count 1"
                        )
                        expect(details).to_contain_text("Tracking: APPLIED · USER_REPORTED")
                        expect(details).not_to_contain_text("Not recorded")
                        expect(flow_run.get_by_role(
                            "button",
                            name=f"Refresh continuous-flow readback for run {discover_op}:1",
                        )).to_be_visible()

                        # No automatic polling: one explicit request only.
                        page.wait_for_timeout(300)
                        self.assertEqual(
                            [path for _, path in observed_requests if path == flow_path],
                            [flow_path],
                        )
                        self.assertEqual(external_requests, [])
                        self.assertFalse(any(
                            path.endswith("/collect") or path.endswith("/mock-run")
                            or path.endswith("/track") or "submit" in path.casefold()
                            or "apply" in path.casefold()
                            for _, path in observed_requests
                        ), observed_requests)
                        self.assertEqual(page_errors, [])
                        self.assertFalse([
                            message for message in console_errors
                            if "same key" in message or 'unique "key"' in message
                        ], console_errors)
                    finally:
                        context.close()
                        browser.close()
            finally:
                if server is not None:
                    server.should_exit = True
                if thread is not None:
                    thread.join(timeout=10)
                    if thread.is_alive() and server is not None:
                        server.force_exit = True
                        thread.join(timeout=5)
                if sock is not None:
                    sock.close()
                store.engine.dispose()
            self.assertFalse(thread is not None and thread.is_alive(),
                             "Isolated mounted-flow API did not stop")


if __name__ == "__main__":
    unittest.main()
