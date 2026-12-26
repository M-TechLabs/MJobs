"""Focused headless regression for Jobs filter and manual-capture validation state.

Validation stays with the input that failed instead of the global page banner:
filters show it inside the mobile sheet and beside desktop filters, recovery
clears it and restores results, and manual capture shows it in viewport and
clears it on Cancel without sending a write for client-side JSON errors.
"""
from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import text
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.browser.test_pipeline_layout_67 import _seed

ROOT = Path(__file__).resolve().parents[2]
COUNTED_TABLES = (
    m.jobs, m.companies, m.routes, m.postings, m.matches,
    m.applications, m.documents, m.operations, m.source_candidates,
)


def _table_counts(store: Store) -> dict[str, int]:
    with store.engine.connect() as connection:
        return {
            table.name: connection.execute(text(f"SELECT count(*) FROM {table.name}")).scalar_one()
            for table in COUNTED_TABLES
        }


def _in_viewport_and_hit(page, selector: str) -> bool:
    return page.evaluate(
        """selector => {
          const element = document.querySelector(selector);
          if (!element) return false;
          const rect = element.getBoundingClientRect();
          if (rect.top < 0 || rect.bottom > innerHeight) return false;
          const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
          return Boolean(hit && element.contains(hit));
        }""",
        selector,
    )


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class JobsValidationRecoveryBrowserTests(unittest.TestCase):
    def test_filter_recovery_and_manual_capture_cancel_at_three_viewports(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-jobs-validation-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'validation.db').as_posix()}")
            _seed(store)
            baseline = _table_counts(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                           operation_mode="FIXTURE"),
                log_level="error", access_log=False, timeout_graceful_shutdown=2))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external: list[str] = []
            page_errors: list[str] = []
            final_counts: dict[str, int] | None = None
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Jobs validation API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height, theme in (
                            (320, 800, "light"), (390, 844, "dark"), (1440, 900, "light")):
                            with self.subTest(viewport=f"{width}x{height}", theme=theme):
                                context = browser.new_context(
                                    viewport={"width": width, "height": height},
                                    reduced_motion="reduce", service_workers="block")
                                try:
                                    self._run_viewport(
                                        context, origin, width, height, theme,
                                        external, page_errors)
                                finally:
                                    context.close()
                    finally:
                        browser.close()
                final_counts = _table_counts(store)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

            self.assertFalse(thread.is_alive(), "Isolated Jobs validation API did not stop")
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(final_counts, baseline)

    def test_non_validation_jobs_failure_and_saved_capture_refresh_visibility(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-jobs-failure-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'failure.db').as_posix()}")
            _seed(store)
            baseline = _table_counts(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                           operation_mode="FIXTURE"),
                log_level="error", access_log=False, timeout_graceful_shutdown=2))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external: list[str] = []
            page_errors: list[str] = []
            final_counts: dict[str, int] | None = None
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Jobs failure API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context(
                            viewport={"width": 390, "height": 844},
                            reduced_motion="reduce", service_workers="block")
                        try:
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile','fixture');"
                                "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
                                "localStorage.setItem('mjobs-theme','light');")
                            state = {
                                "fail_next_jobs": False,
                                "fail_next_profiles": False,
                                "jobs_failures": 0,
                                "profile_failures": 0,
                            }
                            posts: list[tuple[str, str]] = []

                            def guard(route):
                                url = urlsplit(route.request.url)
                                if url.netloc != urlsplit(origin).netloc:
                                    external.append(route.request.url)
                                    return route.abort()
                                if route.request.method != "GET":
                                    posts.append((route.request.method, url.path))
                                if (state["fail_next_jobs"] and route.request.method == "GET"
                                        and url.path == "/jobs"):
                                    state["fail_next_jobs"] = False
                                    state["jobs_failures"] += 1
                                    return route.fulfill(
                                        status=503, content_type="application/json",
                                        body=json.dumps({"detail": "Synthetic local load failure"}))
                                if (state["fail_next_profiles"] and route.request.method == "GET"
                                        and url.path == "/profiles"):
                                    state["fail_next_profiles"] = False
                                    state["profile_failures"] += 1
                                    return route.fulfill(
                                        status=503, content_type="application/json",
                                        body=json.dumps({"detail": "Synthetic local refresh failure"}))
                                if (route.request.method == "GET"
                                        and url.path == "/operations/synthetic-refresh"):
                                    return route.fulfill(
                                        status=200, content_type="application/json",
                                        body=json.dumps({
                                            "id": "synthetic-refresh", "kind": "MATCHES",
                                            "entity_id": "fixture", "state": "COMPLETED",
                                            "error": None, "attempt_count": 1,
                                            "updated_at": "2026-12-26T00:00:00Z",
                                            "current_step": None, "next_attempt_at": None,
                                            "params": {},
                                        }))
                                route.continue_()

                            context.route("**/*", guard)

                            def complete_matches(route):
                                route.fulfill(
                                    status=202, content_type="application/json",
                                    body=json.dumps({"operation_id": "synthetic-refresh"}))

                            context.route("**/matches", complete_matches)
                            page = context.new_page()
                            page.set_default_timeout(8000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))
                            page.goto(origin, wait_until="domcontentloaded")
                            page.wait_for_selector("main")
                            page.locator(
                                'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
                            ).first.click()
                            expect(page.locator(".job-card").first).to_be_visible()

                            # A genuine non-422 /jobs failure uses the results ErrorState.
                            state["fail_next_jobs"] = True
                            with page.expect_response(
                                lambda response: "/jobs?" in response.url and response.status == 503
                            ) as failed:
                                page.get_by_role("searchbox", name="Search jobs").fill("Synthetic")
                            self.assertEqual(failed.value.status, 503)
                            load_error = page.locator(".jobs-screen .error-state")
                            expect(load_error).to_be_visible()
                            expect(load_error).to_contain_text("Could not load jobs")
                            expect(load_error).to_contain_text("Synthetic local load failure")
                            expect(page.locator(".jobs-filter-error")).to_have_count(0)
                            expect(page.locator("main > .alert")).to_have_count(0)
                            expect(page.locator(".jobs-filters-shell")).not_to_contain_text(
                                "Check these filters")
                            self.assertEqual(state["jobs_failures"], 1)
                            with page.expect_response(
                                lambda response: "/jobs?" in response.url and response.status == 200
                            ):
                                load_error.get_by_role("button", name="Retry jobs").click()
                            expect(load_error).to_have_count(0)
                            expect(page.locator(".job-card")).to_have_count(6)

                            # A successful capture followed by a scripted local refresh failure stays visible.
                            page.get_by_role(
                                "button", name="Capture a job", exact=True).first.click()
                            form = page.get_by_role("form", name="Manual job capture")
                            expect(form).to_be_visible()
                            form.get_by_role("textbox", name="Job title", exact=True).fill(
                                "Synthetic Saved Refresh Role")
                            form.get_by_role("textbox", name="Company", exact=True).fill(
                                "Synthetic Saved Refresh Co")
                            form.get_by_label("Job description", exact=True).fill(
                                "Synthetic saved capture with failed refresh check.")
                            form.get_by_label("Job reference URL", exact=True).fill(
                                "https://jobs.example.invalid/role/saved-refresh")
                            form.get_by_label("Other source fields (JSON)", exact=False).fill(
                                '{"original_level":"unspecified"}')
                            state["fail_next_profiles"] = True
                            save = form.get_by_role("button", name="Save captured job", exact=True)
                            save.scroll_into_view_if_needed()
                            with page.expect_response(
                                lambda response: response.url == origin + "/jobs/manual"
                                and response.request.method == "POST"
                            ) as created:
                                save.click()
                            self.assertEqual(created.value.status, 201)
                            expect(form).to_have_count(0)
                            followup = page.locator(".jobs-capture-followup-error")
                            expect(followup).to_be_visible()
                            expect(followup).to_contain_text("Job saved, refresh needed")
                            expect(followup).to_contain_text("do not submit it again")
                            expect(page.locator("main > .alert")).to_have_count(0)
                            self.assertTrue(_in_viewport_and_hit(
                                page, ".jobs-capture-followup-error"))
                            self.assertEqual(state["profile_failures"], 1)
                            self.assertEqual(
                                [item for item in posts if item == ("POST", "/jobs/manual")],
                                [("POST", "/jobs/manual")])
                            self.assertEqual(
                                _table_counts(store)["canonical_jobs"],
                                baseline["canonical_jobs"] + 1)
                            expect(page.locator(".job-card")).to_have_count(7)
                            page.wait_for_timeout(450)
                            expect(followup).to_be_visible()
                            self.assertEqual(
                                [item for item in posts if item == ("POST", "/jobs/manual")],
                                [("POST", "/jobs/manual")])
                            self.assertEqual(external, [])
                        finally:
                            context.close()
                    finally:
                        browser.close()
                final_counts = _table_counts(store)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

            self.assertFalse(thread.is_alive(), "Isolated Jobs failure API did not stop")
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(
                final_counts["canonical_jobs"], baseline["canonical_jobs"] + 1)

    def _run_viewport(self, context, origin: str, width: int, height: int, theme: str,
                      external: list[str], page_errors: list[str]) -> None:
        context.add_init_script(
            "localStorage.setItem('mjobs-profile','fixture');"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
            f"localStorage.setItem('mjobs-theme','{theme}');")
        posts: list[tuple[str, str]] = []

        def guard(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                return route.abort()
            if route.request.method != "GET":
                posts.append((route.request.method, url.path))
            route.continue_()

        context.route("**/*", guard)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        page.wait_for_selector("main")
        if width <= 780:
            page.locator(
                'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
            ).first.click()
        else:
            navigate_to_tab(page, "Jobs")
        expect(page.locator(".job-card").first).to_be_visible()

        min_salary = 'input[aria-label="Minimum annual salary (USD)"]'
        max_salary = 'input[aria-label="Maximum annual salary (USD)"]'
        if width <= 780:
            page.locator(".jobs-filters-trigger").click()
            dialog = page.get_by_role("dialog", name="Filters")
            expect(dialog).to_be_visible()
            details = dialog.locator("details.jobs-filter-sheet-group").nth(1)
            details.locator("summary").click()
            expect(details).to_have_attribute("open", "")
            dialog.locator(min_salary).fill("90000")
            page.wait_for_timeout(350)
            with page.expect_response(
                lambda response: "/jobs?" in response.url and "salary_max=10000" in response.url
            ) as invalid:
                dialog.locator(max_salary).fill("10000")
            self.assertEqual(invalid.value.status, 422)
            alert = dialog.get_by_role("alert")
            expect(alert).to_be_visible()
            expect(alert).to_contain_text(
                "Minimum USD salary cannot exceed maximum for the selected pay period")
            expect(page.locator("main > .alert")).to_have_count(0)
            self.assertTrue(_in_viewport_and_hit(page, "dialog[open] .jobs-filter-error"))

            # Closing the sheet keeps the validation visible on the filter deck.
            dialog.get_by_role("button", name="Show results", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(page.locator(".jobs-filters-shell .jobs-filter-error")).to_be_visible()
            page.locator(".jobs-filters-trigger").click()
            dialog = page.get_by_role("dialog", name="Filters")
            expect(dialog.get_by_role("alert")).to_be_visible()
            min_input = dialog.locator(min_salary)
            max_input = dialog.locator(max_salary)
        else:
            page.locator(".jobs-filters-trigger").click()
            expect(page.get_by_role("region", name="Additional job filters")).to_be_visible()
            min_input = page.locator(min_salary)
            max_input = page.locator(max_salary)
            min_input.fill("90000")
            page.wait_for_timeout(350)
            with page.expect_response(
                lambda response: "/jobs?" in response.url and "salary_max=10000" in response.url
            ) as invalid:
                max_input.fill("10000")
            self.assertEqual(invalid.value.status, 422)
            alert = page.locator(".jobs-filter-error")
            expect(alert).to_be_visible()
            expect(alert).to_contain_text(
                "Minimum USD salary cannot exceed maximum for the selected pay period")
            expect(page.locator("main > .alert")).to_have_count(0)
            self.assertTrue(_in_viewport_and_hit(page, ".jobs-filters-shell .jobs-filter-error"))

        with page.expect_response(
            lambda response: "/jobs?" in response.url
            and "salary_min=" not in response.url
            and "salary_max=" not in response.url
            and response.status == 200
        ):
            min_input.fill("")
            max_input.fill("")
        expect(page.locator(".jobs-filter-error")).to_have_count(0)
        expect(page.get_by_role("alert")).to_have_count(0)
        expect(page.locator(".job-card")).to_have_count(6)
        if width <= 780:
            dialog.get_by_role("button", name="Show results", exact=True).click()
            expect(dialog).to_have_count(0)

        posts_before = list(posts)
        page.get_by_role("button", name="Capture a job", exact=True).first.click()
        form = page.get_by_role("form", name="Manual job capture")
        expect(form).to_be_visible()
        form.get_by_role("textbox", name="Job title", exact=True).fill(
            "Synthetic Input Error Role")
        form.get_by_role("textbox", name="Company", exact=True).fill(
            "Synthetic Input Error Co")
        form.get_by_label("Job description", exact=True).fill(
            "Synthetic manual capture validation check.")
        form.get_by_label("Job reference URL", exact=True).fill(
            "https://jobs.example.invalid/role/error")
        form.get_by_label("Other source fields (JSON)", exact=False).fill("{")
        save = form.get_by_role("button", name="Save captured job", exact=True)
        save.scroll_into_view_if_needed()
        save.click()
        validation = form.get_by_role("alert")
        expect(validation).to_be_visible()
        expect(validation).to_contain_text("Other source fields must be valid JSON.")
        expect(page.locator("main > .alert")).to_have_count(0)
        self.assertTrue(_in_viewport_and_hit(
            page, 'form[aria-label="Manual job capture"] .jobs-capture-error'))
        self.assertEqual(posts, posts_before)
        form.get_by_role("button", name="Cancel", exact=True).click()
        expect(form).to_have_count(0)
        expect(page.locator('[role="alert"]')).to_have_count(0)
        self.assertEqual(posts, posts_before)

        if width == 390:
            # Server-side validation also stays inside the form and clears on Cancel.
            page.get_by_role("button", name="Capture a job", exact=True).first.click()
            form = page.get_by_role("form", name="Manual job capture")
            form.get_by_role("textbox", name="Job title", exact=True).fill(
                "Synthetic Server Validation Role")
            form.get_by_role("textbox", name="Company", exact=True).fill(
                "Synthetic Server Validation Co")
            form.get_by_label("Job description", exact=False).fill(
                "Synthetic server validation check.")
            form.get_by_label("Job reference URL", exact=True).fill("")
            form.get_by_label("Application URL", exact=True).fill("")
            form.get_by_label("Other source fields (JSON)", exact=False).fill("{}")
            save = form.get_by_role("button", name="Save captured job", exact=True)
            with page.expect_response(
                lambda response: response.url == origin + "/jobs/manual"
                and response.request.method == "POST"
            ) as rejected:
                save.scroll_into_view_if_needed()
                save.click()
            self.assertEqual(rejected.value.status, 422)
            expect(form.get_by_role("alert")).to_contain_text(
                "Request rejected (422). Check the fields and try again.")
            expect(page.locator("main > .alert")).to_have_count(0)
            self.assertTrue(_in_viewport_and_hit(
                page, 'form[aria-label="Manual job capture"] .jobs-capture-error'))
            form.get_by_role("button", name="Cancel", exact=True).click()
            expect(form).to_have_count(0)
            expect(page.locator('[role="alert"]')).to_have_count(0)
            self.assertEqual(posts, posts_before + [("POST", "/jobs/manual")])
        else:
            self.assertEqual(posts, posts_before)


if __name__ == "__main__":
    unittest.main()
