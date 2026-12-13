"""Connected browser proof for safe, durable operation progress in Activity."""
from pathlib import Path
from contextlib import ExitStack
import os
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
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

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external_requests = []
            progress_get_requests = []
            page_errors = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated operation-progress API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    browser_cleanup.callback(browser.close)
                    browser_cleanup.callback(context.close)

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    context.add_init_script("""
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
                    """)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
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
                    self.assertEqual(external_requests, [])
                    self.assertEqual(page_errors, [])
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Operation-progress API server did not stop")


if __name__ == "__main__":
    unittest.main()
