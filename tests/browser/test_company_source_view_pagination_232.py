"""Mounted browser acceptance for bounded company source pagination (MJ-REQ-231)."""
import copy
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
_OPT_IN = "MJOBS_RUN_COMPANY_SOURCE_PAGINATION_232"
TOTAL_SOURCES = 2_000
# A GC-stabilized diagnostic spread 571,812 bytes across five page-cycle
# readings; 4 MiB leaves about 7x that measured variance and rejects retained growth.
MAX_RETAINED_HEAP_SPREAD_BYTES = 4 * 1024 * 1024


def _assert_retained_heap_spread(test_case, samples, label):
    test_case.assertGreaterEqual(len(samples), 2, f"{label} needs repeated heap samples")
    spread_bytes = max(samples) - min(samples)
    test_case.assertLessEqual(
        spread_bytes,
        MAX_RETAINED_HEAP_SPREAD_BYTES,
        f"{label} retained JS heap spread was {spread_bytes} bytes, above the "
        f"{MAX_RETAINED_HEAP_SPREAD_BYTES}-byte bound",
    )
    return spread_bytes


@unittest.skipUnless(os.environ.get(_OPT_IN) == "1", f"Set {_OPT_IN}=1 for guarded browser acceptance")
@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class CompanySourcePagination232BrowserTests(unittest.TestCase):
    def test_bounded_source_pages_replace_rows_and_share_navigation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'company-source-pagination.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))

            sources = []
            for index in range(TOTAL_SOURCES):
                company_id = f"pagination-company-{index:03d}"
                # Three rows share a name across the first page boundary; the
                # remaining rows sort after them so that two adjacent pages
                # exercise a thousands-source result without collecting it all.
                name = (
                    "Tie Employer" if 39 <= index < 42
                    else f"Z Company {index:04d}" if index >= 42
                    else f"Company {index:03d}"
                )
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {"id": company_id, "name": name, "domain": ""})
                source = upsert_company_job_source(
                    store, company_id=company_id, provider="rss", tenant_identifier=f"tenant-{index:03d}",
                    career_url=f"https://{company_id}.example.invalid/jobs", collection_strategy="RSS",
                    confidence=0.8, discovered_automatically=True, profile_id="fixture",
                )
                sources.append(source)

            tied_sources = sorted(sources[39:42], key=lambda source: source["id"])
            # Give the last row a read-only synthetic schedule so Automation can
            # show that its company schedule follows the same page state.
            scheduled = tied_sources[-1]
            with store.engine.begin() as connection:
                upsert(connection, m.company_source_monitoring, {
                    "id": scheduled["id"], "source_id": scheduled["id"], "source_snapshot": {},
                    "authorization": "USER_REVIEWED", "domain_evidence": ["USER_REVIEWED"],
                    "revision": 1, "enabled": True, "poll_interval": 900, "request_timeout": 5,
                    "rate_limit": 15, "concurrency": 1, "jitter_seconds": 0,
                    "status": "SCHEDULED", "last_attempt": None, "next_due": "2026-12-13T12:00:00+00:00",
                    "last_error": None, "failure_count": 0, "operation_id": None,
                    "rediscovery_operation_id": None, "completed_operation_id": None,
                    "last_collection_duration_ms": None, "last_collection_new_postings": None,
                    "last_collection_duplicates": None, "created_at": "2026-12-13T12:00:00+00:00",
                    "updated_at": "2026-12-13T12:00:00+00:00",
                })

            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            api_pages = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated browser API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    external_requests = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page_errors = []
                    page.on("pageerror", lambda error: page_errors.append(str(error)))

                    def record_company_page(response):
                        if (response.request.method == "GET"
                                and "/company-sources/view" in response.url):
                            query = dict(parse_qsl(urlsplit(response.url).query))
                            api_pages.append((query, response.json()))

                    page.on("response", record_company_page)
                    cdp = context.new_cdp_session(page)
                    cdp.send("Performance.enable")
                    cdp.send("HeapProfiler.enable")

                    def heap_used_bytes():
                        cdp.send("HeapProfiler.collectGarbage")
                        metrics = {
                            item["name"]: item["value"]
                            for item in cdp.send("Performance.getMetrics")["metrics"]
                        }
                        return int(metrics.get("JSHeapUsedSize", 0))

                    page.goto(origin, wait_until="domcontentloaded")
                    page.locator("#active-profile").select_option("fixture")
                    page.get_by_role("button", name="Sources", exact=True).click()

                    health = page.get_by_role("region", name="Source health dashboard")
                    health_pagination = health.get_by_role("region", name="Source health company pagination")
                    sources_region = page.get_by_role("region", name="Companies / Sources")
                    expect(health).to_contain_text(
                        f"Company source tables show Page 1 (40 of {TOTAL_SOURCES} total enrolled)."
                    )
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[0]["id"]}"]')).to_be_visible()
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[1]["id"]}"]')).to_have_count(0)
                    initial_dom_rows = sources_region.locator("[data-source-id]").count()
                    self.assertLessEqual(initial_dom_rows, 40)
                    heap_before = heap_used_bytes()
                    retained_heap_samples = [heap_before]

                    # Source Health advances both mounted views, replacing the
                    # first page while keeping the name tie ordered by source ID.
                    health_pagination.get_by_role("button", name="Next", exact=True).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 2 (40 of {TOTAL_SOURCES} total enrolled)."
                    )
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[0]["id"]}"]')).to_have_count(0)
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[1]["id"]}"]')).to_be_visible()
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[2]["id"]}"]')).to_be_visible()
                    health_pagination.get_by_role("button", name="Previous", exact=True).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 1 (40 of {TOTAL_SOURCES} total enrolled)."
                    )
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[0]["id"]}"]')).to_be_visible()
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[1]["id"]}"]')).to_have_count(0)
                    retained_heap_samples.append(heap_used_bytes())

                    # Automation sees only schedules from its active page and
                    # shares Next/Previous with the source listing.
                    page.get_by_role("button", name="Automation", exact=True).click()
                    schedule = page.get_by_role("region", name="Company discovery schedule")
                    expect(schedule).to_contain_text(
                        f"Showing schedules from Page 1 (40 of {TOTAL_SOURCES} total enrolled company sources)."
                    )
                    expect(schedule).not_to_contain_text("Tie Employer")
                    schedule_pagination = schedule.get_by_role("region", name="Company schedule pagination")
                    schedule_pagination.get_by_role("button", name="Next", exact=True).click()
                    expect(schedule).to_contain_text(
                        f"Showing schedules from Page 2 (40 of {TOTAL_SOURCES} total enrolled company sources)."
                    )
                    expect(schedule).to_contain_text("Tie Employer")
                    expect(schedule).to_contain_text("Every 15 minutes")

                    # Only one workspace is mounted at a time. Reopen Sources
                    # to verify the page that Automation selected persists.
                    page.get_by_role("button", name="Sources", exact=True).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 2 (40 of {TOTAL_SOURCES} total enrolled)."
                    )
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[0]["id"]}"]')).to_have_count(0)
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[1]["id"]}"]')).to_be_visible()
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[2]["id"]}"]')).to_be_visible()
                    page.get_by_role("button", name="Automation", exact=True).click()
                    expect(schedule).to_contain_text(
                        f"Showing schedules from Page 2 (40 of {TOTAL_SOURCES} total enrolled company sources)."
                    )
                    schedule_pagination.get_by_role("button", name="Previous", exact=True).click()
                    expect(schedule).to_contain_text(
                        f"Showing schedules from Page 1 (40 of {TOTAL_SOURCES} total enrolled company sources)."
                    )
                    page.get_by_role("button", name="Sources", exact=True).click()
                    expect(health).to_contain_text(
                        f"Company source tables show Page 1 (40 of {TOTAL_SOURCES} total enrolled)."
                    )
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[0]["id"]}"]')).to_be_visible()
                    expect(sources_region.locator(f'[data-source-id="{tied_sources[1]["id"]}"]')).to_have_count(0)

                    # Repeat the same page pair to reveal accumulation that a
                    # single before/after sample could hide in measurement noise.
                    for _cycle in range(3):
                        health_pagination.get_by_role("button", name="Next", exact=True).click()
                        expect(health).to_contain_text(
                            f"Company source tables show Page 2 (40 of {TOTAL_SOURCES} total enrolled)."
                        )
                        health_pagination.get_by_role("button", name="Previous", exact=True).click()
                        expect(health).to_contain_text(
                            f"Company source tables show Page 1 (40 of {TOTAL_SOURCES} total enrolled)."
                        )
                        retained_heap_samples.append(heap_used_bytes())

                    self.assertTrue(api_pages, "Mounted UI did not request company source pages")
                    observed_source_ids = set()
                    for query, payload in api_pages:
                        self.assertEqual(query.get("limit"), "40")
                        self.assertEqual(payload.get("total_count"), TOTAL_SOURCES)
                        self.assertLessEqual(len(payload.get("company_sources", [])), 40)
                        observed_source_ids.update(row["id"] for row in payload["company_sources"])
                    self.assertEqual(len(observed_source_ids), 80)
                    final_dom_rows = sources_region.locator("[data-source-id]").count()
                    self.assertLessEqual(final_dom_rows, 40)
                    heap_after = retained_heap_samples[-1]
                    self.assertGreater(heap_before, 0)
                    self.assertGreater(heap_after, 0)
                    retained_heap_spread = _assert_retained_heap_spread(
                        self, retained_heap_samples, "ordinary repeated page cycles"
                    )

                    # Negative control: a retained 32 MiB allocation must be
                    # rejected by the same growth assertion used above.
                    page.evaluate(
                        "() => { window.__mjobsForcedHeapGrowth = new Array(8_000_000).fill(1); }"
                    )
                    forced_heap = heap_used_bytes()
                    forced_growth = forced_heap - retained_heap_samples[-1]
                    self.assertGreater(
                        forced_growth,
                        MAX_RETAINED_HEAP_SPREAD_BYTES,
                        "Forced allocation did not exceed the retained-heap spread bound",
                    )
                    with self.assertRaisesRegex(AssertionError, "forced allocation retained JS heap spread"):
                        _assert_retained_heap_spread(
                            self, [retained_heap_samples[-1], forced_heap], "forced allocation"
                        )
                    page.evaluate("() => { delete window.__mjobsForcedHeapGrowth; }")
                    print("MJREQ231_BROWSER_MEMORY " + repr({
                        "synthetic_source_total": TOTAL_SOURCES,
                        "initial_dom_source_rows": initial_dom_rows,
                        "final_dom_source_rows": final_dom_rows,
                        "distinct_api_source_rows_seen_across_two_pages": len(observed_source_ids),
                        "js_heap_before_bytes": heap_before,
                        "js_heap_after_bytes": heap_after,
                        "post_gc_retained_heap_samples_bytes": retained_heap_samples,
                        "post_gc_retained_heap_spread_bytes": retained_heap_spread,
                        "post_gc_retained_heap_spread_limit_bytes": MAX_RETAINED_HEAP_SPREAD_BYTES,
                        "forced_heap_after_bytes": forced_heap,
                        "forced_growth_bytes": forced_growth,
                        "forced_growth_rejected": True,
                        "api_page_requests": len(api_pages),
                    }))
                    self.assertEqual(page_errors, [])
                    self.assertEqual(external_requests, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated test API must stop")


if __name__ == "__main__":
    unittest.main()
