"""Connected FIXTURE recovery acceptance for profile title suggestions."""
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from tests.browser.jobs_ui import open_job_tools

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class SearchProfileSuggestionRetryBrowserTests(unittest.TestCase):
    def test_failed_load_can_retry_then_explicit_add_survives_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-search-profile-suggestion-retry-") as directory:
            root = Path(directory)
            database = root / "browser.db"
            store = Store(f"sqlite:///{database.as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            save_search_profile(store, {
                "id": "fixture-search", "profile_id": "fixture", "name": "Alex search",
                "enabled": True, "include_titles": ["System Administrator"],
                "remote": "REQUIRED", "employment_types": [], "source_ids": [],
            })

            profile_version = store.profile("fixture")["version"]
            with store.engine.begin() as connection:
                template = dict(connection.execute(select(m.jobs).limit(1)).mappings().one())
                title = "Infrastructure Support Engineer"
                job_id = identity("browser-search-profile-suggestion-retry", title)
                connection.execute(m.jobs.insert().values(**{
                    **template, "id": job_id, "title": title,
                    "requisition": "suggestion-retry-" + job_id[:18],
                }))
                connection.execute(m.matches.insert().values(
                    id=identity("browser-search-profile-suggestion-retry-match", title),
                    job_id=job_id, profile_id="fixture", profile_version=profile_version,
                    score=92, missing=[],
                    components={"fixture": "synthetic current strong-match evidence"},
                ))

            store.engine.dispose()
            store = Store(f"sqlite:///{database.as_posix()}")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            suggestion_requests = []
            external_requests = []
            blocked_writes = []
            accepted_profile_writes = []
            submission_requests = []
            explicit_add_started = False
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated title-suggestion API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_fixture_with_one_failure(route):
                        nonlocal explicit_add_started
                        request = route.request
                        parsed = urlsplit(request.url)
                        if parsed.netloc != urlsplit(origin).netloc:
                            external_requests.append(request.url)
                            route.abort()
                        elif any(segment in parsed.path.lower()
                                 for segment in ("/submit", "/mock-run", "/apply")):
                            submission_requests.append((request.method, request.url))
                            route.abort()
                        elif parsed.path == "/profiles/fixture/search-profile-suggestions":
                            suggestion_requests.append(request.url)
                            if len(suggestion_requests) == 1:
                                route.fulfill(status=503, json={
                                    "detail": "synthetic temporary suggestions outage"})
                            else:
                                route.continue_()
                        elif request.method not in {"GET", "HEAD"}:
                            if (explicit_add_started and request.method == "PUT"
                                    and parsed.path == "/search-profiles"):
                                accepted_profile_writes.append(request)
                                route.continue_()
                            else:
                                blocked_writes.append((request.method, request.url))
                                route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_fixture_with_one_failure)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    open_job_tools(page)

                    suggestions_section = page.locator("section").filter(
                        has=page.get_by_role("heading", name="Suggested job titles", exact=True))
                    profile_selector = page.get_by_label(
                        "Search profile for suggested titles", exact=True)
                    expect(profile_selector.locator("option", has_text="Alex search")).to_have_count(1)
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path ==
                            "/profiles/fixture/search-profile-suggestions") as failed_response:
                        profile_selector.select_option("fixture-search")
                    self.assertEqual(failed_response.value.status, 503)

                    expect(suggestions_section.get_by_role("alert")).to_contain_text(
                        re.compile("suggest", re.IGNORECASE))
                    retry = suggestions_section.get_by_role(
                        "button", name=re.compile("retry", re.IGNORECASE))
                    expect(retry).to_be_visible()
                    self.assertEqual(len(suggestion_requests), 1)

                    def read_profile():
                        return page.request.get(
                            origin + "/search-profiles/fixture-search").json()
                    before_retry = read_profile()
                    original_criteria = before_retry["criteria"]
                    self.assertEqual(original_criteria["include_titles"], ["System Administrator"])
                    self.assertEqual(original_criteria["remote"], "REQUIRED")
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(accepted_profile_writes, [])

                    with page.expect_response(lambda response:
                            urlsplit(response.url).path ==
                            "/profiles/fixture/search-profile-suggestions") as retried_response:
                        retry.click()
                    self.assertEqual(retried_response.value.status, 200)
                    suggestions = suggestions_section.get_by_role(
                        "list", name="Related title suggestions", exact=True)
                    expect(suggestions.get_by_text(title, exact=True)).to_be_visible()
                    expect(suggestions.locator("li").filter(has_text=title).get_by_label(
                        "Strong-match evidence", exact=True)).to_contain_text(
                        re.compile(r"1\s+current\s+strong\s+match", re.IGNORECASE))
                    self.assertEqual(len(suggestion_requests), 2)
                    after_retry = read_profile()
                    self.assertEqual(after_retry["criteria"], original_criteria)
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(accepted_profile_writes, [])

                    explicit_add_started = True
                    add_suggestion = page.get_by_role("button", name=(
                        "Add Infrastructure Support Engineer to Alex search"), exact=True)
                    expect(add_suggestion).to_be_enabled()
                    with page.expect_request(lambda request: request.method == "PUT"
                            and urlsplit(request.url).path == "/search-profiles") as add_request:
                        add_suggestion.click()
                    self.assertEqual(add_request.value.post_data_json["profile_id"], "fixture")
                    self.assertEqual(add_request.value.post_data_json["include_titles"], [
                        "System Administrator", "Infrastructure Support Engineer"])
                    page.reload(wait_until="domcontentloaded")
                    readback = page.request.get(
                        origin + "/search-profiles/fixture-search").json()
                    self.assertEqual(readback["profile_id"], "fixture")
                    self.assertEqual(readback["criteria"]["include_titles"], [
                        "System Administrator", "Infrastructure Support Engineer"])
                    self.assertEqual(readback["criteria"]["remote"], "REQUIRED")
                    self.assertEqual(len(accepted_profile_writes), 1)
                    self.assertEqual(blocked_writes, [])
                    self.assertEqual(external_requests, [])
                    self.assertEqual(submission_requests, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated title-suggestion API did not stop")


if __name__ == "__main__":
    unittest.main()
