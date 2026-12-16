"""Dedicated loopback Chromium witness for the mounted #460 campaign analytics view.

Uses the normal create_app application factory and real synthetic discovery
history stored in an isolated temporary SQLite database. It exercises the
current Saved Searches/Campaigns mount, repeated captures and multiple
captured configurations for the same campaign, active-profile scoping, and
truthful unknown/unattributed downstream measures without external requests.
"""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import threading
import time
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.discovery.search_history import record_search_history
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
CONFIGURATION_FIELDS = {"id", "name", "criteria", "source_ids", "updated_at"}


def _run(profile_id, run_id, *, source="feed-a", snapshot=None,
         finished_at="2026-10-08T12:00:00Z", new_jobs=2):
    record = {
        "run_id": run_id,
        "profile_id": profile_id,
        "source": source,
        "query": "systems administrator",
        "filters": {"remote": "REQUIRED"},
        "started_at": finished_at[:10] + "T11:55:00Z",
        "finished_at": finished_at,
        "status": "COMPLETED",
        "results": 3 if new_jobs is not None else None,
        "new_jobs": new_jobs,
        "duplicates": 1,
        "errors": [],
    }
    if snapshot is not None:
        record["campaign_id"] = snapshot["id"]
        record["campaign_snapshot"] = deepcopy(snapshot)
    return record


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CampaignAnalyticsConnected460Tests(unittest.TestCase):
    def test_saved_search_mount_profile_isolation_configurations_and_unknown_outcomes(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-campaign-analytics-browser-") as directory:
            root = Path(directory)
            primary = "campaign-analytics-browser-primary"
            other = "campaign-analytics-browser-other"
            store = Store(f"sqlite:///{(root / 'campaign-analytics.db').as_posix()}")
            sock = None
            server = None
            thread = None
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(deepcopy(PROFILE))
                store.save_profile({**PROFILE, "id": primary, "name": "Primary synthetic profile",
                                    "email": "primary@example.test"})
                store.save_profile({**PROFILE, "id": other, "name": "Other synthetic profile",
                                    "email": "other@example.test"})

                snapshot_a = {
                    "id": "search-a", "name": "Systems roles",
                    "criteria": {"include_titles": ["Systems Administrator"]},
                    "source_ids": ["feed-a"], "updated_at": "2026-10-07T09:00:00Z",
                }
                snapshot_b = {
                    "id": "search-a", "name": "Systems roles",
                    "criteria": {"include_titles": ["Systems Administrator", "NOC Engineer"]},
                    "source_ids": ["feed-a", "feed-b"], "updated_at": "2026-10-07T09:00:00Z",
                }
                snapshot_c = {
                    "id": "search-a", "name": "Systems roles revised",
                    "criteria": {"include_titles": ["Systems Administrator", "NOC Engineer"]},
                    "source_ids": ["feed-a", "feed-b"], "updated_at": "2026-10-08T09:00:00Z",
                }
                other_snapshot = {
                    "id": "search-a", "name": "Other profile campaign",
                    "criteria": {"include_titles": ["Other synthetic title"]},
                    "source_ids": ["feed-z"], "updated_at": "2026-10-07T09:00:00Z",
                }

                # Two distinct runs capture the same snapshot (repeat capture) and
                # a replayed run ID is idempotent. The same campaign also captures
                # two differing configurations sharing name/updated_at, plus a
                # revised configuration; one run has an unknown new-job count.
                run_a1 = _run(primary, "primary-a1", snapshot=snapshot_a,
                              finished_at="2026-10-08T12:00:00Z", new_jobs=2)
                record_search_history(store, run_a1)
                record_search_history(store, deepcopy(run_a1))
                record_search_history(store, _run(
                    primary, "primary-a2", snapshot=snapshot_a,
                    finished_at="2026-10-09T12:00:00Z", new_jobs=3))
                record_search_history(store, _run(
                    primary, "primary-a3", snapshot=snapshot_b,
                    finished_at="2026-10-10T12:00:00Z", new_jobs=None))
                record_search_history(store, _run(
                    primary, "primary-a4", snapshot=snapshot_c,
                    finished_at="2026-10-11T12:00:00Z", new_jobs=4))
                record_search_history(store, _run(
                    primary, "primary-a5", source="feed-b", snapshot=snapshot_c,
                    finished_at="2026-10-12T12:00:00Z", new_jobs=1))
                record_search_history(store, _run(
                    primary, "primary-legacy", snapshot=None,
                    finished_at="2026-10-13T12:00:00Z", new_jobs=1))
                record_search_history(store, _run(
                    other, "other-b1", snapshot=other_snapshot,
                    finished_at="2026-10-08T12:00:00Z", new_jobs=77))

                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    create_app(store, "http://127.0.0.1:1", root,
                               "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                    log_level="error", timeout_graceful_shutdown=3))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated campaign analytics API did not start")
                    time.sleep(0.02)

                external_requests = []
                observed_requests = []
                page_errors = []
                console_errors = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        def local_only(route):
                            request = route.request
                            parts = urlsplit(request.url)
                            if (parts.scheme in ("http", "https")
                                    and parts.netloc != urlsplit(origin).netloc):
                                external_requests.append(request.url)
                                route.abort()
                            else:
                                route.continue_()

                        def capture_request(request):
                            observed_requests.append((request.method, urlsplit(request.url).path))

                        context.route("**/*", local_only)
                        context.on("request", capture_request)
                        page = context.new_page()
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.on("console", lambda message: console_errors.append(message.text)
                                if message.type == "error" else None)
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate("id => localStorage.setItem('mjobs-profile', id)", primary)
                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value(primary)

                        page.get_by_role("button", name="Sources", exact=True).click()
                        expect(page.get_by_role("heading", name="Scheduled search profiles",
                                                exact=True)).to_be_visible()
                        mount = page.locator("section.panel").filter(
                            has=page.get_by_role("heading", name="Scheduled search profiles", exact=True))
                        region = mount.get_by_role("region", name="Campaign analytics")
                        expect(region).to_be_visible()
                        expect(region.get_by_text(
                            "Profile-scoped saved-search discovery records")).to_be_visible()

                        primary_api = page.request.get(
                            f"{origin}/profiles/{primary}/campaign-analytics")
                        self.assertEqual(primary_api.status, 200, primary_api.text())
                        body = primary_api.json()
                        self.assertEqual(body["profile_id"], primary)
                        self.assertEqual(body["window"], {"start_at": None, "end_at": None})
                        self.assertNotIn("snapshot_id", json.dumps(body))
                        expected_configs = [
                            {
                                "id": "search-a", "name": "Systems roles",
                                "criteria": {"include_titles": ["Systems Administrator"]},
                                "source_ids": ["feed-a"],
                                "updated_at": "2026-10-07T09:00:00.000000+00:00",
                            },
                            {
                                "id": "search-a", "name": "Systems roles",
                                "criteria": {"include_titles": ["Systems Administrator", "NOC Engineer"]},
                                "source_ids": ["feed-a", "feed-b"],
                                "updated_at": "2026-10-07T09:00:00.000000+00:00",
                            },
                            {
                                "id": "search-a", "name": "Systems roles revised",
                                "criteria": {"include_titles": ["Systems Administrator", "NOC Engineer"]},
                                "source_ids": ["feed-a", "feed-b"],
                                "updated_at": "2026-10-08T09:00:00.000000+00:00",
                            },
                        ]
                        groups = {(item["campaign_id"], item["source"]): item
                                  for item in body["campaigns"]}
                        self.assertEqual(set(groups), {
                            ("search-a", "feed-a"), ("search-a", "feed-b"), (None, "feed-a"),
                        })
                        feed_a = groups[("search-a", "feed-a")]
                        self.assertEqual(feed_a["sample_sizes"], {
                            "search_runs": 4, "runs_with_new_job_counts": 3,
                            "runs_missing_new_job_counts": 1,
                        })
                        self.assertEqual(feed_a["known_new_jobs"], 9)
                        self.assertIsNone(feed_a["discovered_jobs"])
                        self.assertEqual(feed_a["configurations"], expected_configs)
                        for configuration in feed_a["configurations"]:
                            self.assertEqual(set(configuration), CONFIGURATION_FIELDS)
                        self.assertIsNone(feed_a["qualified_matches"])
                        self.assertIsNone(feed_a["applications"])
                        self.assertIsNone(feed_a["responses"])
                        self.assertIsNone(feed_a["interviews"])
                        self.assertEqual(feed_a["outcomes"], {
                            "offers": None, "rejections": None,
                            "withdrawals": None, "unknown": None,
                        })
                        self.assertEqual(
                            [day["discovered_jobs"] for day in feed_a["time_series"]],
                            [2, 3, None, 4],
                        )
                        self.assertEqual(groups[("search-a", "feed-b")]["configurations"],
                                         [expected_configs[2]])
                        self.assertIsNone(groups[(None, "feed-a")]["campaign_id"])
                        self.assertEqual(groups[(None, "feed-a")]["attribution_coverage"],
                                         "UNATTRIBUTED")
                        self.assertIsNone(groups[(None, "feed-a")]["applications"])

                        feed_a_article = region.locator("article.fact").filter(
                            has_text="Search runs: 4.")
                        expect(feed_a_article).to_have_count(1)
                        expect(feed_a_article).to_contain_text(
                            "Runs with job counts: 3 of 4; missing counts: 1")
                        expect(feed_a_article).to_contain_text(
                            "Known newly discovered jobs: 9. Complete discovered-job total is unknown because some runs have no count.")
                        expect(feed_a_article).to_contain_text(
                            "Qualified matches, applications, responses, interviews, and outcomes: unknown; this API has no campaign-attributed downstream events.")
                        expect(feed_a_article).to_contain_text(
                            "Campaign attribution covers discovery runs only.")
                        expect(feed_a_article).to_contain_text(
                            "2026-10-08: 1 runs; 1 counted; 2 jobs")
                        expect(feed_a_article).to_contain_text(
                            "2026-10-10: 1 runs; 0 counted; 0 known jobs, total unknown")
                        config_section = feed_a_article.get_by_role(
                            "region", name="Historical campaign configuration")
                        expect(config_section.locator("li")).to_have_count(3)
                        rendered_configs = [json.loads(text) for text in config_section
                                            .locator("li pre").all_text_contents()]
                        self.assertEqual(rendered_configs, expected_configs)

                        feed_b_article = region.locator("article.fact").filter(
                            has_text="Source: feed-b")
                        expect(feed_b_article).to_have_count(1)
                        expect(feed_b_article).to_contain_text(
                            "Known newly discovered jobs: 1. Discovered jobs: 1.")
                        expect(feed_b_article.get_by_role(
                            "region", name="Historical campaign configuration"
                        ).locator("li")).to_have_count(1)

                        unattributed = region.locator("article.fact").filter(
                            has_text="Unattributed saved search")
                        expect(unattributed).to_have_count(1)
                        expect(unattributed).to_contain_text(
                            "This activity is unattributed to a campaign.")
                        expect(unattributed).to_contain_text(
                            "Qualified matches, applications, responses, interviews, and outcomes: unknown")
                        expect(unattributed).to_contain_text(
                            "Event-level readback is not available from this API.")

                        other_api = page.request.get(
                            f"{origin}/profiles/{other}/campaign-analytics")
                        self.assertEqual(other_api.status, 200, other_api.text())
                        other_body = other_api.json()
                        self.assertEqual(other_body["profile_id"], other)
                        self.assertEqual(len(other_body["campaigns"]), 1)
                        self.assertEqual(other_body["campaigns"][0]["known_new_jobs"], 77)
                        self.assertNotIn("Systems roles", json.dumps(other_body))

                        page.get_by_label("Active profile", exact=True).select_option(other)
                        expect(region.get_by_role(
                            "heading", name="Other profile campaign", exact=True)).to_be_visible()
                        expect(region.get_by_role(
                            "heading", name="Systems roles revised", exact=True)).to_have_count(0)
                        expect(region.get_by_role(
                            "heading", name="Unattributed saved search", exact=True)).to_have_count(0)
                        expect(region).to_contain_text(
                            "Known newly discovered jobs: 77. Discovered jobs: 77.")
                        expect(region).to_contain_text(
                            "Qualified matches, applications, responses, interviews, and outcomes: unknown")

                        page.get_by_label("Active profile", exact=True).select_option(primary)
                        expect(region.get_by_role(
                            "heading", name="Systems roles revised", exact=True)).to_have_count(2)
                        expect(region.get_by_role(
                            "heading", name="Other profile campaign", exact=True)).to_have_count(0)
                        expect(region.locator("article.fact").filter(
                            has_text="Search runs: 4.")).to_have_count(1)
                        expect(region.get_by_role(
                            "heading", name="Unattributed saved search", exact=True)).to_have_count(1)

                        observed_paths = [path for _, path in observed_requests]
                        self.assertIn(f"/profiles/{primary}/campaign-analytics", observed_paths)
                        self.assertIn(f"/profiles/{other}/campaign-analytics", observed_paths)
                        self.assertEqual(external_requests, [])
                        self.assertFalse(any(
                            path.endswith("/collect") or "submit" in path.casefold()
                            or "apply" in path.casefold()
                            for _, path in observed_requests
                        ), observed_requests)
                        self.assertEqual(page_errors, [])
                        self.assertFalse([
                            message for message in console_errors
                            if "same key" in message or "unique \"key\"" in message
                        ], console_errors)
                    finally:
                        context.close()
                        browser.close()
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
                store.engine.dispose()
            self.assertFalse(thread is not None and thread.is_alive(),
                             "Isolated campaign-analytics API did not stop")


if __name__ == "__main__":
    unittest.main()
