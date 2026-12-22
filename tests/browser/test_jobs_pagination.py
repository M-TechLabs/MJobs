"""MJ-REQ-232 keyboard continuation against the built shell and local SQLite API."""
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from services.discovery.manual_capture import capture_manual_job
from tests.browser.test_jobs_manual_collection import local_collection_workspace


ROOT = Path(__file__).resolve().parents[2]


def priority_request(response):
    url = urlsplit(response.url)
    return url.path == "/jobs" and parse_qs(url.query).get("sort") == ["application_priority"]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web first")
class JobsPaginationBrowserTests(unittest.TestCase):
    def test_keyboard_pages_are_bounded_reachable_and_keep_cross_page_selection(self):
        with local_collection_workspace(source_enabled=False) as (store, origin, _):
            seeded = set()
            for role in ("Analyst", "Designer", "Engineer", "Researcher", "Scientist", "Architect"):
                job = capture_manual_job(store, {
                    "profile_id": "fixture", "request_id": f"pagination-{role}",
                    "company": "Example", "title": role,
                    "description": f"Synthetic {role} opening for the local fixture.",
                    "reference_url": f"https://jobs.example.test/{role}",
                })["job"]
                seeded.add(job["id"])

            cursors = []
            external = []
            failed_disposition_once = set()
            disposition_requests = []
            hold_next_page = False
            held_cursor_routes = []
            fail_previous_once = False
            fail_previous_cursor = None
            failed_previous_requests = []

            def local_only(route):
                nonlocal fail_previous_once
                url = urlsplit(route.request.url)
                if url.netloc != urlsplit(origin).netloc:
                    external.append(url.netloc)
                    return route.abort()
                if url.path == "/jobs":
                    # Shrink the page only. The server ranks jobs and handles the cursor.
                    query = parse_qs(url.query, keep_blank_values=True)
                    cursors.extend(query.get("cursor", []))
                    query["limit"] = ["2"]
                    if fail_previous_once and query.get("cursor") == [fail_previous_cursor]:
                        fail_previous_once = False
                        failed_previous_requests.append(dict(query))
                        route.fulfill(status=503, json={"detail": "synthetic previous-page retry control"})
                        return
                    if hold_next_page and query.get("cursor"):
                        held_cursor_routes.append((route,url._replace(query=urlencode(query,doseq=True)).geturl()))
                        return
                    route.continue_(url=url._replace(query=urlencode(query, doseq=True)).geturl())
                    return
                if url.path.endswith("/tracking/disposition") and route.request.method == "PUT":
                    disposition_requests.append(url.path)
                    if url.path not in failed_disposition_once:
                        failed_disposition_once.add(url.path)
                        route.fulfill(status=503, json={"detail": "synthetic retry control"})
                        return
                route.continue_()

            with sync_playwright() as playwright, playwright.chromium.launch(headless=True) as browser:
                page = browser.new_page(service_workers="block")
                page.set_default_timeout(6000)
                page.route("**/*", local_only)
                page.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                page.goto(origin, wait_until="domcontentloaded")
                cards = page.locator("button[data-job-id]")
                expect(cards).to_have_count(2)
                with page.expect_response(priority_request) as initial:
                    page.get_by_role("combobox", name="Sort", exact=True).select_option("application_priority")
                self.assertEqual(initial.value.status, 200)
                first = initial.value.json()
                fail_previous_cursor = first["next_cursor"]
                self.assertTrue(first["has_more"])
                self.assertTrue(first["next_cursor"])
                next_jobs = page.get_by_role("button", name="Next jobs", exact=True)
                expect(next_jobs).to_be_enabled()
                self.assertEqual(cursors, [])
                self.assertEqual(len(first["jobs"]), 2)
                for index, job in enumerate(first["jobs"]):
                    expect(cards.nth(index)).to_have_attribute("data-job-id", job["id"])
                selected = page.get_by_role(
                    "checkbox", name=f"Select Example {first['jobs'][0]['title']} for bulk actions", exact=True)
                selected.press("Space")
                expect(selected).to_be_checked()
                cards.last.press("Tab")
                expect(next_jobs).to_be_focused()
                with page.expect_response(priority_request) as continuation:
                    page.keyboard.press("Enter")
                self.assertEqual(continuation.value.status, 200)
                second = continuation.value.json()
                self.assertTrue(second["has_more"])
                self.assertEqual(len(second["jobs"]), 2)
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in second["jobs"]])
                expect(page.get_by_text("1 jobs selected", exact=True)).to_be_visible()
                previous_jobs = page.get_by_role("button", name="Previous jobs", exact=True)
                expect(previous_jobs).to_be_enabled()

                with page.expect_response(priority_request) as previous:
                    previous_jobs.focus()
                    page.keyboard.press("Enter")
                self.assertEqual(previous.value.status, 200)
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in first["jobs"]])
                expect(page.get_by_role(
                    "checkbox", name=f"Select Example {first['jobs'][0]['title']} for bulk actions", exact=True
                )).to_be_checked()

                with page.expect_response(priority_request) as next_again:
                    page.get_by_role("button", name="Next jobs", exact=True).click()
                self.assertEqual(next_again.value.status, 200)
                expect(cards).to_have_count(2)
                expect(page.get_by_text("1 jobs selected", exact=True)).to_be_visible()

                selected_job_id = first["jobs"][0]["id"]
                disposition_path = f"/profiles/fixture/jobs/{selected_job_id}/tracking/disposition"
                with page.expect_response(lambda response: response.url.endswith(disposition_path)) as failed_save:
                    page.get_by_role("button", name="Save selected jobs", exact=True).click()
                self.assertEqual(failed_save.value.status, 503)
                expect(page.get_by_text("1 jobs selected", exact=True)).to_be_visible()
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in second["jobs"]])

                with page.expect_response(lambda response: response.url.endswith(disposition_path)) as saved:
                    page.get_by_role("button", name="Save selected jobs", exact=True).click()
                self.assertEqual(saved.value.status, 200)
                self.assertEqual(disposition_requests.count(disposition_path), 2)

                scope_selection = page.get_by_role(
                    "checkbox", name=f"Select Example {first['jobs'][1]['title']} for bulk actions", exact=True)
                scope_selection.click()
                expect(page.get_by_text("1 jobs selected", exact=True)).to_be_visible()

                with page.expect_response(priority_request) as page_two_again:
                    page.get_by_role("button", name="Next jobs", exact=True).click()
                self.assertEqual(page_two_again.value.status, 200)
                self.assertEqual([job["id"] for job in page_two_again.value.json()["jobs"]],
                                 [job["id"] for job in second["jobs"]])
                with page.expect_response(priority_request) as page_three:
                    page.get_by_role("button", name="Next jobs", exact=True).click()
                self.assertEqual(page_three.value.status, 200)
                third = page_three.value.json()
                self.assertFalse(third["has_more"])
                self.assertEqual(len(third["jobs"]), 2)
                all_page_ids = [job["id"] for job in first["jobs"]+second["jobs"]+third["jobs"]]
                self.assertEqual(set(all_page_ids), seeded)
                self.assertEqual(len(all_page_ids), len(set(all_page_ids)))
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in third["jobs"]])

                fail_previous_once = True
                with page.expect_response(priority_request) as failed_previous:
                    page.get_by_role("button", name="Previous jobs", exact=True).click()
                self.assertEqual(failed_previous.value.status, 503)
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in third["jobs"]])
                retry_previous = page.get_by_role("button", name="Retry previous jobs page", exact=True)
                expect(retry_previous).to_be_visible()
                with page.expect_response(priority_request) as retried_previous:
                    retry_previous.click()
                self.assertEqual(retried_previous.value.status, 200)
                retry_query = parse_qs(urlsplit(retried_previous.value.url).query, keep_blank_values=True)
                self.assertEqual(retry_query.get("cursor"), [fail_previous_cursor])
                self.assertEqual(len(failed_previous_requests), 1)
                self.assertEqual(failed_previous_requests[0].get("cursor"), [fail_previous_cursor])
                expect(cards).to_have_count(2)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 [job["id"] for job in second["jobs"]])
                expect(page.get_by_text("Page 2 · showing 2 jobs", exact=True)).to_be_visible()

                hold_next_page = True
                with page.expect_request(lambda request: urlsplit(request.url).path == "/jobs"
                                         and parse_qs(urlsplit(request.url).query).get("cursor")):
                    page.get_by_role("button", name="Next jobs", exact=True).click()
                self.assertEqual(len(held_cursor_routes), 1)
                with page.expect_response(lambda response: urlsplit(response.url).path == "/jobs"
                                            and parse_qs(urlsplit(response.url).query).get("sort") == ["score"]) as changed_scope:
                    page.get_by_role("combobox", name="Sort", exact=True).select_option("score")
                self.assertEqual(changed_scope.value.status, 200)
                changed_query = parse_qs(urlsplit(changed_scope.value.url).query, keep_blank_values=True)
                self.assertNotIn("cursor", changed_query)
                expect(page.get_by_role("button", name="Previous jobs", exact=True)).to_have_count(0)
                expect(page.get_by_text("Page 1 · showing 2 jobs", exact=True)).to_be_visible()
                expect(page.get_by_role("button", name="Save selected jobs", exact=True)).to_have_count(0)
                current_page_ids = [job["id"] for job in changed_scope.value.json()["jobs"]]
                stale_route, stale_url = held_cursor_routes[0]
                stale_response = stale_route.fetch(url=stale_url)
                stale_route.fulfill(response=stale_response)
                expect(cards).to_have_count(len(current_page_ids))
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"),
                                 current_page_ids)
                expect(page.get_by_role("button", name="Save selected jobs", exact=True)).to_have_count(0)
                self.assertEqual(len(cursors), 8)
                self.assertEqual(external, [])
