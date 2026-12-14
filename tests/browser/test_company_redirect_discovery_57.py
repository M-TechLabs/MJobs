"""#57 mounted blocked-ATS route discovery proof; run only with explicit opt-in and built web."""
import copy
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.requests import list_discovery_requests
from services.dedupe.route_redirects import RouteRedirectProbeClient
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
_BROWSER_SLOT = "MJOBS_COMPANY_REDIRECT_DISCOVERY_57_BROWSER_SLOT"


@unittest.skipUnless(
    os.environ.get(_BROWSER_SLOT) == "1",
    f"set {_BROWSER_SLOT}=1 only after the coordinator allocates the serialized browser slot",
)
@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before mounted blocked-ATS route discovery acceptance",
)
class CompanyRedirectDiscovery57BrowserTests(unittest.TestCase):
    def test_blocked_route_check_records_new_ats_tenant_review_only_on_explicit_click(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-redirect-browser-57-") as directory, ExitStack() as fixture_cleanup:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'redirect-57.db').as_posix()}")
            fixture_cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")

            owner = copy.deepcopy(PROFILE)
            owner["id"] = "fixture"
            owner["preferences"] = {
                "company_discovery": {
                    "company_discovery_enabled": True,
                    "minimum_match_for_discovery": 60,
                    "priority_match_for_discovery": 80,
                    "max_new_company_discoveries_per_hour": 12,
                }
            }
            foreign = copy.deepcopy(owner)
            foreign["id"] = " fixture "
            foreign["name"] = "Synthetic Foreign Profile"
            store.save_profile(owner)
            store.save_profile(foreign)
            owner_profile = store.profile("fixture")
            foreign_profile = store.profile(" fixture ")
            self.assertNotEqual(owner_profile["version"], foreign_profile["version"])

            company_id = "redirect-57-company"
            job_id = "redirect-57-job"
            route_id = "redirect-57-route"
            source_id = "redirect-57-source"
            source_url = "https://board.example/redirect/57"
            denied_target = "https://boards.greenhouse.io/newco/jobs/42?gh_src=private_token"

            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": company_id,
                    "name": "Synthetic Redirect Discovery Employer",
                    "domain": "redirect57.example",
                })
                upsert(connection, m.company_sources, {
                    "id": source_id,
                    "company_id": company_id,
                    "provider": "job-board",
                    "tenant": "",
                    "endpoint": "https://board.example/feed",
                    "discovered_automatically": False,
                    "origin": "AGGREGATOR_IMPORT",
                    "enabled": True,
                    "last_success": "2026-12-13T00:00:00Z",
                })
                upsert(connection, m.jobs, {
                    "id": job_id,
                    "company_id": company_id,
                    "requisition": "req-57",
                    "title": "Synthetic Redirect Platform Engineer",
                    "description": "Synthetic local browser fixture for #57.",
                    "skills": ["Python"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                    "attributes": {
                        "provider": "job-board",
                        "source_resolution": {
                            "selected_candidate_id": "redirect-57-cand",
                            "selected_posting_id": "redirect-57-post",
                            "field_provenance_schema_version": 1,
                            "field_provenance": {},
                            "freshness_metrics_version": 1,
                            "authority": "AGGREGATOR",
                            "authority_evidence": ["Synthetic aggregator source; employer origin is unverified."],
                            "quality": {"score": None, "coverage": 0},
                            "effective_quality": None,
                            "evaluated_at": "2026-12-13T00:00:00+00:00",
                            "candidate_count": 1,
                            "conflicts": [],
                            "selected_application_url": source_url,
                            "route_review_required": False,
                            "preserved_route_id": None,
                            "preserved_route_url": None,
                            "candidates": [{
                                "id": "redirect-57-cand",
                                "posting_id": "redirect-57-post",
                                "company_source_id": source_id,
                                "authority": "AGGREGATOR",
                                "quality": {"score": None, "coverage": 0},
                                "observed_at": "2026-12-13T00:00:00+00:00",
                            }],
                        },
                    },
                })
                for prof in (owner_profile, foreign_profile):
                    upsert(connection, m.matches, {
                        "id": f"match-{prof['id']}",
                        "job_id": job_id,
                        "profile_id": prof["id"],
                        "profile_version": prof["version"],
                        "score": 88.0,
                        "missing": [],
                        "components": {},
                    })
                upsert(connection, m.postings, {
                    "id": "redirect-57-post",
                    "job_id": job_id,
                    "source": "job-board",
                    "source_job_id": "jb-57",
                    "source_url": "https://board.example/jobs/57",
                    "application_url": source_url,
                    "raw": {},
                    "fetched_at": "2026-12-13T00:00:00Z",
                })
                upsert(connection, m.posting_snapshots, {
                    "id": "redirect-57-snap",
                    "posting_id": "redirect-57-post",
                    "raw": {},
                    "sha256": "0" * 64,
                    "retrieved_at": "2026-12-13T00:00:00Z",
                })
                upsert(connection, m.source_quality_observations, {
                    "id": "redirect-57-qual",
                    "company_source_id": source_id,
                    "source_endpoint": "https://board.example/feed",
                    "observed_at": "2026-12-13T00:00:00Z",
                    "succeeded": True,
                })
                upsert(connection, m.posting_value_candidates, {
                    "id": "redirect-57-cand",
                    "posting_id": "redirect-57-post",
                    "posting_snapshot_id": "redirect-57-snap",
                    "company_source_id": source_id,
                    "quality_observation_id": "redirect-57-qual",
                    "observed_at": "2026-12-13T00:00:00Z",
                    "first_party_observed": False,
                    "normalized": {},
                    "application_url": source_url,
                })
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": company_id,
                    "provider": "job-board",
                    "tenant": "",
                    "requisition": "req-57",
                    "url": source_url,
                })

            def stub_request_once(client, url, deadline):
                self.assertEqual(url, source_url)
                return httpx.Response(
                    302,
                    headers={"location": denied_target},
                    request=httpx.Request("GET", url),
                )

            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
            )
            sock = bound_browser_socket()
            fixture_cleanup.callback(sock.close)
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                        patch.object(RouteRedirectProbeClient, "_resolve",
                                     side_effect=AssertionError("DNS must not be called")), \
                        patch.object(RouteRedirectProbeClient, "_request_once", stub_request_once), \
                        patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Owned blocked-ATS discovery API fixture did not start")
                        time.sleep(0.02)

                    external = []
                    discover_posts = []
                    with sync_playwright() as playwright, ExitStack() as cleanup:
                        browser = playwright.chromium.launch(headless=True)
                        cleanup.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        cleanup.callback(context.close)

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page_errors = []
                        page.on("pageerror", lambda _error: page_errors.append("pageerror"))

                        def capture_discover_post(request):
                            path = urlsplit(request.url).path
                            if request.method == "POST" and path.endswith("/discover-blocked-ats"):
                                discover_posts.append((path, request.post_data_json))

                        def switch_profile_and_open_job(profile_id):
                            with page.expect_response(lambda response:
                                    response.request.method == "GET"
                                    and urlsplit(response.url).path == "/jobs"
                                    and parse_qs(urlsplit(response.url).query).get("profile_id") == [profile_id]
                            ) as scoped_jobs:
                                page.locator("#active-profile").select_option(profile_id)
                            self.assertEqual(scoped_jobs.value.status, 200)
                            card = page.locator(f'[data-job-id="{job_id}"]')
                            expect(card).to_be_visible()
                            with page.expect_response(lambda response:
                                    response.request.method == "GET"
                                    and urlsplit(response.url).path == f"/jobs/{job_id}"
                                    and parse_qs(urlsplit(response.url).query).get("profile_id") == [profile_id]
                            ) as scoped_detail:
                                card.click()
                            self.assertEqual(scoped_detail.value.status, 200)
                            mounted_detail = scoped_detail.value.json()
                            resolution = mounted_detail["attributes"]["source_resolution"]
                            self.assertEqual(resolution["selected_candidate_id"], "redirect-57-cand")
                            self.assertEqual(resolution["selected_posting_id"], "redirect-57-post")
                            self.assertEqual(resolution["authority"], "AGGREGATOR")
                            self.assertEqual(resolution["selected_application_url"], source_url)
                            self.assertIsNone(resolution["quality"]["score"])
                            self.assertEqual(resolution["quality"]["coverage"], 0)
                            self.assertIsNone(resolution["effective_quality"])
                            route = next(item for item in mounted_detail["routes"] if item["id"] == route_id)
                            self.assertEqual(route["url"], source_url)
                            self.assertEqual(route["provider"], "job-board")
                            self.assertEqual(route["authority"], "AGGREGATOR")

                        page.on("request", capture_discover_post)
                        page.goto(origin, wait_until="domcontentloaded")
                        switch_profile_and_open_job("fixture")
                        self.assertEqual(discover_posts, [])
                        self.assertEqual(list_discovery_requests(store, "fixture"), [])
                        route_picker = page.get_by_label(
                            "Choose the application route for this job")
                        expect(route_picker).to_be_visible()
                        expect(route_picker.locator(
                            f"option[value='{route_id}']")).to_be_attached()
                        route_picker.select_option(route_id)
                        expect(route_picker).to_have_value(route_id)

                        # Step 1: Normal read-only route check returns BLOCKED.
                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and urlsplit(response.url).path == f"/jobs/{job_id}/routes/{route_id}/resolve"
                        ) as resolve_resp:
                            page.get_by_role("button", name="Check employer route", exact=True).click()
                        self.assertEqual(resolve_resp.value.status, 200)
                        self.assertEqual(resolve_resp.value.json()["status"], "BLOCKED")
                        self.assertEqual(discover_posts, [])

                        # Step 2: Explicit click records NEEDS_ORIGIN_REVIEW for NEW_ATS_TENANT.
                        discover_btn = page.get_by_role("button", name="Request ATS discovery review", exact=True)
                        expect(discover_btn).to_be_enabled()
                        expected_path = f"/profiles/fixture/jobs/{job_id}/routes/{route_id}/discover-blocked-ats"
                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and urlsplit(response.url).path == expected_path
                        ) as discover_resp:
                            discover_btn.click()
                        self.assertEqual(discover_resp.value.status, 200)
                        self.assertEqual(discover_resp.value.request.post_data_json, {
                            "expected_profile_version": owner_profile["version"],
                        })
                        payload = discover_resp.value.json()
                        self.assertEqual(payload["status"], "BLOCKED")
                        self.assertEqual(payload["reason"], "REDIRECT_BLOCKED")
                        self.assertEqual(payload["ats_hint"], {
                            "provider": "greenhouse",
                            "tenant": "newco",
                            "verified": False,
                        })
                        self.assertNotIn("candidate_url", payload)
                        self.assertEqual(payload["discovery_request"]["state"], "NEEDS_ORIGIN_REVIEW")

                        region = page.get_by_role("region", name="Employer route check for job-board · tenant unknown")
                        expect(region).to_contain_text("ATS discovery review requested")
                        expect(region).to_contain_text("still requires origin review")
                        self.assertEqual(region.locator('a[href*="greenhouse.io"]').count(), 0)

                        # Repeat click does not create duplicate requests or operations.
                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and urlsplit(response.url).path == expected_path
                        ) as repeat_resp:
                            discover_btn.click()
                        self.assertEqual(repeat_resp.value.status, 200)
                        self.assertEqual(repeat_resp.value.json()["discovery_request"]["revision"], 1)

                        requests_after = list_discovery_requests(store, "fixture")
                        self.assertEqual(len(requests_after), 1)
                        self.assertIn("NEW_ATS_TENANT", requests_after[0]["reasons"])
                        self.assertEqual(requests_after[0]["status"], "NEEDS_ORIGIN_REVIEW")

                        # Switching to foreign profile cannot affect old owner.
                        switch_profile_and_open_job(" fixture ")
                        self.assertEqual(list_discovery_requests(store, " fixture "), [])
                        self.assertEqual(len(list_discovery_requests(store, "fixture")), 1)

                        with store.engine.connect() as connection:
                            self.assertEqual(connection.execute(select(func.count()).select_from(m.operations)).scalar_one(), 0)
                            self.assertEqual(connection.execute(select(func.count()).select_from(m.company_ats_tenants)).scalar_one(), 0)
                            self.assertEqual(connection.execute(select(func.count()).select_from(m.routes)).scalar_one(), 1)
                            self.assertEqual(connection.execute(select(func.count()).select_from(m.company_sources)).scalar_one(), 1)
                        self.assertEqual(external, [])
                        self.assertEqual(page_errors, [], "Mounted fixture must not produce a page error")
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive(), "Owned blocked-ATS discovery API fixture must stop")


if __name__ == "__main__":
    unittest.main()
