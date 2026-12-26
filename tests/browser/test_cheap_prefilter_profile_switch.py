"""Connected FIXTURE browser coverage for profile-scoped preview state."""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from tests.browser.jobs_ui import open_job_tools

ROOT = Path(__file__).resolve().parents[2]
SEARCH_A = "prefilter-profile-switch-a"
SEARCH_B = "prefilter-profile-switch-b"
SEARCH_C = "prefilter-profile-switch-c"
PATH_A = f"/profiles/fixture/search-profiles/{SEARCH_A}/cheap-prefilter-preview"
PATH_B = f"/profiles/fixture/search-profiles/{SEARCH_B}/cheap-prefilter-preview"
PATH_C = f"/profiles/other/search-profiles/{SEARCH_C}/cheap-prefilter-preview"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CheapPrefilterProfileSwitchBrowserTests(unittest.TestCase):
    def _seed_posting(self, store, source_id, suffix, title, description):
        company_id = f"profile-switch-company-{suffix}"
        job_id = f"profile-switch-job-{suffix}"
        raw = {
            "source_job_id": suffix,
            "title": title,
            "company": f"Synthetic {suffix}",
            "description": description,
            "skills": [],
            "location": "Remote",
        }
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": company_id, "name": raw["company"], "domain": "",
            })
            upsert(connection, m.jobs, {
                "id": job_id, "company_id": company_id, "requisition": suffix,
                "title": title, "description": description, "skills": [],
                "location": "Remote", "remote_type": "REMOTE",
            })
            upsert(connection, m.postings, {
                "id": f"profile-switch-posting-{suffix}", "job_id": job_id,
                "source": source_id, "source_job_id": suffix,
                "source_url": "https://source.example.test/feed",
                "application_url": f"https://jobs.example.test/apply/{suffix}",
                "raw": raw, "fetched_at": "2026-10-08T00:00:00Z",
            })

    @staticmethod
    def _save_search(store, search_id, profile_id, name, source_id, title, keyword):
        return save_search_profile(store, {
            "id": search_id,
            "profile_id": profile_id,
            "name": name,
            "enabled": False,
            "include_titles": [title],
            "exclude_titles": [],
            "required_keywords": [keyword],
            "optional_keywords": [],
            "excluded_keywords": [],
            "exact_phrases": [],
            "employment_types": [],
            "source_ids": [source_id],
        })

    def test_delayed_preview_result_and_error_stay_with_their_profile_and_search(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-prefilter-profile-switch-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'browser.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})

            fixture_source = configure_source(store, "profile-switch-fixture")
            other_source = configure_source(store, "profile-switch-other")
            self._save_search(store, SEARCH_A, "fixture", "Delayed systems search",
                              fixture_source, "Systems Administrator", "Linux")
            self._save_search(store, SEARCH_B, "fixture", "Current data search",
                              fixture_source, "Data Engineer", "Python")
            self._save_search(store, SEARCH_C, "other", "Other profile accountant search",
                              other_source, "Accountant", "Finance")

            self._seed_posting(store, fixture_source, "a-system-match",
                               "Systems Administrator", "Linux system operations")
            self._seed_posting(store, fixture_source, "a-network-reject",
                               "Network Engineer", "Linux network operations")
            self._seed_posting(store, fixture_source, "b-data-match-1",
                               "Data Engineer", "Python analytics")
            self._seed_posting(store, fixture_source, "b-data-match-2",
                               "Data Engineer", "Python pipelines")
            self._seed_posting(store, fixture_source, "b-analyst-reject",
                               "Business Analyst", "Python reporting")
            self._seed_posting(store, other_source, "c-accountant-match",
                               "Accountant", "Finance close")

            with store.engine.connect() as connection:
                original_postings = [dict(row) for row in connection.execute(
                    select(m.postings).order_by(m.postings.c.id)).mappings()]
                original_searches = [dict(row) for row in connection.execute(
                    select(m.search_profiles).order_by(m.search_profiles.c.id)).mappings()]
            store.engine.dispose()
            store = Store(database_url)

            a_ready, release_a = threading.Event(), threading.Event()
            c_ready, release_c = threading.Event(), threading.Event()
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")

            @app.middleware("http")
            async def hold_preview_responses(request, call_next):
                if request.method == "POST" and request.url.path == PATH_C:
                    c_ready.set()
                    await asyncio.to_thread(release_c.wait, 10)
                    return JSONResponse({"detail": "synthetic delayed preview failure"}, status_code=503)
                response = await call_next(request)
                if request.method == "POST" and request.url.path == PATH_A:
                    a_ready.set()
                    await asyncio.to_thread(release_a.wait, 10)
                return response

            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external_requests = []
            application_or_ai_posts = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated profile-switch preview API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        request = route.request
                        if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(request.url)
                            route.abort()
                            return
                        if request.method == "POST" and (
                                "/applications" in request.url or "/ai/" in request.url
                                or "evaluation" in request.url):
                            application_or_ai_posts.append(request.url)
                        route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)

                    def await_preview_gate(event, message):
                        deadline = time.monotonic() + 8
                        # Allow Playwright to continue the loopback request while the server waits.
                        while not event.is_set() and time.monotonic() < deadline:
                            page.wait_for_timeout(20)
                        self.assertTrue(event.is_set(), message)

                    prefilter = page.get_by_role("region", name="Cheap job title and keyword prefilter")
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    open_job_tools(page)

                    search = page.get_by_label("Saved search profile", exact=True)
                    expect(search.locator("option", has_text="Delayed systems search")).to_have_count(1)
                    search.select_option(SEARCH_A)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Systems Administrator")
                    page.get_by_role("button", name="Preview title and keyword filter",
                                     exact=True).click()
                    await_preview_gate(a_ready, "First preview did not reach the response gate")

                    # Switch searches while the old profile-scoped request is unresolved.
                    search.select_option(SEARCH_B)
                    expect(search).to_have_value(SEARCH_B)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Data Engineer")
                    expect(page.get_by_role("region", name="Prefilter stage counts")).to_have_count(0)
                    expect(prefilter.get_by_role("alert")).to_have_count(0)

                    path_b = origin + PATH_B
                    with page.expect_response(lambda response: response.url == path_b) as current_preview:
                        page.get_by_role("button", name="Preview title and keyword filter",
                                         exact=True).click()
                    self.assertEqual(current_preview.value.status, 200)
                    counts = page.get_by_role("region", name="Prefilter stage counts")
                    expect(counts).to_contain_text("Captured: 5")
                    expect(counts).to_contain_text("Prefiltered candidates: 2")

                    with page.expect_response(
                        lambda response: response.url == origin + PATH_A, timeout=8000,
                    ) as delayed:
                        release_a.set()
                    old_result = delayed.value
                    old_result.body()
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                    self.assertEqual(old_result.status, 200)
                    expect(search).to_have_value(SEARCH_B)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Data Engineer")
                    expect(counts).to_contain_text("Captured: 5")
                    expect(counts).to_contain_text("Prefiltered candidates: 2")
                    expect(prefilter.get_by_role("alert")).to_have_count(0)

                    # A delayed failure from a different career profile must not leak back.
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    search = page.get_by_label("Saved search profile", exact=True)
                    expect(search).to_have_value("")
                    expect(search.locator("option", has_text="Other profile accountant search")).to_have_count(1)
                    search.select_option(SEARCH_C)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Accountant")
                    page.get_by_role("button", name="Preview title and keyword filter",
                                     exact=True).click()
                    await_preview_gate(c_ready, "Other-profile preview did not reach the response gate")

                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    search = page.get_by_label("Saved search profile", exact=True)
                    # Returning to a profile restores that profile's saved selection.
                    expect(search.locator("option", has_text="Current data search")).to_have_count(1)
                    expect(search).to_have_value(SEARCH_B)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Data Engineer")
                    expect(prefilter.get_by_role("alert")).to_have_count(0)
                    expect(page.get_by_role("region", name="Prefilter stage counts")).to_have_count(0)

                    with page.expect_response(
                        lambda response: response.url == origin + PATH_C, timeout=8000,
                    ) as delayed:
                        release_c.set()
                    old_error = delayed.value
                    old_error.body()
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                    self.assertEqual(old_error.status, 503)
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    expect(search).to_have_value(SEARCH_B)
                    expect(page.get_by_label("Included job titles", exact=True)).to_have_value(
                        "Data Engineer")
                    expect(prefilter.get_by_role("alert")).to_have_count(0)
                    expect(page.get_by_role("region", name="Prefilter stage counts")).to_have_count(0)

                    self.assertEqual(external_requests, [])
                    self.assertEqual(application_or_ai_posts, [])
                    context.close()
                    browser.close()
            finally:
                release_a.set()
                release_c.set()
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                with store.engine.connect() as connection:
                    persisted_postings = [dict(row) for row in connection.execute(
                        select(m.postings).order_by(m.postings.c.id)).mappings()]
                    persisted_searches = [dict(row) for row in connection.execute(
                        select(m.search_profiles).order_by(m.search_profiles.c.id)).mappings()]
                self.assertEqual(persisted_postings, original_postings)
                self.assertEqual(persisted_searches, original_searches)
                self.assertEqual(store.count("applications"), 0)
                self.assertEqual(store.count("ai_evaluation_runs"), 0)
                self.assertEqual(store.count("worker_operations"), 0)
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated profile-switch preview API did not stop")


if __name__ == "__main__":
    unittest.main()
