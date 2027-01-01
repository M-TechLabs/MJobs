"""Normal web-caller validation of the mounted synthetic #460 campaign response."""
from pathlib import Path
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from tests.integration import test_analytics_campaign_mounted_attribution_460 as mounted


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CampaignAnalyticsMountedAttribution460BrowserTests(unittest.TestCase):
    def test_mounted_synthetic_response_renders_attribution_and_window(self):
        fixture = mounted.CampaignMountedAttribution460Tests(
            "test_mounted_filter_and_attribution_reconcile_synthetic_funnel")
        fixture.setUp()
        sock = None
        server = None
        thread = None
        try:
            primary = "fixture"
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(fixture.store, "http://127.0.0.1:1", ROOT,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run,
                                      kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated mounted campaign API did not start")
                time.sleep(0.02)

            page_errors = []
            console_errors = []
            external_requests = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()
                try:
                    def local_only(route):
                        parts = urlsplit(route.request.url)
                        if (parts.scheme in ("http", "https")
                                and parts.netloc != urlsplit(origin).netloc):
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.on("pageerror", lambda error: page_errors.append(str(error)))
                    page.on("console", lambda message: console_errors.append(message.text)
                            if message.type == "error" else None)
                    page.set_default_timeout(10000)
                    page.add_init_script(
                        "localStorage.setItem('mjobs-profile', 'fixture')")
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    region = page.get_by_role("region", name="Campaign analytics")
                    expect(region).to_be_visible()

                    with page.expect_response(
                            lambda response: urlsplit(response.url).path ==
                            f"/profiles/{primary}/campaign-analytics"
                            and urlsplit(response.url).query) as filtered:
                        page.get_by_label(
                            "Campaign analytics start date", exact=True).fill("2026-10-08")
                        page.get_by_label(
                            "Campaign analytics end date", exact=True).fill("2026-10-13")
                        page.get_by_role("button", name="Apply dates", exact=True).click()
                    self.assertEqual(filtered.value.status, 200, filtered.value.text())
                    body = filtered.value.json()
                    self.assertEqual(body["window"], {
                        "start_at": mounted.WINDOW_START.replace(
                            "Z", ".000000+00:00"),
                        "end_at": "2026-10-13T23:59:59.999999+00:00",
                    })
                    self.assertEqual(len(body["campaigns"]), 6)
                    expect(region.locator("article.fact")).to_have_count(6)

                    feed_a_card = region.locator("article.fact").filter(
                        has=page.get_by_role("heading", name="Campaign A", exact=True))
                    expect(feed_a_card).to_have_count(1)
                    expect(feed_a_card).to_contain_text("Source: feed-a")
                    expect(feed_a_card).to_contain_text("Search runs: 1.")
                    expect(feed_a_card).to_contain_text(
                        "Known newly discovered jobs: 4. Discovered jobs: 4.")
                    expect(feed_a_card).to_contain_text(
                        "Qualified matches: 1 from 2 captured match results.")
                    expect(feed_a_card).to_contain_text(
                        "Applications: 2; responses: 2; interviews: 1; outcomes: "
                        "1 offers, 0 rejections, 0 withdrawals, 1 unknown.")
                    expect(feed_a_card).to_contain_text(
                        "response not comparable (1 response from an application "
                        "created outside this window)")
                    feed_a_daily = feed_a_card.get_by_role(
                        "region", name="Daily campaign event totals")
                    expect(feed_a_daily).to_be_visible()
                    expect(feed_a_daily.locator("li.campaign-daily-row")).to_have_count(4)
                    expect(feed_a_daily).to_contain_text(
                        "2026-10-08: 1 runs; 1 counted; 4 jobs")
                    feed_a_rows = feed_a_daily.locator("li.campaign-daily-row")
                    expect(feed_a_rows.filter(has_text="2026-10-08:")).to_contain_text(
                        "Qualified matches: 1; applications: 1; responses: 1; "
                        "interviews: 0; offers: 0; rejections: 0; withdrawals: 0.")
                    expect(feed_a_rows.filter(has_text="2026-10-10:")).to_contain_text(
                        "0 runs; 0 counted; 0 known jobs, total unknown")
                    expect(feed_a_rows.filter(has_text="2026-10-10:")).to_contain_text(
                        "Qualified matches: 0; applications: 0; responses: 1; "
                        "interviews: 0; offers: 0; rejections: 0; withdrawals: 0.")
                    expect(feed_a_rows.filter(has_text="2026-10-11:")).to_contain_text(
                        "applications: 1; responses: 0; interviews: 1; offers: 0")
                    expect(feed_a_rows.filter(has_text="2026-10-12:")).to_contain_text(
                        "offers: 1; rejections: 0; withdrawals: 0.")
                    feed_a_daily.get_by_text(
                        "Search run records", exact=True).click()
                    feed_a_runs = feed_a_daily.get_by_role(
                        "list", name="Search runs")
                    expect(feed_a_runs.get_by_role("listitem")).to_have_count(1)
                    expect(feed_a_runs).to_contain_text("completed")
                    expect(feed_a_runs).to_contain_text("4 new jobs")
                    expect(feed_a_runs).to_contain_text("Run m460-run-a-1")
                    expect(feed_a_card.locator(
                        "[data-stage='responses']")).to_have_attribute("data-count", "2")
                    expect(feed_a_card.locator(
                        "[data-stage='responses'] small")).to_have_count(0)
                    feed_a_card.get_by_role(
                        "button", name="Responses", exact=False).click()
                    drill = feed_a_card.get_by_role(
                        "region", name="Funnel drill-through")
                    expect(drill).to_contain_text(
                        "Showing 2 of 2 deduplicated records for responses.")
                    expect(drill).to_contain_text(
                        "Response · m460-app-old · RECRUITER_CONTACT · "
                        "2026-10-08T09:30:00.000000+00:00 · USER_REPORTED · "
                        "PIPELINE_STATUS")
                    expect(drill).to_contain_text(
                        "Response · m460-app-1 · RECRUITER_CONTACT · "
                        "2026-10-10T09:00:00.000000+00:00 · USER_REPORTED · "
                        "PIPELINE_STATUS")

                    unattributed = region.locator("article.fact").filter(
                        has=page.get_by_role(
                            "heading", name="Unattributed saved search", exact=True))
                    expect(unattributed).to_have_count(2)
                    feed_a_unattributed = unattributed.filter(
                        has_text="Source: feed-a")
                    expect(feed_a_unattributed).to_contain_text(
                        "Application · m460-app-legacy · job m460-job-legacy · MISSING")
                    expect(feed_a_unattributed).to_contain_text(
                        "Application · m460-app-ambiguous · job m460-job-app-ambig · AMBIGUOUS")
                    expect(unattributed.filter(has_text="Source: feed-b")).to_contain_text(
                        "Application · m460-app-invalid · job m460-job-app-invalid · INVALID")

                    feed_b_card = region.locator("article.fact").filter(
                        has=page.get_by_role(
                            "heading", name="Campaign A revised", exact=True),
                        has_text="Source: feed-b")
                    expect(feed_b_card).to_have_count(1)
                    feed_b_daily = feed_b_card.get_by_role(
                        "region", name="Daily campaign event totals")
                    expect(feed_b_daily.locator("li.campaign-daily-row")).to_have_count(3)
                    expect(feed_b_daily).to_contain_text(
                        "2026-10-09: 1 runs; 1 counted; 2 jobs")
                    feed_b_rows = feed_b_daily.locator("li.campaign-daily-row")
                    expect(feed_b_rows.filter(has_text="2026-10-10:")).to_contain_text(
                        "responses: 1; interviews: 0; offers: 0")
                    expect(feed_b_rows.filter(has_text="2026-10-11:")).to_contain_text(
                        "responses: 0; interviews: 0; offers: 0; rejections: 1; "
                        "withdrawals: 0.")

                    unknown_source = region.locator("article.fact").filter(
                        has_text="Source: UNKNOWN")
                    expect(unknown_source).to_have_count(1)
                    expect(unknown_source).to_contain_text(
                        "Qualified matches: 1 from 1 captured match results.")
                    expect(unknown_source).to_contain_text(
                        "Campaign A revised")
                    expect(unknown_source.locator(
                        "section[aria-label='Historical campaign configuration'] li"
                    )).to_have_count(2)
                    expect(region).to_contain_text(
                        "These observational summaries do not establish causal effectiveness.")
                    self.assertEqual(page_errors, [])
                    self.assertFalse([
                        message for message in console_errors
                        if "same key" in message or "unique \"key\"" in message
                    ], console_errors)
                finally:
                    context.close()
                    browser.close()
            self.assertEqual(external_requests, [])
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
            fixture.doCleanups()
        self.assertFalse(thread is not None and thread.is_alive(),
                         "Isolated mounted campaign API did not stop")


if __name__ == "__main__":
    unittest.main()
