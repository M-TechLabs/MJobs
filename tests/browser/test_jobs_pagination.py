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
    def test_keyboard_appends_real_priority_page_once(self):
        with local_collection_workspace(source_enabled=False) as (store, origin, _):
            seeded = set()
            for role in ("Analyst", "Designer", "Engineer"):
                job = capture_manual_job(store, {
                    "profile_id": "fixture", "request_id": f"pagination-{role}",
                    "company": "Example", "title": role,
                    "description": f"Synthetic {role} opening for the local fixture.",
                    "reference_url": f"https://jobs.example.test/{role}",
                })["job"]
                seeded.add(job["id"])

            cursors = []
            external = []

            def local_only(route):
                url = urlsplit(route.request.url)
                if url.netloc != urlsplit(origin).netloc:
                    external.append(url.netloc)
                    return route.abort()
                if url.path != "/jobs":
                    return route.continue_()
                # Shrink the page only. The server ranks jobs and handles the cursor.
                query = parse_qs(url.query, keep_blank_values=True)
                cursors.extend(query.get("cursor", []))
                query["limit"] = ["2"]
                route.continue_(url=url._replace(query=urlencode(query, doseq=True)).geturl())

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
                self.assertTrue(first["has_more"])
                self.assertTrue(first["next_cursor"])
                more = page.get_by_role("button", name="Load more jobs", exact=True)
                expect(more).to_be_enabled()
                self.assertEqual(cursors, [])
                self.assertEqual(len(first["jobs"]), 2)
                for index, job in enumerate(first["jobs"]):
                    expect(cards.nth(index)).to_have_attribute("data-job-id", job["id"])
                selected = page.get_by_role(
                    "checkbox", name=f"Select Example {first['jobs'][0]['title']} for bulk actions", exact=True)
                selected.press("Space")
                expect(selected).to_be_checked()
                cards.last.press("Tab")
                expect(more).to_be_focused()
                with page.expect_response(priority_request) as continuation:
                    page.keyboard.press("Enter")
                self.assertEqual(continuation.value.status, 200)
                last = continuation.value.json()
                self.assertFalse(last["has_more"])
                self.assertIsNone(last["next_cursor"])
                expect(cards).to_have_count(3)
                expect(selected).to_be_checked()
                expect(more).to_have_count(0)
                ids = [job["id"] for job in first["jobs"] + last["jobs"]]
                self.assertEqual(set(ids), seeded)
                self.assertEqual(cards.evaluate_all("nodes => nodes.map(n => n.dataset.jobId)"), ids)
                self.assertEqual(cursors, [first["next_cursor"]])
                self.assertEqual(external, [])
