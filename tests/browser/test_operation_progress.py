"""Connected browser proof for safe, durable operation progress in Activity."""
from pathlib import Path
from contextlib import ExitStack, contextmanager
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.domain.operation_errors import OPERATION_ERROR_CATEGORIES
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.browser.test_agent_browser_run_budget_403 import (
    build_jsonld_posting_html, start_loopback_collection_fixture,
)
from tests.integration.test_spine import PROFILE
from services.discovery.sources.collect import configure_source
from services.operations.progress import record_operation_progress
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class OperationProgressBrowserTests(unittest.TestCase):
    @contextmanager
    def _mounted_uvicorn(self, store, root):
        sock = bound_browser_socket()
        thread = None
        server = None
        try:
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated operation-progress API did not start")
                time.sleep(0.02)
            yield origin
        finally:
            if server is not None:
                server.should_exit = True
            if thread is not None and thread.ident is not None:
                thread.join(timeout=10)
            sock.close()
            if thread is not None:
                self.assertFalse(thread.is_alive(), "Operation-progress API server did not stop")

    @contextmanager
    def _mounted_browser(self, origin, *, init_script=None):
        expected = urlsplit(origin)
        external_requests = []
        websocket_requests = []
        captured_requests = []
        page_errors = []
        with sync_playwright() as playwright, ExitStack() as browser_cleanup:
            browser = playwright.chromium.launch(headless=True)
            browser_cleanup.callback(browser.close)
            context = browser.new_context()
            browser_cleanup.callback(context.close)

            def fail_closed_route(route):
                parsed = urlsplit(route.request.url)
                if (parsed.scheme, parsed.netloc) != (expected.scheme, expected.netloc):
                    external_requests.append(route.request.url)
                    route.abort()
                else:
                    route.continue_()

            def block_websocket(web_socket):
                websocket_requests.append(web_socket.url)
                web_socket.close(code=1008, reason="mounted UI fail-closed guard")

            context.route("**/*", fail_closed_route)
            context.route_web_socket("**/*", block_websocket)
            if init_script:
                context.add_init_script(init_script)
            page = context.new_page()
            browser_cleanup.callback(page.close)
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("request", lambda req: captured_requests.append((req.method, req.url)))
            yield SimpleNamespace(
                page=page,
                external_requests=external_requests,
                websocket_requests=websocket_requests,
                captured_requests=captured_requests,
                page_errors=page_errors,
            )

    def test_saved_progress_is_safe_profile_scoped_and_survives_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-operation-progress-browser-") as directory:
            root = Path(directory)
            database = root / "browser.db"
            store = Store(f"sqlite:///{database.as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})

            private_params = "PRIVATE_OPERATION_PARAMS_SENTINEL"
            private_error = "PRIVATE_OPERATION_ERROR_SENTINEL"
            operation_id = enqueue_operation(store, "DISCOVER", "fixture", {
                "query": private_params,
                "request_id": "operation-progress-browser-fixture",
            })
            record_operation_progress(
                store,
                operation_id,
                current_step="FETCHING_POSTINGS",
                progress=47,
                state="RUNNING",
                retry_count=2,
                recovery_metadata={"action": "RETRY", "reason_code": "QUEUE_TIMEOUT"},
            )
            other_operation_id = enqueue_operation(store, "DISCOVER", "other", {
                "query": "OTHER_PROFILE_PRIVATE_SENTINEL",
            })
            record_operation_progress(
                store,
                other_operation_id,
                current_step="PERSISTING",
                progress=81,
                state="RUNNING",
            )
            # Emulate an internal worker error containing private detail. The public
            # operation progress contract must omit it, just as it omits params.
            with store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id).values(error=private_error))

            progress_get_requests = []
            init_script = """
                (() => {
                  const NativeEventSource = window.EventSource;
                  window.__mjobsTargetOperationId = null;
                  window.EventSource = class extends NativeEventSource {
                    constructor(...args) {
                      super(...args);
                      this.addEventListener('open', () => {
                        document.documentElement.dataset.mjobsProgressSseOpened = 'true';
                      });
                      this.addEventListener('message', event => {
                        try {
                          const payload = JSON.parse(event.data);
                          const operation = payload.operations.find(item =>
                            item.operation_id === window.__mjobsTargetOperationId);
                          if (!operation) return;
                          const root = document.documentElement;
                          root.dataset.mjobsProgressSseOperation = operation.operation_id;
                          root.dataset.mjobsProgressSseState = operation.state;
                          root.dataset.mjobsProgressSseStep = operation.current_step || '';
                          root.dataset.mjobsProgressSsePercent = String(operation.progress ?? '');
                        } catch { }
                      });
                    }
                  };
                })();
            """
            try:
                with self._mounted_uvicorn(store, root) as origin, \
                        self._mounted_browser(origin, init_script=init_script) as mounted:
                    page = mounted.page
                    page.on("request", lambda request: progress_get_requests.append(request.url)
                            if request.method == "GET" and urlsplit(request.url).path ==
                            "/profiles/fixture/operations/progress" else None)
                    event_source_state = page.locator("html")
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")

                    progress_path = "/profiles/fixture/operations/progress"
                    event_path = "/profiles/fixture/operations/progress/events"
                    response = page.request.get(origin + progress_path)
                    try:
                        self.assertEqual(response.status, 200, response.text())
                        body = response.json()
                        self.assertEqual([item["operation_id"] for item in body["operations"]],
                                         [operation_id])
                        row = body["operations"][0]
                        self.assertEqual(row["progress"], 47)
                        self.assertEqual(row["current_step"], "FETCHING_POSTINGS")
                        self.assertEqual(row["retry_count"], 2)
                        self.assertEqual(row["recovery_summary"], "RETRY: QUEUE_TIMEOUT")
                        serialized_response = response.text()
                        self.assertNotIn(private_params, serialized_response)
                        self.assertNotIn(private_error, serialized_response)
                        self.assertNotIn("OTHER_PROFILE_PRIVATE_SENTINEL", serialized_response)
                    finally:
                        response.dispose()

                    with page.expect_response(lambda item:
                            urlsplit(item.url).path == event_path):
                        navigate_to_tab(page, "Activity")
                    expect(event_source_state).to_have_attribute(
                        "data-mjobs-progress-sse-opened", "true")
                    panel = page.get_by_role("region", name="Saved operation progress", exact=True)
                    expect(panel.get_by_role("heading", name="Background operations", exact=True)).to_be_visible()
                    card = panel.get_by_role("article", name="Discovery operation", exact=True)
                    expect(card).to_contain_text("In progress")
                    expect(card).to_contain_text("Fetching postings")
                    expect(card).to_contain_text("47%")
                    retry_count = card.locator("dl div").filter(has_text="Retry attempts")
                    expect(retry_count.locator("dd")).to_have_text("2")
                    expect(card).to_contain_text("A retry is planned.")
                    visible_text = panel.inner_text()
                    self.assertNotIn(private_params, visible_text)
                    self.assertNotIn(private_error, visible_text)
                    self.assertNotIn("OTHER_PROFILE_PRIVATE_SENTINEL", visible_text)

                    record_operation_progress(
                        store, operation_id, current_step="NORMALIZING", progress=63,
                        state="RUNNING", retry_count=2,
                        recovery_metadata={"action": "RETRY", "reason_code": "QUEUE_TIMEOUT"})
                    expect(card).to_contain_text("Normalizing results")
                    expect(card).to_contain_text("63%")

                    # Closing the SQLAlchemy pool and reloading forces a fresh SQLite
                    # connection; the Activity tab must read the persisted row again.
                    store.engine.dispose()
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    with page.expect_response(lambda item:
                            urlsplit(item.url).path == event_path):
                        navigate_to_tab(page, "Activity")
                    reloaded_panel = page.get_by_role(
                        "region", name="Saved operation progress", exact=True)
                    reloaded_card = reloaded_panel.get_by_role(
                        "article", name="Discovery operation", exact=True)
                    expect(reloaded_card).to_contain_text("Normalizing results")
                    expect(reloaded_card).to_contain_text("63%")
                    expect(reloaded_card).to_contain_text("2")

                    with store.engine.begin() as connection:
                        connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                            state="QUEUED", current_step="RETRY_WAIT", completed_at=None,
                            next_attempt_at="2026-10-11T12:00:00+00:00"))
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Activity")
                    expect(event_source_state).to_have_attribute(
                        "data-mjobs-progress-sse-opened", "true")
                    waiting = page.get_by_role("article", name="Discovery operation", exact=True)
                    expect(waiting).to_contain_text("Waiting to retry")
                    expect(waiting).to_contain_text("Next retry")
                    expect(waiting.locator('time[datetime="2026-10-11T12:00:00.000Z"]')).to_be_visible()

                    # Exercise the normal configured-source worker path while the
                    # mounted Activity EventSource observes its coarse collection
                    # marker. The collector is a local barrier, never a provider.
                    source_id = configure_source(store, "browser-progress-fixture", provider="greenhouse")
                    worker_operation_id = enqueue_operation(
                        store, "DISCOVER", "fixture",
                        {"source_id": source_id, "profile_ids": ["fixture"], "max_pages": 2,
                         "collection_contract": {"expected_count": 0}},
                    )
                    collector_entered = threading.Event()
                    release_collector = threading.Event()
                    worker_results = []
                    worker_errors = []

                    def controlled_collection(*_args, **_kwargs):
                        collector_entered.set()
                        if not release_collector.wait(10):
                            raise AssertionError("fixture collector release timed out")
                        # The bounded local fixture returns a sanitized result only.
                        return {"collection_result": {
                            "code": "OUTPUT_VALID", "observed_count": 0, "tail_matches": None,
                        }}

                    def run_worker():
                        try:
                            worker_results.append(execute_operation(worker_operation_id))
                        except Exception as error:
                            worker_errors.append(error)

                    environment = {
                        "MJOBS_DATABASE_URL": store.url,
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                        "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                    }
                    worker = threading.Thread(
                        target=run_worker,
                        name="mjobs-browser-operation-progress-worker",
                        daemon=True,
                    )
                    fallback_count_before = len(progress_get_requests)
                    page.evaluate("operationId => { window.__mjobsTargetOperationId = operationId; }",
                                  worker_operation_id)
                    worker_started = False
                    with patch.dict(os.environ, environment), patch(
                            "workers.tasks.collect_source", side_effect=controlled_collection):
                        try:
                            worker.start()
                            worker_started = True
                            self.assertTrue(collector_entered.wait(5),
                                            "worker did not reach controlled collector")
                            fetching = page.get_by_role(
                                "article", name="Discovery operation", exact=True,
                            ).filter(has_text="Fetching postings")
                            expect(fetching).to_be_visible()
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-operation", worker_operation_id)
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-state", "RUNNING")
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-step", "FETCHING_POSTINGS")
                            self.assertEqual(len(progress_get_requests), fallback_count_before,
                                             "active EventSource unexpectedly fell back to GET polling")
                            release_collector.set()
                            worker.join(timeout=10)
                            self.assertFalse(worker.is_alive(), "fixture discovery worker did not finish")
                            self.assertEqual(worker_errors, [])
                            self.assertEqual(worker_results[0]["status"], "COMPLETED")
                            completed = page.get_by_role(
                                "article", name="Discovery operation", exact=True,
                            ).filter(has_text="Completed")
                            expect(completed).to_be_visible()
                            expect(completed).to_contain_text("100%")
                            expect(completed).to_contain_text("Collection finished with validated results")
                            expect(completed).to_contain_text("Pages collected: 0 of 2")
                            expect(completed).to_contain_text("Observed results: 0")
                            expect(completed).to_contain_text("Collection and finalization time:")
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-state", "COMPLETED")
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-step", "COMPLETED")
                            expect(event_source_state).to_have_attribute(
                                "data-mjobs-progress-sse-percent", "100")
                            self.assertEqual(len(progress_get_requests), fallback_count_before,
                                             "worker update was observed after GET fallback began")
                        finally:
                            release_collector.set()
                            if worker_started:
                                worker.join(timeout=10)
                                self.assertFalse(worker.is_alive(), "fixture worker leaked during teardown")

                    # Reopen the SQLite connection pool, reload the mounted view,
                    # and verify terminal state through both API and Activity.
                    store.engine.dispose()
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    page.evaluate("operationId => { window.__mjobsTargetOperationId = operationId; }",
                                  worker_operation_id)
                    with page.expect_response(lambda item:
                            urlsplit(item.url).path == event_path):
                        navigate_to_tab(page, "Activity")
                    expect(event_source_state).to_have_attribute(
                        "data-mjobs-progress-sse-opened", "true")
                    expect(event_source_state).to_have_attribute(
                        "data-mjobs-progress-sse-operation", worker_operation_id)
                    expect(event_source_state).to_have_attribute(
                        "data-mjobs-progress-sse-state", "COMPLETED")
                    durable_response = page.request.get(origin + progress_path)
                    try:
                        self.assertEqual(durable_response.status, 200, durable_response.text())
                        durable_row = next(row for row in durable_response.json()["operations"]
                                           if row["operation_id"] == worker_operation_id)
                        self.assertEqual(durable_row["state"], "COMPLETED")
                        self.assertEqual(durable_row["current_step"], "COMPLETED")
                        self.assertEqual(durable_row["progress"], 100)
                        self.assertEqual(durable_row["collection_budget"]["stop_reason"],
                                         "SUCCESS_ARTIFACT_VERIFIED")
                        self.assertEqual(durable_row["collection_budget"]["collection_result"], {
                            "code": "OUTPUT_VALID", "observed_count": 0, "tail_matches": None,
                        })
                        self.assertIsNotNone(durable_row["completed_at"])
                        self.assertNotIn("params", durable_row)
                        self.assertNotIn("error", durable_row)
                        self.assertNotIn("source_url", durable_row)
                        self.assertNotIn("PRIVATE_OPERATION_PARAMS_SENTINEL", str(durable_row))
                    finally:
                        durable_response.dispose()
                    durable_card = page.get_by_role(
                        "article", name="Discovery operation", exact=True,
                    ).filter(has_text="Completed")
                    expect(durable_card).to_be_visible()
                    expect(durable_card).to_contain_text("100%")

                    other_path = "/profiles/other/operations/progress"
                    with page.expect_response(lambda item:
                            urlsplit(item.url).path == "/profiles/other/operations/progress/events"):
                        page.get_by_label("Active profile", exact=True).select_option("other")
                    other_response = page.request.get(origin + other_path)
                    try:
                        self.assertEqual(other_response.status, 200, other_response.text())
                        other_rows = other_response.json()["operations"]
                        self.assertEqual([item["operation_id"] for item in other_rows],
                                         [other_operation_id])
                        expect(page.get_by_role("region", name="Saved operation progress", exact=True)
                               ).to_contain_text("81%")
                        self.assertNotIn(operation_id, other_response.text())
                    finally:
                        other_response.dispose()
                    self.assertEqual(mounted.external_requests, [])
                    self.assertEqual(mounted.page_errors, [])
            finally:
                store.engine.dispose()

    def _assert_mounted_budget_cards(self, panel, primary_profile, fixture_origin):
        cards = panel.get_by_role("article", name="Discovery operation", exact=True)
        expect(cards).to_have_count(2)
        expected_cards = (
            ("Collection finished with validated results", "Operation status: Completed",
             "Current step: Completed", "100%", "Pages collected: 2 of 2", "Observed results: 2"),
            ("Collection stopped at its page limit", "Operation status: Blocked",
             "Current step: Finalizing", None, "Pages collected: 1 of 1", None),
        )
        for summary_text, status_label, step_text, percent_text, pages_text, observed_text in expected_cards:
            card = cards.filter(has_text=summary_text)
            expect(card).to_have_count(1)
            expect(card).to_be_visible()
            expect(card.get_by_label(status_label, exact=True)).to_be_visible()
            expect(card).to_contain_text(primary_profile)
            expect(card).to_contain_text(step_text)
            if percent_text is not None:
                expect(card).to_contain_text(percent_text)
            budget = card.get_by_role("region", name="Collection budget summary", exact=True)
            expect(budget).to_contain_text(pages_text)
            expect(budget).to_contain_text("Collection and finalization time:")
            if observed_text is not None:
                expect(budget).to_contain_text(observed_text)
            else:
                expect(budget).not_to_contain_text("Observed results:")
        panel_text = panel.inner_text()
        for forbidden in ("SUCCESS_ARTIFACT_VERIFIED", "PAGE_BUDGET_EXHAUSTED",
                          "OUTPUT_VALID", fixture_origin):
            self.assertNotIn(forbidden, panel_text)

    @unittest.skipUnless(
        os.environ.get("MJOBS_BROWSER_BUDGET_403_LIVE") == "1",
        "set MJOBS_BROWSER_BUDGET_403_LIVE=1 only in a coordinated Chromium slot",
    )
    def test_real_browser_collection_terminal_receipt_in_mounted_activity(self):
        primary_profile = "profile-mounted-budget-403-a"
        secondary_profile = "profile-mounted-budget-403-b"
        job_1_id, job_2_id = "mounted-budget-403-job-1", "mounted-budget-403-job-2"
        exhausted_1_id = "mounted-budget-403-exhausted-1"
        exhausted_2_id = "mounted-budget-403-exhausted-2"

        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-mounted-budget-403-")))
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            for profile_id, label, email in (
                (primary_profile, "Synthetic Budget Primary", "mounted-budget-primary@example.test"),
                (secondary_profile, "Synthetic Budget Secondary", "mounted-budget-secondary@example.test"),
            ):
                store.save_profile({**PROFILE, "id": profile_id, "name": label, "email": email})

            secondary_operation_id = enqueue_operation(store, "DISCOVER", secondary_profile, {
                "query": "SECONDARY_BUDGET_403_PRIVATE_SENTINEL",
                "request_id": "req-mounted-budget-403-secondary",
            })
            record_operation_progress(
                store, secondary_operation_id,
                current_step="NORMALIZING", progress=37, state="RUNNING",
            )

            fixture_state, fixture_origin = start_loopback_collection_fixture(cleanup)
            fixture_parts = urlsplit(fixture_origin)
            self.assertEqual((fixture_parts.scheme, fixture_parts.hostname), ("http", "127.0.0.1"))
            self.assertTrue(fixture_parts.port)

            two_page_tenant = "mounted-budget-403-two-page"
            one_page_tenant = "mounted-budget-403-one-page"
            environment = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                "MJOBS_OPERATION_TIMEOUT": "30",
                "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
                    two_page_tenant: fixture_origin,
                    one_page_tenant: fixture_origin,
                }),
            }
            cases = (
                {
                    "tenant": two_page_tenant,
                    "request_id": "req-mounted-budget-403-two-page",
                    "max_pages": 2,
                    "expected_tail": job_2_id,
                    "root_html": build_jsonld_posting_html(
                        job_1_id, fixture_origin, title="Synthetic Mounted Systems Engineer",
                        next_href="/next", include_pixel=True, mutate_json_ld=True,
                    ),
                    "next_html": build_jsonld_posting_html(
                        job_2_id, fixture_origin, title="Synthetic Mounted Platform Engineer",
                    ),
                    "expected_requests": {"/": 1, "/next": 1},
                    "expected_state": "COMPLETED",
                    "expected_step": "COMPLETED",
                    "expected_stop_reason": "SUCCESS_ARTIFACT_VERIFIED",
                    "expected_pages_consumed": 2,
                    "expected_result": {"code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True},
                },
                {
                    "tenant": one_page_tenant,
                    "request_id": "req-mounted-budget-403-one-page",
                    "max_pages": 1,
                    "expected_tail": exhausted_2_id,
                    "root_html": build_jsonld_posting_html(
                        exhausted_1_id, fixture_origin, title="Synthetic Mounted Exhausted Role",
                        next_href="/next", include_pixel=True,
                    ),
                    "next_html": build_jsonld_posting_html(
                        exhausted_2_id, fixture_origin, title="Synthetic Mounted Unreachable Page Two",
                    ),
                    "expected_requests": {"/": 1},
                    "expected_state": "BLOCKED",
                    "expected_step": "FINALIZING",
                    "expected_stop_reason": "PAGE_BUDGET_EXHAUSTED",
                    "expected_pages_consumed": 1,
                    "expected_result": None,
                },
            )

            operation_ids = []
            with patch.dict(os.environ, environment), TestClient(create_app(
                    store, "http://127.0.0.1:1", root,
                    "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                for case in cases:
                    source_id = configure_source(
                        store, case["tenant"], provider="browser", request_timeout=4)
                    fixture_state["requests"] = {}
                    fixture_state["root"] = case["root_html"]
                    fixture_state["next"] = case["next_html"]
                    response = client.post("/discovery", json={
                        "profile_id": primary_profile,
                        "source_id": source_id,
                        "request_id": case["request_id"],
                        "max_pages": case["max_pages"],
                        "collection_contract": {
                            "expected_count": 2,
                            "tail_key": "id",
                            "expected_tail": case["expected_tail"],
                            "required_item_fields": ["id", "position", "company"],
                        },
                    })
                    self.assertEqual(response.status_code, 202, response.text)
                    operation_id = response.json()["operation_id"]
                    operation_ids.append(operation_id)
                    result = execute_operation(operation_id)
                    self.assertEqual(result["status"], case["expected_state"], result)
                    self.assertEqual(fixture_state["requests"], case["expected_requests"])

                    store.engine.dispose()
                    with store.engine.connect() as connection:
                        operation = dict(connection.execute(select(m.operations).where(
                            m.operations.c.id == operation_id)).mappings().one())
                        terminal = dict(connection.execute(select(m.audit).where(
                            m.audit.c.entity_id == operation_id,
                            m.audit.c.action == "OPERATION_ATTEMPT_FINISHED",
                        )).mappings().one())
                        jobs = {row.requisition for row in connection.execute(select(m.jobs.c.requisition))}
                        postings = {row.source_job_id for row in connection.execute(select(m.postings.c.source_job_id))}
                        primary_matches = list(connection.execute(select(m.matches.c.job_id).where(
                            m.matches.c.profile_id == primary_profile)))
                        secondary_matches = list(connection.execute(select(m.matches.c.job_id).where(
                            m.matches.c.profile_id == secondary_profile)))
                    self.assertEqual(operation["state"], case["expected_state"])
                    self.assertEqual(operation["current_step"], case["expected_step"])
                    self.assertIsNotNone(operation["completed_at"])
                    self.assertEqual(terminal["payload"]["state"], case["expected_state"])
                    budget = terminal["payload"]["collection_budget"]
                    self.assertEqual(budget["stop_reason"], case["expected_stop_reason"])
                    self.assertEqual(budget["max_pages"], case["max_pages"])
                    self.assertEqual(budget["pages_consumed"], case["expected_pages_consumed"])
                    self.assertIs(type(budget["budget_consumed_ms"]), int)
                    self.assertGreaterEqual(budget["budget_consumed_ms"], 0)
                    self.assertEqual(budget["collection_result"], case["expected_result"])
                    self.assertEqual(jobs, {job_1_id, job_2_id})
                    self.assertEqual(postings, {job_1_id, job_2_id})
                    self.assertEqual(len(primary_matches), 2)
                    self.assertEqual(secondary_matches, [])

            with self._mounted_uvicorn(store, root) as ui_origin, \
                    self._mounted_browser(ui_origin) as mounted:
                expected_ui = urlsplit(ui_origin)
                self.assertEqual((expected_ui.scheme, expected_ui.hostname), ("http", "127.0.0.1"))
                self.assertTrue(expected_ui.port)
                self.assertNotEqual(ui_origin, fixture_origin)
                page = mounted.page
                primary_event_path = f"/profiles/{primary_profile}/operations/progress/events"
                secondary_event_path = f"/profiles/{secondary_profile}/operations/progress/events"

                page.goto(ui_origin, wait_until="domcontentloaded")
                page.evaluate(
                    "profileId => { localStorage.setItem('mjobs-profile', profileId); }",
                    primary_profile,
                )
                for dispose_pool in (False, True):
                    if dispose_pool:
                        store.engine.dispose()
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                        primary_profile)
                    with page.expect_response(lambda item:
                            urlsplit(item.url).path == primary_event_path):
                        navigate_to_tab(page, "Activity")
                    self._assert_mounted_budget_cards(
                        page.get_by_role("region", name="Saved operation progress", exact=True),
                        primary_profile,
                        fixture_origin,
                    )

                with page.expect_response(lambda item:
                        urlsplit(item.url).path == secondary_event_path):
                    page.get_by_label("Active profile", exact=True).select_option(secondary_profile)
                secondary_response = page.request.get(
                    f"{ui_origin}/profiles/{secondary_profile}/operations/progress")
                try:
                    self.assertEqual(secondary_response.status, 200, secondary_response.text())
                    self.assertEqual(
                        [item["operation_id"] for item in secondary_response.json()["operations"]],
                        [secondary_operation_id],
                    )
                    secondary_serialized = secondary_response.text()
                    for forbidden in (*operation_ids, primary_profile, fixture_origin):
                        self.assertNotIn(forbidden, secondary_serialized)
                finally:
                    secondary_response.dispose()

                secondary_panel = page.get_by_role(
                    "region", name="Saved operation progress", exact=True)
                expect(secondary_panel).to_contain_text(secondary_profile)
                expect(secondary_panel).to_contain_text("37%")
                expect(secondary_panel.get_by_role(
                    "region", name="Collection budget summary", exact=True)).to_have_count(0)
                secondary_text = secondary_panel.inner_text()
                self.assertNotIn(primary_profile, secondary_text)
                self.assertNotIn(fixture_origin, secondary_text)

                self.assertEqual(mounted.external_requests, [])
                self.assertEqual(mounted.websocket_requests, [])
                self.assertEqual(mounted.page_errors, [])
                self.assertTrue(mounted.captured_requests)
                self.assertTrue(all(
                    (urlsplit(url).scheme, urlsplit(url).netloc)
                    == (expected_ui.scheme, expected_ui.netloc)
                    for _method, url in mounted.captured_requests
                ))
                self.assertFalse(any(
                    fixture_origin in url for _method, url in mounted.captured_requests
                ))

    @unittest.skipUnless(
        os.environ.get("MJOBS_BROWSER_BUDGET_403_LIVE") == "1",
        "set MJOBS_BROWSER_BUDGET_403_LIVE=1 only in a coordinated Chromium slot",
    )
    def test_activity_browser_diagnostic_runs_only_after_explicit_request(self):
        """Mounted Activity reads a saved diagnostic; only Run diagnostic may queue one."""
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-activity-diagnostic-403-")))
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile_id = "activity-diagnostic-fixture"
            store.save_profile({**PROFILE, "id": profile_id,
                                "name": "Synthetic Activity Diagnostic",
                                "email": "activity-diagnostic@example.test"})
            other_profile_id = "activity-diagnostic-other"
            store.save_profile({**PROFILE, "id": other_profile_id,
                                "name": "Synthetic Other Activity Profile",
                                "email": "activity-diagnostic-other@example.test"})

            fixture, fixture_origin = start_loopback_collection_fixture(cleanup)
            fixture["root"] = build_jsonld_posting_html(
                "activity-diagnostic-parent-1", fixture_origin,
                title="Synthetic Activity Systems Engineer", next_href="/next",
            )
            fixture["next"] = build_jsonld_posting_html(
                "activity-diagnostic-parent-2", fixture_origin,
                title="Synthetic Activity Platform Engineer",
            )
            environment = {
                "MJOBS_DATABASE_URL": store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                "MJOBS_OPERATION_TIMEOUT": "30",
                "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({
                    "activity-diagnostic-browser": fixture_origin,
                }),
            }

            def snapshot_parent_and_products(parent_operation_id, source_id):
                with store.engine.connect() as connection:
                    parent = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == parent_operation_id)).mappings().one())
                    receipt = [dict(row) for row in connection.execute(select(m.audit).where(
                        m.audit.c.entity_id == parent_operation_id,
                        m.audit.c.action.in_(
                            ("OPERATION_ATTEMPT_FINISHED", "OPERATION_DEAD_LETTERED"),
                        ),
                    )).mappings()]
                    jobs = [dict(row) for row in connection.execute(
                        select(m.jobs).order_by(m.jobs.c.id)).mappings()]
                    postings = [dict(row) for row in connection.execute(
                        select(m.postings).order_by(m.postings.c.id)).mappings()]
                    source = dict(connection.execute(select(m.job_sources).where(
                        m.job_sources.c.id == source_id)).mappings().one())
                return parent, receipt, jobs, postings, source

            with patch.dict(os.environ, environment):
                source_id = configure_source(
                    store, "activity-diagnostic-browser", provider="browser",
                    request_timeout=4,
                )
                parent_request = {
                    "profile_id": profile_id,
                    "source_id": source_id,
                    "request_id": "activity-diagnostic-parent",
                    "max_pages": 2,
                    "collection_contract": {
                        "expected_count": 2,
                        "tail_key": "id",
                        "expected_tail": "activity-diagnostic-parent-2",
                        "required_item_fields": ["id", "position", "company"],
                    },
                }
                with TestClient(create_app(
                        store, "http://127.0.0.1:1", root,
                        "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                    admitted = client.post("/discovery", json=parent_request)
                self.assertEqual(admitted.status_code, 202, admitted.text)
                parent_id = admitted.json()["operation_id"]
                self.assertEqual(execute_operation(parent_id)["status"], "COMPLETED")
                self.assertEqual(fixture["requests"], {"/": 1, "/next": 1})
                before = snapshot_parent_and_products(parent_id, source_id)

                diagnostic_post_path = (
                    f"/profiles/{profile_id}/collections/{parent_id}/diagnostic-reruns"
                )
                diagnostic_list_path = diagnostic_post_path
                diagnostic_posts = []
                with self._mounted_uvicorn(store, root) as origin, \
                        self._mounted_browser(origin) as mounted:
                    page = mounted.page
                    page.on("request", lambda request: diagnostic_posts.append(request)
                            if request.method == "POST" and
                            urlsplit(request.url).path == diagnostic_post_path else None)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate(
                        "profileId => localStorage.setItem('mjobs-profile', profileId)",
                        profile_id,
                    )
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile_id)
                    self.assertEqual(diagnostic_posts, [], "mount/reload queued a diagnostic")

                    navigate_to_tab(page, "Activity")
                    diagnostic_panel = page.get_by_role(
                        "region", name="Browser diagnostic", exact=True,
                    )
                    expect(diagnostic_panel).to_be_visible()
                    self.assertEqual(diagnostic_posts, [], "first diagnostic inspection queued work")
                    open_button = diagnostic_panel.get_by_role(
                        "button", name="Browser diagnostic", exact=True,
                    )
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and
                            urlsplit(response.url).path == diagnostic_list_path):
                        open_button.click()
                    run_button = diagnostic_panel.get_by_role(
                        "button", name="Run diagnostic", exact=True,
                    )
                    expect(run_button).to_be_visible()
                    self.assertEqual(diagnostic_posts, [],
                                     "opening the diagnostic inspection queued work")
                    self.assertEqual(fixture["requests"], {"/": 1, "/next": 1},
                                     "opening the diagnostic inspection recollected postings")

                    refresh_button = diagnostic_panel.get_by_role(
                        "button", name="Refresh diagnostic", exact=True,
                    )
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and
                            urlsplit(response.url).path == diagnostic_list_path):
                        refresh_button.click()
                    expect(run_button).to_be_visible()
                    self.assertEqual(diagnostic_posts, [], "diagnostic refresh queued work")
                    self.assertEqual(fixture["requests"], {"/": 1, "/next": 1},
                                     "diagnostic refresh recollected postings")

                    with page.expect_response(lambda response:
                            response.request.method == "POST" and
                            urlsplit(response.url).path == diagnostic_post_path) as posted:
                        run_button.click()
                    queued_response = posted.value
                    self.assertEqual(queued_response.status, 202, queued_response.text())
                    child_id = queued_response.json()["operation_id"]
                    self.assertEqual(len(diagnostic_posts), 1)
                    self.assertEqual(urlsplit(diagnostic_posts[0].url).netloc,
                                     urlsplit(origin).netloc)
                    payload = diagnostic_posts[0].post_data_json or {}
                    self.assertNotIn("url", payload)
                    self.assertNotIn("source_url", payload)
                    self.assertNotIn(fixture_origin, str(payload))
                    if "max_pages" in payload:
                        self.assertEqual(payload["max_pages"], 2)
                    self.assertRegex(
                        child_id, r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
                    )
                    worker_environment = {
                        name: os.environ[name]
                        for name in (
                            "PATH", "SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA",
                            "LOCALAPPDATA", "PLAYWRIGHT_BROWSERS_PATH",
                        )
                        if os.environ.get(name)
                    }
                    worker_environment.update(environment)
                    worker_environment.update({
                        "TEMP": str(root),
                        "TMP": str(root),
                        "PYTHONUTF8": "1",
                        "NO_PROXY": "127.0.0.1,localhost",
                        "no_proxy": "127.0.0.1,localhost",
                    })
                    worker_code = '''import json, sys
from packages.domain.operation_errors import OPERATION_ERROR_CATEGORIES, operation_error_category
from workers.tasks import execute_operation
result = execute_operation(sys.argv[1])
status = result.get("status")
if status not in {"COMPLETED", "BLOCKED", "FAILED", "CANCELLED", "DEAD_LETTERED", "DISCARDED", "ALREADY_CLAIMED_OR_CAPACITY"}:
    status = "UNKNOWN"
error = result.get("error_category")
if error is None:
    category = "NONE"
else:
    category = operation_error_category(error)
    if category not in OPERATION_ERROR_CATEGORIES:
        category = "UNCLASSIFIED"
print(json.dumps({"status": status, "error_category": category}, sort_keys=True))
'''
                    try:
                        worker_process = subprocess.run(
                            [sys.executable, "-c", worker_code, child_id],
                            cwd=ROOT,
                            env=worker_environment,
                            capture_output=True,
                            text=True,
                            timeout=90,
                            check=False,
                        )
                    except subprocess.TimeoutExpired:
                        self.fail(
                            "diagnostic worker timed out; "
                            "worker_status=TIMED_OUT error_category=WORKER_TIMEOUT"
                        )
                    if worker_process.returncode != 0:
                        self.fail(
                            "diagnostic worker process failed; "
                            "worker_status=PROCESS_FAILED "
                            "error_category=WORKER_PROCESS_FAILED"
                        )
                    try:
                        worker_receipt = json.loads(
                            worker_process.stdout.strip().splitlines()[-1]
                        )
                    except (IndexError, json.JSONDecodeError):
                        self.fail(
                            "diagnostic worker receipt was unreadable; "
                            "worker_status=INVALID_RECEIPT "
                            "error_category=WORKER_RECEIPT_INVALID"
                        )
                    if not isinstance(worker_receipt, dict):
                        self.fail(
                            "diagnostic worker receipt was invalid; "
                            "worker_status=INVALID_RECEIPT "
                            "error_category=WORKER_RECEIPT_INVALID"
                        )
                    worker_status = worker_receipt.get("status")
                    if not isinstance(worker_status, str) or worker_status not in {
                        "COMPLETED", "BLOCKED", "FAILED", "CANCELLED", "DEAD_LETTERED",
                        "DISCARDED", "ALREADY_CLAIMED_OR_CAPACITY", "UNKNOWN",
                    }:
                        worker_status = "UNKNOWN"
                    worker_error_category = worker_receipt.get("error_category")
                    if (
                        not isinstance(worker_error_category, str)
                        or worker_error_category not in OPERATION_ERROR_CATEGORIES | {
                            "NONE", "UNCLASSIFIED",
                        }
                    ):
                        worker_error_category = "UNCLASSIFIED"
                    self.assertEqual(
                        worker_status, "COMPLETED",
                        "diagnostic worker did not complete; "
                        f"worker_status={worker_status} "
                        f"error_category={worker_error_category}",
                    )
                    self.assertEqual(fixture["requests"], {"/": 2, "/next": 2})

                    with page.expect_response(lambda response:
                            response.request.method == "GET" and
                            urlsplit(response.url).path == diagnostic_list_path):
                        refresh_button.click()
                    refreshed_article = diagnostic_panel.get_by_role(
                        "article", name="Saved browser diagnostic", exact=True,
                    )
                    expect(refreshed_article).to_contain_text(
                        re.compile(r"diagnostic finished\.", re.IGNORECASE))
                    expect(refreshed_article).to_contain_text("Postings observed: 2")
                    detail_response = page.request.get(
                        f"{origin}/profiles/{profile_id}/diagnostic-reruns/{child_id}"
                    )
                    try:
                        self.assertEqual(detail_response.status, 200, detail_response.text())
                        detail = detail_response.json()
                        self.assertEqual(detail["state"], "COMPLETED")
                        self.assertEqual(detail["correctness"], "NOT_ESTABLISHED")
                        self.assertEqual(detail["interpretation"],
                                         "AGREEMENT_IS_NOT_CORRECTNESS")
                        self.assertEqual(detail["diagnostic_result"]["budget"]["max_pages"], 2)
                        self.assertEqual(detail["diagnostic_result"]["budget"]["pages_consumed"], 2)
                        self.assertEqual(detail["diagnostic_result"]["counts"]["items_observed"], 2)
                    finally:
                        detail_response.dispose()

                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile_id)
                    navigate_to_tab(page, "Activity")
                    saved_panel = page.get_by_role(
                        "region", name="Browser diagnostic", exact=True,
                    )
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and
                            urlsplit(response.url).path == diagnostic_list_path):
                        saved_panel.get_by_role(
                            "button", name="Browser diagnostic", exact=True,
                        ).click()
                    saved_article = saved_panel.get_by_role(
                        "article", name="Saved browser diagnostic", exact=True,
                    )
                    expect(saved_article).to_contain_text(
                        re.compile(r"diagnostic finished\.", re.IGNORECASE))
                    expect(saved_article).to_contain_text("Postings observed: 2")
                    self.assertEqual(len(diagnostic_posts), 1,
                                     "reloading or viewing the saved child queued another diagnostic")
                    self.assertEqual(fixture["requests"], {"/": 2, "/next": 2},
                                     "viewing the saved child recollected postings")

                    other_events_path = (
                        f"/profiles/{other_profile_id}/operations/progress/events"
                    )
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == other_events_path):
                        page.get_by_label("Active profile", exact=True).select_option(
                            other_profile_id)
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                        other_profile_id)
                    expect(page.get_by_role(
                        "button", name="Browser diagnostic", exact=True)).to_have_count(0)
                    expect(page.get_by_role(
                        "button", name="Run diagnostic", exact=True)).to_have_count(0)
                    self.assertEqual(len(diagnostic_posts), 1,
                                     "switching profiles posted a diagnostic")
                    self.assertEqual(fixture["requests"], {"/": 2, "/next": 2},
                                     "switching profiles recollected postings")
                    self.assertEqual(mounted.external_requests, [])
                    self.assertEqual(mounted.page_errors, [])

                self.assertEqual(snapshot_parent_and_products(parent_id, source_id), before)


if __name__ == "__main__":
    unittest.main()
