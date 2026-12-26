"""Dedicated loopback Chromium witness for the mounted #460 campaign analytics view.

Uses the normal create_app application factory and real synthetic discovery
history stored in an isolated temporary SQLite database. It exercises the
current Saved Searches/Campaigns mount, repeated captures and multiple
captured configurations for the same campaign, UTC date-window selection with
inclusive day edges, reversed-range validation, reset, active-profile scoping,
and truthful unknown/unattributed downstream measures without external
requests.
"""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.search_history import record_search_history
from services.discovery.search_profiles import save_search_profile
from services.matching import saved_search_results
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
        "started_at": finished_at[:10] + "T00:00:00Z",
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
    def test_saved_search_mount_window_profile_isolation_configurations_and_unknown_outcomes(self):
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
                edge_snapshot = {
                    "id": "search-edge", "name": "Boundary campaign",
                    "criteria": {"include_titles": ["Edge title"]},
                    "source_ids": ["feed-a"], "updated_at": "2026-10-07T09:00:00Z",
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

                # Exact UTC day edges for the 2026-10-08..2026-10-09 inclusive
                # window: the start/end instants are included and adjacent
                # microsecond instants just outside the window are excluded.
                record_search_history(store, _run(
                    primary, "edge-before", snapshot=edge_snapshot,
                    finished_at="2026-10-07T23:59:59.999999Z", new_jobs=50))
                record_search_history(store, _run(
                    primary, "edge-start", snapshot=edge_snapshot,
                    finished_at="2026-10-08T00:00:00.000000Z", new_jobs=1))
                record_search_history(store, _run(
                    primary, "edge-end", snapshot=edge_snapshot,
                    finished_at="2026-10-09T23:59:59.999999Z", new_jobs=2))
                record_search_history(store, _run(
                    primary, "edge-after", snapshot=edge_snapshot,
                    finished_at="2026-10-10T00:00:00.000000Z", new_jobs=60))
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
                            parts = urlsplit(request.url)
                            observed_requests.append((request.method, parts.path, parts.query))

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
                        mount = page.locator("section.ledger-section").filter(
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
                        expected_edge_configs = [{
                            "id": "search-edge", "name": "Boundary campaign",
                            "criteria": {"include_titles": ["Edge title"]},
                            "source_ids": ["feed-a"],
                            "updated_at": "2026-10-07T09:00:00.000000+00:00",
                        }]
                        groups = {(item["campaign_id"], item["source"]): item
                                  for item in body["campaigns"]}
                        self.assertEqual(set(groups), {
                            ("search-a", "feed-a"), ("search-a", "feed-b"),
                            ("search-edge", "feed-a"), (None, "feed-a"),
                        })
                        feed_a = groups[("search-a", "feed-a")]
                        self.assertEqual(feed_a["sample_sizes"], {
                            "search_runs": 4, "runs_with_new_job_counts": 3,
                            "runs_missing_new_job_counts": 1,
                            "match_batches": 0, "match_results": 0,
                            "applications": 0, "raw_application_events": 0,
                            "deduplicated_application_events": 0,
                            "outcome_unknown": 0,
                        })
                        self.assertEqual(feed_a["known_new_jobs"], 9)
                        self.assertIsNone(feed_a["discovered_jobs"])
                        self.assertEqual(feed_a["configurations"], expected_configs)
                        for configuration in feed_a["configurations"]:
                            self.assertEqual(set(configuration), CONFIGURATION_FIELDS)
                        self.assertIsNone(feed_a["qualified_matches"])
                        self.assertEqual(feed_a["applications"], 0)
                        self.assertEqual(feed_a["responses"], 0)
                        self.assertEqual(feed_a["interviews"], 0)
                        self.assertEqual(feed_a["outcomes"], {
                            "offers": 0, "rejections": 0,
                            "withdrawals": 0, "unknown": 0,
                        })
                        self.assertEqual(
                            [day["discovered_jobs"] for day in feed_a["time_series"]],
                            [2, 3, None, 4],
                        )
                        edge_all = groups[("search-edge", "feed-a")]
                        self.assertEqual(edge_all["sample_sizes"], {
                            "search_runs": 4, "runs_with_new_job_counts": 4,
                            "runs_missing_new_job_counts": 0,
                            "match_batches": 0, "match_results": 0,
                            "applications": 0, "raw_application_events": 0,
                            "deduplicated_application_events": 0,
                            "outcome_unknown": 0,
                        })
                        self.assertEqual(edge_all["known_new_jobs"], 113)
                        self.assertEqual(edge_all["discovered_jobs"], 113)
                        self.assertEqual(edge_all["configurations"], expected_edge_configs)
                        self.assertEqual(groups[("search-a", "feed-b")]["configurations"],
                                         [expected_configs[2]])
                        self.assertIsNone(groups[(None, "feed-a")]["campaign_id"])
                        self.assertEqual(groups[(None, "feed-a")]["attribution_coverage"],
                                         "UNATTRIBUTED")
                        self.assertEqual(groups[(None, "feed-a")]["applications"], 0)

                        feed_a_article = region.locator("article.fact").filter(
                            has_text="Systems roles revised").filter(has_text="Search runs: 4.")
                        expect(feed_a_article).to_have_count(1)
                        expect(feed_a_article).to_contain_text(
                            "Runs with job counts: 3 of 4; missing counts: 1")
                        expect(feed_a_article).to_contain_text(
                            "Known newly discovered jobs: 9. Complete discovered-job total is unknown because some runs have no count.")
                        expect(feed_a_article).to_contain_text(
                            "Qualified matches: unknown (no captured campaign match batches in this window).")
                        expect(feed_a_article).to_contain_text(
                            "Applications: 0; responses: 0; interviews: 0; outcomes: 0 offers, 0 rejections, 0 withdrawals, 0 unknown.")
                        expect(feed_a_article).to_contain_text(
                            "Campaign attribution covers discovery runs only.")
                        expect(feed_a_article).to_contain_text(
                            "No attributed funnel records in this window.")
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
                        edge_article = region.locator("article.fact").filter(
                            has_text="Boundary campaign")
                        expect(edge_article).to_have_count(1)
                        expect(edge_article).to_contain_text("Search runs: 4.")
                        expect(edge_article).to_contain_text(
                            "Known newly discovered jobs: 113. Discovered jobs: 113.")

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
                            "This activity is unattributed to a campaign; records without deterministic campaign lineage are shown here as unknown/unattributed.")
                        expect(unattributed).to_contain_text(
                            "Qualified matches: unknown (no captured campaign match batches in this window).")
                        expect(unattributed).to_contain_text(
                            "Applications: 0; responses: 0; interviews: 0; outcomes: 0 offers, 0 rejections, 0 withdrawals, 0 unknown.")
                        expect(unattributed).to_contain_text(
                            "Funnel drill-through")

                        # Apply an exact inclusive UTC day window around the edge
                        # events and verify the request, real stored response, and
                        # rendered panel agree.
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path ==
                                f"/profiles/{primary}/campaign-analytics"
                                and "start_at=" in urlsplit(response.url).query) as filtered:
                            page.get_by_label("Campaign analytics start date", exact=True).fill(
                                "2026-10-08")
                            page.get_by_label("Campaign analytics end date", exact=True).fill(
                                "2026-10-09")
                            page.get_by_role("button", name="Apply dates", exact=True).click()
                        self.assertEqual(filtered.value.status, 200, filtered.value.text())
                        filtered_query = dict(parse_qsl(urlsplit(filtered.value.url).query))
                        self.assertEqual(filtered_query, {
                            "start_at": "2026-10-08T00:00:00Z",
                            "end_at": "2026-10-09T23:59:59.999999Z",
                        })
                        filtered_body = filtered.value.json()
                        self.assertEqual(filtered_body["window"], {
                            "start_at": "2026-10-08T00:00:00.000000+00:00",
                            "end_at": "2026-10-09T23:59:59.999999+00:00",
                        })
                        filtered_groups = {(item["campaign_id"], item["source"]): item
                                           for item in filtered_body["campaigns"]}
                        self.assertEqual(set(filtered_groups), {
                            ("search-a", "feed-a"), ("search-edge", "feed-a"),
                        })
                        filtered_feed_a = filtered_groups[("search-a", "feed-a")]
                        self.assertEqual(filtered_feed_a["sample_sizes"], {
                            "search_runs": 2, "runs_with_new_job_counts": 2,
                            "runs_missing_new_job_counts": 0,
                            "match_batches": 0, "match_results": 0,
                            "applications": 0, "raw_application_events": 0,
                            "deduplicated_application_events": 0,
                            "outcome_unknown": 0,
                        })
                        self.assertEqual(filtered_feed_a["known_new_jobs"], 5)
                        self.assertEqual(filtered_feed_a["discovered_jobs"], 5)
                        filtered_edge = filtered_groups[("search-edge", "feed-a")]
                        self.assertEqual(filtered_edge["sample_sizes"], {
                            "search_runs": 2, "runs_with_new_job_counts": 2,
                            "runs_missing_new_job_counts": 0,
                            "match_batches": 0, "match_results": 0,
                            "applications": 0, "raw_application_events": 0,
                            "deduplicated_application_events": 0,
                            "outcome_unknown": 0,
                        })
                        self.assertEqual(filtered_edge["known_new_jobs"], 3)
                        self.assertEqual(filtered_edge["discovered_jobs"], 3)
                        self.assertEqual(
                            [day["date"] for day in filtered_edge["time_series"]],
                            ["2026-10-08", "2026-10-09"],
                        )
                        expect(region).to_contain_text(
                            "Window: 2026-10-08T00:00:00.000000+00:00 through 2026-10-09T23:59:59.999999+00:00")
                        expect(region.locator("article.fact")).to_have_count(2)
                        expect(region.get_by_role(
                            "heading", name="Unattributed saved search", exact=True)).to_have_count(0)
                        filtered_feed_a_article = region.locator("article.fact").filter(
                            has_text="Systems roles")
                        expect(filtered_feed_a_article).to_have_count(1)
                        expect(filtered_feed_a_article).to_contain_text("Search runs: 2.")
                        expect(filtered_feed_a_article).to_contain_text(
                            "Known newly discovered jobs: 5. Discovered jobs: 5.")
                        filtered_edge_article = region.locator("article.fact").filter(
                            has_text="Boundary campaign")
                        expect(filtered_edge_article).to_have_count(1)
                        expect(filtered_edge_article).to_contain_text("Search runs: 2.")
                        expect(filtered_edge_article).to_contain_text(
                            "Known newly discovered jobs: 3. Discovered jobs: 3.")
                        expect(filtered_edge_article.locator(
                            "section[aria-label='Daily campaign event totals']")).not_to_contain_text(
                            "2026-10-07")
                        expect(filtered_edge_article.locator(
                            "section[aria-label='Daily campaign event totals']")).not_to_contain_text(
                            "2026-10-10")

                        # A reversed range is rejected client-side without sending a
                        # request, keeps the applied report, and reset restores history.
                        before_invalid = sum(
                            1 for _, path, _ in observed_requests
                            if path == f"/profiles/{primary}/campaign-analytics")
                        page.get_by_label("Campaign analytics start date", exact=True).fill(
                            "2026-10-10")
                        page.get_by_label("Campaign analytics end date", exact=True).fill(
                            "2026-10-09")
                        page.get_by_role("button", name="Apply dates", exact=True).click()
                        expect(region.get_by_text(
                            "The UTC start date must be on or before the UTC end date.")).to_be_visible()
                        after_invalid = sum(
                            1 for _, path, _ in observed_requests
                            if path == f"/profiles/{primary}/campaign-analytics")
                        self.assertEqual(before_invalid, after_invalid)
                        expect(region).to_contain_text(
                            "Window: 2026-10-08T00:00:00.000000+00:00 through 2026-10-09T23:59:59.999999+00:00")

                        with page.expect_response(
                                lambda response: urlsplit(response.url).path ==
                                f"/profiles/{primary}/campaign-analytics"
                                and urlsplit(response.url).query == "") as reset:
                            page.get_by_role("button", name="Reset dates", exact=True).click()
                        self.assertEqual(reset.value.status, 200, reset.value.text())
                        expect(page.get_by_label(
                            "Campaign analytics start date", exact=True)).to_have_value("")
                        expect(page.get_by_label(
                            "Campaign analytics end date", exact=True)).to_have_value("")
                        expect(region).to_contain_text("Window: all available history through now")
                        expect(region.locator("article.fact")).to_have_count(4)
                        expect(region.get_by_role(
                            "heading", name="Unattributed saved search", exact=True)).to_have_count(1)
                        expect(region.locator("article.fact").filter(
                            has_text="Boundary campaign")).to_contain_text("Search runs: 4.")
                        expect(region.locator("article.fact").filter(
                            has_text="Boundary campaign")).to_contain_text(
                            "Known newly discovered jobs: 113. Discovered jobs: 113.")
                        expect(region.locator("article.fact").filter(
                            has_text="Systems roles revised").filter(
                            has_text="Search runs: 4.")).to_have_count(1)
                        expect(region.get_by_text(
                            "The UTC start date must be on or before the UTC end date.")).to_have_count(0)

                        invalid_reversed = page.request.get(
                            f"{origin}/profiles/{primary}/campaign-analytics"
                            "?start_at=2026-10-10T00:00:00Z&end_at=2026-10-09T23:59:59.999999Z")
                        self.assertEqual(invalid_reversed.status, 422)
                        self.assertEqual(invalid_reversed.json()["detail"]["code"],
                                         "CAMPAIGN_ANALYTICS_WINDOW_INVALID")
                        invalid_naive = page.request.get(
                            f"{origin}/profiles/{primary}/campaign-analytics"
                            "?start_at=2026-10-08T00:00:00")
                        self.assertEqual(invalid_naive.status, 422)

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
                            "Qualified matches: unknown (no captured campaign match batches in this window).")
                        expect(region).to_contain_text(
                            "Applications: 0; responses: 0; interviews: 0; outcomes: 0 offers, 0 rejections, 0 withdrawals, 0 unknown.")

                        page.get_by_label("Active profile", exact=True).select_option(primary)
                        expect(region.get_by_role(
                            "heading", name="Systems roles revised", exact=True)).to_have_count(2)
                        expect(region.get_by_role(
                            "heading", name="Other profile campaign", exact=True)).to_have_count(0)
                        expect(region.locator("article.fact").filter(
                            has_text="Systems roles revised").filter(
                            has_text="Search runs: 4.")).to_have_count(1)
                        expect(region.get_by_role(
                            "heading", name="Unattributed saved search", exact=True)).to_have_count(1)

                        observed_paths = [path for _, path, _ in observed_requests]
                        self.assertIn(f"/profiles/{primary}/campaign-analytics", observed_paths)
                        self.assertIn(f"/profiles/{other}/campaign-analytics", observed_paths)
                        window_queries = [
                            dict(parse_qsl(query)) for _, path, query in observed_requests
                            if path == f"/profiles/{primary}/campaign-analytics" and query
                        ]
                        self.assertIn({
                            "start_at": "2026-10-08T00:00:00Z",
                            "end_at": "2026-10-09T23:59:59.999999Z",
                        }, window_queries)
                        self.assertFalse(any(
                            query.get("start_at") == "2026-10-10T00:00:00Z"
                            for query in window_queries
                        ), window_queries)
                        self.assertEqual(external_requests, [])
                        self.assertFalse(any(
                            path.endswith("/collect") or "submit" in path.casefold()
                            or "apply" in path.casefold()
                            for _, path, _ in observed_requests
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

    def test_funnel_chart_drillthrough_reconciles_with_api_records(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-campaign-analytics-chart-") as directory:
            root = Path(directory)
            primary = "campaign-analytics-chart-primary"
            config_v1 = "sha256:" + "a" * 64
            store = Store(f"sqlite:///{(root / 'campaign-chart.db').as_posix()}")
            sock = None
            server = None
            thread = None
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile({**PROFILE, "id": primary, "name": "Chart profile",
                                    "email": "chart@example.test"})
                profile_version = store.profile(primary)["version"]
                snapshot = {
                    "id": "campaign-chart", "name": "Platform Roles",
                    "criteria": {"include_titles": ["Platform Engineer"]},
                    "source_ids": ["feed-a"], "updated_at": "2026-10-07T09:00:00Z",
                }
                with store.engine.begin() as connection:
                    connection.execute(m.job_sources.insert().values(
                        id="feed-a", provider="mock", tenant="feed-a",
                        name="Feed A", enabled=True, strategy="PUBLIC_JSON",
                        capabilities={}, poll_interval=300, concurrency=1,
                        request_timeout=10, rate_limit=30, jitter_seconds=0,
                        health_status="HEALTHY", jobs_seen=0,
                    ))
                save_search_profile(store, {
                    "id": "campaign-chart",
                    "profile_id": primary,
                    "name": "Platform Roles",
                    "enabled": False,
                    "include_titles": ["Platform Engineer"],
                    "remote": "ANY",
                    "source_ids": ["feed-a"],
                })
                record_search_history(store, _run(
                    primary, "chart-run-1", source="feed-a", snapshot=snapshot,
                    finished_at="2026-10-08T12:00:00Z", new_jobs=2,
                ))
                with store.engine.begin() as connection:
                    connection.execute(m.companies.insert().values(
                        id="chart-company", name="Chart Employer", domain="",
                    ))
                    for job_id in ("job-q1", "job-q2", "job-u1"):
                        connection.execute(m.jobs.insert().values(
                            id=job_id, company_id="chart-company",
                            requisition=job_id, title=f"Role {job_id}",
                            description="Synthetic chart role",
                            skills=["Python"], location="Remote",
                            remote_type="REMOTE",
                            attributes={"source_id": "feed-a"},
                        ))
                        connection.execute(m.routes.insert().values(
                            id=f"route-{job_id}", job_id=job_id,
                            company_id="chart-company", provider="mock",
                            tenant="fixture", requisition=job_id,
                            url=f"https://fixture.example.test/{job_id}",
                        ))
                    for app_id, job_id, created_at in (
                        ("app-1", "job-q1", "2026-10-08T13:00:00Z"),
                        ("app-2", "job-q2", "2026-10-08T14:00:00Z"),
                        ("app-unattributed", "job-u1", "2026-10-08T15:00:00Z"),
                    ):
                        connection.execute(m.applications.insert().values(
                            id=app_id, job_id=job_id,
                            route_id=f"route-{job_id}", profile_id=primary,
                            profile_version=profile_version, state="PREPARED",
                            target="REAL", fact_ids=[], trace=[],
                            document_version=1, created_at=created_at,
                        ))
                    for app_id in ("app-1", "app-2"):
                        connection.execute(m.audit.insert().values(
                            id=f"receipt-{app_id}",
                            entity_id=app_id,
                            action="DOCUMENTS_PREPARED",
                            payload={
                                "document_version": 1,
                                "profile_version": profile_version,
                                "preparation_config": {
                                    "campaign_id": "campaign-chart",
                                    "campaign_configuration_version": config_v1,
                                },
                            },
                            timestamp="2026-10-08T13:00:00Z",
                        ))
                    for event_key, status, ts, seq in (
                        ("resp-1", "RECRUITER_CONTACT", "2026-10-09T09:00:00Z", 1),
                        ("resp-2", "RECRUITER_CONTACT", "2026-10-09T09:05:00Z", 2),
                        ("int-1", "INTERVIEW", "2026-10-10T09:00:00Z", 3),
                        ("offer-1", "OFFER", "2026-10-11T09:00:00Z", 4),
                    ):
                        connection.execute(m.audit.insert().values(
                            id=identity("application-tracking-event", primary,
                                        "app-1", event_key),
                            entity_id=identity("application-tracking", primary, "app-1"),
                            action="APPLICATION_PIPELINE_STATUS",
                            payload={"status": status, "attribution": "USER_REPORTED",
                                     "sequence": seq},
                            timestamp=ts,
                        ))
                context_info = saved_search_results.capture_context(
                    store, primary, "campaign-chart",
                )
                with store.engine.connect() as connection:
                    job_rows = {
                        row["id"]: dict(row)
                        for row in connection.execute(m.jobs.select().where(
                            m.jobs.c.id.in_(["job-q1", "job-q2"]),
                        )).mappings()
                    }
                saved_search_results.persist_captured_results(
                    store,
                    context=context_info,
                    request_id="chart-batch-1",
                    evaluated_at="2026-10-08T12:30:00Z",
                    results=[
                        {
                            "job_id": "job-q1",
                            "job_input_sha256": saved_search_results.job_input_sha256(
                                job_rows["job-q1"],
                            ),
                            "score": 85.0, "missing": [], "components": {},
                        },
                        {
                            "job_id": "job-q2",
                            "job_input_sha256": saved_search_results.job_input_sha256(
                                job_rows["job-q2"],
                            ),
                            "score": 40.0, "missing": [], "components": {},
                        },
                    ],
                )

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
                        self.fail("Isolated campaign analytics chart API did not start")
                    time.sleep(0.02)

                page_errors = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        page = context.new_page()
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate("id => localStorage.setItem('mjobs-profile', id)", primary)
                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        region = page.get_by_role("region", name="Campaign analytics")
                        expect(region.get_by_role("heading", name="Platform Roles",
                                                  exact=True)).to_be_visible()

                        api_res = page.request.get(f"{origin}/profiles/{primary}/campaign-analytics")
                        self.assertEqual(api_res.status, 200, api_res.text())
                        groups = {(item["campaign_id"], item["source"]): item
                                  for item in api_res.json()["campaigns"]}
                        campaign_data = groups[("campaign-chart", "feed-a")]
                        unattr_data = groups[(None, "feed-a")]

                        card = region.locator("article.fact").filter(has_text="Platform Roles")
                        expect(card).to_have_count(1)
                        expect(card).to_contain_text(
                            "Sample sizes: 1 campaign match batch; 4 raw application events deduplicated to 3."
                        )
                        chart = card.get_by_role("region", name="Funnel chart")
                        for stage, expected_count in (
                            ("qualified_matches", campaign_data["qualified_matches"]),
                            ("applications", campaign_data["applications"]),
                            ("responses", campaign_data["responses"]),
                            ("interviews", campaign_data["interviews"]),
                            ("offers", campaign_data["outcomes"]["offers"]),
                            ("rejections", campaign_data["outcomes"]["rejections"]),
                            ("withdrawals", campaign_data["outcomes"]["withdrawals"]),
                            ("unknown", campaign_data["outcomes"]["unknown"]),
                        ):
                            expect(chart.locator(f"[data-stage='{stage}']")).to_have_attribute(
                                "data-count", str(expected_count),
                            )

                        drill = card.get_by_role("region", name="Funnel drill-through")
                        expect(drill).to_contain_text("Showing 7 of 7 deduplicated records.")

                        chart.locator("[data-stage='qualified_matches']").click()
                        expect(drill).to_contain_text(
                            "Showing 1 of 1 deduplicated record for qualified matches."
                        )
                        expect(drill.locator("li")).to_have_count(1)
                        expect(drill).to_contain_text("job-q1")
                        expect(drill).not_to_contain_text("job-q2")

                        chart.locator("[data-stage='responses']").click()
                        expect(drill).to_contain_text(
                            "Showing 1 of 1 deduplicated record for responses."
                        )
                        expect(drill.locator("li")).to_have_count(1)
                        expect(drill).to_contain_text("RECRUITER_CONTACT")

                        chart.locator("[data-stage='unknown']").click()
                        expect(drill).to_contain_text(
                            "Showing 1 of 1 deduplicated record for unknown outcomes."
                        )
                        expect(drill.locator("li")).to_have_count(1)
                        expect(drill).to_contain_text("Unknown outcome · app-2")

                        chart.get_by_role("button", name="All stages", exact=True).click()
                        expect(drill).to_contain_text("Showing 7 of 7 deduplicated records.")

                        unattr_card = region.locator("article.fact").filter(
                            has_text="Unattributed saved search"
                        )
                        expect(unattr_card).to_have_count(1)
                        expect(unattr_card.get_by_role("region", name="Funnel chart").locator(
                            "[data-stage='applications']"
                        )).to_have_attribute("data-count", str(unattr_data["applications"]))
                        expect(unattr_card).to_contain_text("app-unattributed")
                        expect(unattr_card).to_contain_text("MISSING")
                        self.assertEqual(page_errors, [])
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
                             "Isolated campaign-analytics chart API did not stop")


if __name__ == "__main__":
    unittest.main()
