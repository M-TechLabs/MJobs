"""Connected fixture coverage for manual Jobs collection and operation receipts."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from tests.browser.jobs_ui import open_job_tools

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def local_collection_workspace(*, source_enabled=True, include_source=True):
    with tempfile.TemporaryDirectory(prefix="mjobs-jobs-manual-collection-") as directory:
        root = Path(directory)
        store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        try:
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})
            source_id = configure_source(store, "manual-collection-board", provider="greenhouse",
                                         enabled=source_enabled)
            source_ids = [source_id if include_source else "missing-enabled-source"]
            save_search_profile(store, {
                "id": "manual-search", "profile_id": "fixture", "name": "Manual search",
                "enabled": True, "include_titles": ["Synthetic title"], "source_ids": source_ids,
            })
            save_search_profile(store, {
                "id": "other-search", "profile_id": "other", "name": "Other search",
                "enabled": True, "include_titles": ["Synthetic title"], "source_ids": [source_id],
            })
        except BaseException:
            store.engine.dispose()
            raise

        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(
            create_app(store, "http://127.0.0.1:1", root,
                       "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
            log_level="error", timeout_graceful_shutdown=3,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        try:
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise AssertionError("Isolated manual-collection API did not start")
                time.sleep(0.02)
            yield store, origin, source_id
        finally:
            server.should_exit = True
            thread.join(timeout=15)
            sock.close()
            store.engine.dispose()
            if thread.is_alive():
                raise AssertionError("Isolated manual-collection API did not stop")


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class JobsManualCollectionBrowserTests(unittest.TestCase):
    def open_jobs(self, page, origin):
        page.goto(origin, wait_until="domcontentloaded")
        page.evaluate("""() => {
            localStorage.setItem('mjobs-profile', 'fixture');
            localStorage.setItem('mjobs-search-profile:fixture', 'manual-search');
            localStorage.setItem('mjobs-search-profile:other', 'other-search');
        }""")
        page.reload(wait_until="domcontentloaded")
        saved_search = page.get_by_label("Saved search profile", exact=True)
        expect(saved_search.locator("option[value='manual-search']")).to_have_count(1)
        saved_search.select_option("manual-search")
        expect(saved_search).to_have_value("manual-search")
        open_job_tools(page)
        panel = page.locator('section[aria-label="Collect jobs for saved search"]:visible').first
        expect(panel).to_be_visible()
        page.wait_for_load_state("networkidle")
        page.wait_for_function("""() => ![...document.querySelectorAll('div.notice[role="status"]')]
          .some(item => item.textContent?.trim().endsWith('…'))""")
        return panel

    def finish_operation(self, store, operation_id, state, error=None):
        finished_at = datetime.now(timezone.utc).isoformat()
        with store.engine.begin() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            self.assertEqual(operation["kind"], "DISCOVER")
            self.assertEqual(operation["entity_id"], "fixture")
            self.assertEqual(operation["params"]["search_profile_id"], "manual-search")
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id).values(
                    state=state, error=error, attempt_count=1,
                    last_attempt_at=finished_at, updated_at=finished_at,
                ))

    def test_selected_search_queues_and_reads_back_real_operation_scope(self):
        with local_collection_workspace() as (store, origin, source_id):
            external = []
            requests = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()

                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", local_only)
                context.on("request", lambda request: requests.append((request.method, request.url)))
                page = context.new_page()
                page.set_default_timeout(8000)
                panel = self.open_jobs(page, origin)
                collect = panel.get_by_role("button", name="Collect manual-collection-board for Manual search", exact=True)

                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/sources/{source_id}/collect"
                        and response.request.method == "POST") as queued:
                    collect.click()
                self.assertEqual(queued.value.status, 202)
                body = json.loads(queued.value.request.post_data or "{}")
                self.assertEqual(body["profile_id"], "fixture")
                self.assertEqual(body["search_profile_id"], "manual-search")
                self.assertTrue(body["request_id"])
                operation_id = queued.value.json()["operation_id"]
                expect(page.get_by_text(operation_id, exact=True).first).to_be_visible()
                pending_receipt = page.locator('[aria-label="Saved-search collection operation"]')\
                    .filter(has_text="operation is queued")
                expect(pending_receipt.first).to_be_visible()

                self.finish_operation(store, operation_id, "COMPLETED")
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/operations/{operation_id}"
                        and response.json().get("state") == "COMPLETED"):
                    pass
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == "/jobs"
                        and parse_qs(urlsplit(response.url).query).get("search_profile_id") == ["manual-search"]):
                    pass
                expect(page.get_by_text(operation_id, exact=True).first).to_be_visible()
                completed_receipt = page.locator('[aria-label="Saved-search collection operation"]')\
                    .filter(has_text="Collection completed")
                expect(completed_receipt.first).to_be_visible()
                operation = page.request.get(f"{origin}/operations/{operation_id}")
                self.assertEqual(operation.status, 200)
                record = operation.json()
                self.assertEqual(record["entity_id"], "fixture")
                self.assertEqual(record["kind"], "DISCOVER")
                self.assertEqual(record["params"]["search_profile_id"], "manual-search")
                self.assertEqual(record["params"]["source_id"], source_id)

                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/sources/{source_id}/collect"
                        and response.request.method == "POST") as failed_queue:
                    collect.click()
                failed_id = failed_queue.value.json()["operation_id"]
                self.finish_operation(store, failed_id, "FAILED", "SOURCE_BACKOFF")
                with page.expect_response(lambda response:
                        urlsplit(response.url).path == f"/operations/{failed_id}"
                        and response.json().get("state") == "FAILED"):
                    pass
                failed_receipt = page.locator('[aria-label="Saved-search collection operation"]')\
                    .filter(has_text="Collection failed: SOURCE_BACKOFF")
                expect(failed_receipt.first).to_be_visible()

                page.get_by_label("Active profile", exact=True).select_option("other")
                other_panel = page.locator('section[aria-label="Collect jobs for saved search"]:visible').last
                page.get_by_label("Saved search profile", exact=True).select_option("other-search")
                expect(other_panel.get_by_role("button", name="Collect manual-collection-board for Other search", exact=True))\
                    .to_be_visible()
                expect(other_panel.locator('[aria-label="Saved-search collection operation"]')
                       .filter(has_text=operation_id)).to_have_count(0)
                self.assertEqual(external, [])
                self.assertTrue(any(method == "GET" and urlsplit(url).path == "/jobs"
                                    and parse_qs(urlsplit(url).query).get("search_profile_id") == ["manual-search"]
                                    for method, url in requests))
                context.close()
                browser.close()

    def test_no_enabled_allowed_source_disables_collection(self):
        with local_collection_workspace(source_enabled=False) as (_store, origin, _source_id):
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()
                context.route("**/*", lambda route: route.continue_()
                              if urlsplit(route.request.url).netloc == urlsplit(origin).netloc
                              else route.abort())
                page = context.new_page()
                panel = self.open_jobs(page, origin)
                expect(panel).to_contain_text("No enabled source is allowed by this saved search")
                expect(panel.get_by_role("button", name="Manage sources")).to_be_enabled()
                expect(panel.get_by_role("button", name="Collect", exact=False)).to_have_count(0)
                context.close()
                browser.close()
