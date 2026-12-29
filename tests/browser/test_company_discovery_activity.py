"""Connected browser proof for safe, durable company discovery activity."""
import copy
import re
from pathlib import Path
from fixtures.browser_ports import bound_browser_socket
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import insert, select, update
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class CompanyDiscoveryActivityBrowserTests(unittest.TestCase):
    def test_activity_is_visible_after_refresh_and_reload_and_is_profile_scoped(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-activity-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Synthetic Applicant",
                                "email": "other@example.invalid"})
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "browser-activity-acme", "name": "Acme Systems", "domain": "",
                })
                connection.execute(insert(m.audit), [
                    {
                        "id": "browser-activity-discovered", "entity_id": "fixture",
                        "action": "COMPANY_DISCOVERED", "timestamp": "2026-10-08T09:00:00+00:00",
                        "payload": {"company_id": "browser-activity-acme",
                                    "raw_payload": "SYNTHETIC_BROWSER_RAW_SECRET",
                                    "imported_count": None},
                    },
                    {
                        "id": "browser-activity-enrolled", "entity_id": "fixture",
                        "action": "COMPANY_SOURCE_ENROLLED", "timestamp": "2026-10-08T09:05:00+00:00",
                        "payload": {"company_id": "browser-activity-acme",
                                    "company_source_id": "synthetic-private-source-id",
                                    "raw_payload": "SYNTHETIC_BROWSER_RAW_SECRET"},
                    },
                    {
                        "id": "browser-activity-other-profile", "entity_id": "other",
                        "action": "COMPANY_DISCOVERED", "timestamp": "2026-10-08T09:10:00+00:00",
                        "payload": {"company_id": "browser-activity-acme",
                                    "raw_payload": "OTHER_PROFILE_BROWSER_SECRET"},
                    },
                ])
            discovery_source = configure_source(store, "activity-browser-discovery")

            def fixture_response(request):
                if request.url.path.endswith("/jobs"):
                    return httpx.Response(200, json={"jobs": [RAW]})
                return httpx.Response(200, json={"name": "Example Public Employer"})

            collect_source(
                store, discovery_source, "fixture",
                transport=httpx.MockTransport(fixture_response),
            )
            remoteok_collector_id = configure_source(
                store, "default", provider="remoteok", jitter_seconds=0,
            )
            with store.engine.begin() as connection:
                request_row = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.profile_id == "fixture"
                )).mappings().one())
                base_candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                    m.posting_value_candidates.c.id == request_row["candidate_id"]
                )).mappings().one())
                remoteok_source_id = "browser-activity-remoteok-source"
                remoteok_candidate_id = "browser-activity-remoteok-candidate"
                remoteok_request_id = "browser-activity-remoteok-request"
                remoteok_operation_id = "browser-activity-remoteok-operation"
                remoteok_start = "2026-10-08T10:09:00+00:00"
                remoteok_discovered = "2026-10-08T10:10:30+00:00"
                remoteok_finished = "2026-10-08T10:11:00+00:00"
                remoteok_endpoint = "https://remoteok.example/jobs"
                source_snapshot = {
                    "company_id": request_row["company_id"], "provider": "remoteok",
                    "tenant": "default", "endpoint": remoteok_endpoint,
                    "collector_source_id": remoteok_collector_id,
                }
                connection.execute(m.company_sources.insert().values(
                    id=remoteok_source_id, company_id=request_row["company_id"],
                    provider="remoteok", tenant="default", endpoint=remoteok_endpoint,
                    discovered_automatically=True, collection_strategy="API",
                    collector_source_id=remoteok_collector_id,
                ))
                connection.execute(m.source_quality_observations.insert().values(
                    id="browser-activity-remoteok-observation",
                    company_source_id=remoteok_source_id, source_endpoint=remoteok_endpoint,
                    observed_at=remoteok_discovered, succeeded=True, available=True,
                    enumerated=1, accepted=1, completeness_sum=1, salary_known=0,
                ))
                normalized = copy.deepcopy(base_candidate["normalized"])
                normalized["attributes"] = {
                    "provider": "remoteok", "tenant": "default",
                    "source_endpoint": remoteok_endpoint, "source_id": remoteok_source_id,
                    "debug_payload": "SYNTHETIC_CANDIDATE_DEBUG_SECRET",
                }
                connection.execute(m.posting_value_candidates.insert().values(
                    id=remoteok_candidate_id, posting_id=base_candidate["posting_id"],
                    posting_snapshot_id=base_candidate["posting_snapshot_id"],
                    company_source_id=remoteok_source_id,
                    quality_observation_id="browser-activity-remoteok-observation",
                    observed_at=remoteok_discovered, first_party_observed=False,
                    normalized=normalized, application_url=base_candidate["application_url"],
                ))
                connection.execute(m.operations.insert().values(
                    id=remoteok_operation_id, kind="COMPANY_DISCOVER",
                    entity_id=request_row["company_id"],
                    params={"profile_id": "fixture", "discovery_request_id": remoteok_request_id,
                            "discovery_request_revision": 1},
                    state="COMPLETED", updated_at=remoteok_finished,
                    last_attempt_at=remoteok_start, attempt_count=1,
                ))
                connection.execute(m.company_discovery_requests.insert().values(
                    id=remoteok_request_id, company_id=request_row["company_id"],
                    company_source_id=remoteok_source_id, candidate_id=remoteok_candidate_id,
                    trigger_job_id=request_row["trigger_job_id"], profile_id="fixture",
                    profile_version=request_row["profile_version"], reasons=["PREVIOUSLY_UNSEEN_COMPANY"],
                    highest_match_score=None, created_at=remoteok_start,
                    last_seen_at=remoteok_start, state="QUEUED", revision=1,
                    selected_website="https://employer.example/careers",
                    authorization="VERIFIED_DOMAIN", domain_evidence=[],
                    source_snapshot=source_snapshot, operation_id=remoteok_operation_id,
                ))
                connection.execute(m.audit.insert(), [
                    {"id": "browser-activity-remoteok-profile-event", "entity_id": "fixture",
                     "action": "COMPANY_DISCOVERED", "timestamp": remoteok_discovered,
                     "payload": {"company_id": request_row["company_id"],
                                 "raw_payload": "SYNTHETIC_ORIGIN_RAW_SECRET"}},
                    {"id": "browser-activity-remoteok-source-created",
                     "entity_id": request_row["company_id"],
                     "action": "COMPANY_SOURCE_DISCOVERED", "timestamp": remoteok_finished,
                     "payload": {"provider": "remoteok", "debug_payload": "SYNTHETIC_ORIGIN_DEBUG_SECRET",
                                 "discovery_request_id": "another-request",
                                 "discovery_operation_id": remoteok_operation_id}},
                    {"id": "browser-activity-feed-import", "entity_id": request_row["company_id"],
                     "action": "COMPANY_FEED_IMPORT_COMPLETE", "timestamp": remoteok_finished,
                     "payload": {"profile_id": "fixture", "jobs_enumerated": 50,
                                 "jobs_imported": 47, "matched_jobs": 6,
                                 "raw_payload": "SYNTHETIC_FEED_RAW_SECRET"}},
                ])
                connection.execute(m.operations.insert().values(
                    id="browser-company-history-attempt", kind="COMPANY_DISCOVER",
                    entity_id=request_row["company_id"],
                    params={"profile_id": "fixture", "private_url": "https://private.invalid/?token=secret"},
                    state="DEAD_LETTERED", error="COMPANY_OFFICIAL_WEBSITE_NOT_FOUND",
                    updated_at="2026-10-08T09:20:00+00:00", attempt_count=2,
                    last_attempt_at="2026-10-08T09:19:00+00:00",
                    dead_lettered_at="2026-10-08T09:20:00+00:00",
                ))
                connection.execute(m.operations.insert().values(
                    id="browser-company-ats-tenant-review", kind="COMPANY_DISCOVER",
                    entity_id=request_row["company_id"],
                    params={"profile_id": "fixture", "discovery_request_id": request_row["id"]},
                    state="DEAD_LETTERED", error="COMPANY_ATS_TENANT_REVIEW_REQUIRED",
                    updated_at="2026-10-08T09:21:00+00:00", attempt_count=1,
                    last_attempt_at="2026-10-08T09:20:00+00:00",
                    dead_lettered_at="2026-10-08T09:21:00+00:00",
                ))
                connection.execute(update(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_row["id"]
                ).values(operation_id="browser-company-history-attempt", authorization="USER_REVIEWED"))
                connection.execute(m.audit.insert().values(
                    id="browser-company-history-ats", entity_id=request_row["company_id"],
                    action="COMPANY_ATS_DETECTION_REVIEW", timestamp="2026-10-08T09:15:00+00:00",
                    payload={"status": "MATCH", "provider": "greenhouse", "confidence": 0.94,
                             "evidence": ["PUBLIC_API_BOARD"],
                             "private_url": "https://private.invalid/ats"},
                ))
            record_company_domain(
                store, request_row["company_id"], "employer.example",
                "VERIFIED_EXISTING_DOMAIN", ["Synthetic first-party evidence"],
            )
            app = create_app(store, "http://127.0.0.1:1", ROOT,
                             "redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            browser = None
            context = None
            held_responses = []
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated company-activity API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    try:
                        external = []

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        navigate_to_tab(page, "Activity")
                        activity = page.get_by_role("list", name="Company discovery activity")
                        expect(activity).to_contain_text("Discovered Acme Systems")
                        expect(activity).to_contain_text("Discovered Example Public Employer")
                        expect(activity).not_to_contain_text("Discovered Example Public Employer from Remote OK")
                        expect(activity).to_contain_text("Resolved official domain")
                        expect(activity).to_contain_text("Detected Greenhouse")
                        expect(activity).to_contain_text("Imported 47 active openings")
                        expect(activity).to_contain_text("6 openings match this profile")
                        expect(activity).not_to_contain_text("SYNTHETIC_ORIGIN_RAW_SECRET")
                        expect(activity).not_to_contain_text("SYNTHETIC_ORIGIN_DEBUG_SECRET")
                        expect(activity).not_to_contain_text("SYNTHETIC_FEED_RAW_SECRET")
                        expect(activity).to_contain_text("Added direct employer source")
                        expect(activity).not_to_contain_text("SYNTHETIC_BROWSER_RAW_SECRET")
                        expect(activity).not_to_contain_text("synthetic-private-source-id")
                        expect(activity).not_to_contain_text("unknown")
                        expect(activity).to_contain_text("Company discovery attempt needs review.")
                        activity.get_by_role("listitem").filter(
                            has_text="Company discovery attempt needs review."
                        ).get_by_text("Discovery details for Example Public Employer", exact=True).click()
                        expect(activity).to_contain_text("Previously unseen company")
                        expect(activity).to_contain_text("High-match job")
                        expect(activity).to_contain_text("DEAD_LETTERED")
                        expect(activity).to_contain_text("94% confidence (ATS detection)")
                        expect(activity).to_contain_text("No official employer website could be verified.")
                        expect(activity).not_to_contain_text("private.invalid")
                        expect(activity).not_to_contain_text("PUBLIC_API_BOARD")

                        with store.engine.begin() as connection:
                            connection.execute(update(m.audit).where(
                                m.audit.c.id == "browser-activity-remoteok-source-created"
                            ).values(payload={
                                "provider": "remoteok", "debug_payload": "SYNTHETIC_ORIGIN_DEBUG_SECRET",
                                "discovery_request_id": remoteok_request_id,
                                "discovery_operation_id": remoteok_operation_id,
                            }))
                        with page.expect_response(lambda response: response.request.method == "GET"
                                                   and urlsplit(response.url).path.endswith("/company-discovery/activity")):
                            page.get_by_role("button", name="Refresh activity", exact=True).click()
                        expect(activity).to_contain_text("Discovered Example Public Employer from Remote OK")
                        page.reload(wait_until="domcontentloaded")
                        navigate_to_tab(page, "Activity")
                        reloaded = page.get_by_role("list", name="Company discovery activity")
                        expect(reloaded).to_contain_text("Discovered Acme Systems")
                        expect(reloaded).to_contain_text("Added direct employer source")
                        expect(reloaded).not_to_contain_text("OTHER_PROFILE_BROWSER_SECRET")
                        navigate_to_tab(page, "Profile")
                        page.get_by_label("Active profile", exact=True).select_option("other")
                        navigate_to_tab(page, "Activity")
                        other_activity = page.get_by_role("list", name="Company discovery activity")
                        expect(other_activity).to_contain_text("Discovered Acme Systems")
                        expect(other_activity).not_to_contain_text("Company discovery attempt needs review.")
                        expect(other_activity).not_to_contain_text("Discovery details for Example Public Employer")
                        expect(other_activity).not_to_contain_text("Added direct employer source")
                        expect(other_activity).not_to_contain_text("Imported 47 active openings")
                        expect(other_activity).not_to_contain_text("6 openings match this profile")
                        expect(other_activity).not_to_contain_text("SYNTHETIC_BROWSER_RAW_SECRET")

                        # Exercise a real profile switch while each destination stays
                        # open, then deliver an older profile's HTTP response late.
                        with store.engine.begin() as connection:
                            connection.execute(update(m.operations).where(
                                m.operations.c.id == "browser-company-history-attempt"
                            ).values(error="COMPANY_ATS_REVIEW_REQUIRED"))

                        for destination in ("Activity", "Diagnostics"):
                            with self.subTest(destination=destination):
                                navigate_to_tab(page, "Profile")
                                page.get_by_label("Active profile", exact=True).select_option("other")
                                page.get_by_role("button", name=destination, exact=True).click()
                                with page.expect_response(lambda response:
                                        response.request.method == "GET"
                                        and urlsplit(response.url).path ==
                                        "/profiles/fixture/company-discovery/activity"):
                                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                                panel = (
                                    page.get_by_role("list", name="Company discovery activity")
                                    if destination == "Activity"
                                    else page.get_by_role("region", name="ATS detection failures")
                                )
                                expected_failure = (
                                    "Company discovery attempt needs review."
                                    if destination == "Activity"
                                    else "The careers system needs a manual review."
                                )
                                expect(panel).to_contain_text(expected_failure)
                                if destination == "Diagnostics":
                                    expect(panel).to_contain_text("COMPANY_ATS_TENANT_REVIEW_REQUIRED")

                                navigate_to_tab(page, "Profile")
                                held = []
                                activity_url = f"{origin}/profiles/fixture/company-discovery/activity?*"

                                def hold_fixture_response(route):
                                    response = route.fetch()
                                    held_responses.append(response)
                                    held.append((route, response))

                                context.route(activity_url, hold_fixture_response)
                                with page.expect_request(lambda request:
                                        request.method == "GET"
                                        and urlsplit(request.url).path ==
                                        "/profiles/fixture/company-discovery/activity"):
                                    page.get_by_role("button", name=destination, exact=True).click()
                                hold_deadline = time.monotonic() + 5
                                while not held and time.monotonic() < hold_deadline:
                                    page.wait_for_timeout(10)
                                self.assertEqual(len(held), 1, "Old profile response was not held")

                                with page.expect_response(lambda response:
                                        response.request.method == "GET"
                                        and urlsplit(response.url).path ==
                                        "/profiles/other/company-discovery/activity"):
                                    page.get_by_label("Active profile", exact=True).select_option("other")
                                if destination == "Activity":
                                    expect(panel).to_contain_text("Discovered Acme Systems")
                                    expect(panel).not_to_contain_text(expected_failure)
                                else:
                                    healthy_ats_row = page.get_by_role("row", name="ATS detection failures")
                                    expect(healthy_ats_row).to_contain_text(
                                        "The current API does not retain standalone ATS detection failures.")
                                    expect(healthy_ats_row).not_to_contain_text(expected_failure)
                                    expect(panel).to_have_count(0)

                                with page.expect_response(lambda response:
                                        response.request.method == "GET"
                                        and urlsplit(response.url).path ==
                                        "/profiles/fixture/company-discovery/activity"):
                                    held_response = held[0][1]
                                    try:
                                        held[0][0].fulfill(response=held_response)
                                    finally:
                                        # Release route.fetch's upstream API connection so
                                        # the mounted Uvicorn server can drain on shutdown.
                                        held_response.dispose()
                                        held_responses.remove(held_response)
                                # Wait for browser fetch continuations and React paint,
                                # rather than accepting an immediate pre-response check.
                                page.evaluate("() => new Promise(resolve => requestAnimationFrame("
                                              "() => requestAnimationFrame(resolve)))")
                                expect(page.get_by_label("Active profile", exact=True)).to_have_value("other")
                                if destination == "Activity":
                                    expect(panel).not_to_contain_text(expected_failure)
                                    expect(panel).to_contain_text("Discovered Acme Systems")
                                else:
                                    healthy_ats_row = page.get_by_role("row", name="ATS detection failures")
                                    expect(healthy_ats_row).not_to_contain_text(expected_failure)
                                    expect(healthy_ats_row).to_contain_text(
                                        "The current API does not retain standalone ATS detection failures.")
                                    expect(panel).to_have_count(0)
                                context.unroute(activity_url, hold_fixture_response)

                        # Exercise every primary destination through the mounted
                        # application at a narrow viewport. The fixture already
                        # proves profile switching and stale-response isolation;
                        # this sweep checks the actual accessible controls and
                        # each declared deep-link target without activating actions.
                        page.set_viewport_size({"width": 390, "height": 844})
                        destinations = [
                            ("Dashboard", "Your opportunities at a glance.", "dashboard"),
                            ("Jobs", "Find your next opportunity.", None),
                            ("Saved Searches", "Manage reusable job searches.", "saved-searches"),
                            ("Companies", "Explore company sources.", "companies"),
                            ("Applications", "Track application progress.", None),
                            ("Review Queue", "Review application blockers.", None),
                            ("Documents", "Review and manage your saved documents.", "documents"),
                            ("Automation", "See automation at a glance.", "automation"),
                            ("Sources", "Choose where to look.", "sources"),
                            ("Analytics", "Understand your activity and outcomes.", "analytics"),
                            ("Settings", "Configure workspace settings.", None),
                            ("Diagnostics", "Review recorded failures and recovery options.", "diagnostics"),
                        ]
                        mobile_nav = page.get_by_role("navigation", name="Daily work")
                        bottom_destinations = {"Dashboard", "Jobs", "Applications", "Review Queue"}
                        for label, title, anchor in destinations:
                            with self.subTest(destination=label):
                                if label in bottom_destinations:
                                    button = mobile_nav.get_by_role("button", name=label, exact=False)
                                    expect(button).to_be_visible()
                                    button.click()
                                else:
                                    more_button = mobile_nav.get_by_role("button", name=re.compile(r"^More(?: pages| · )"))
                                    expect(more_button).to_be_visible()
                                    more_button.click()
                                    dialog = page.get_by_role("dialog", name="More pages")
                                    expect(dialog).to_be_visible()
                                    if label == "Saved Searches":
                                        button = dialog.locator('button[data-navigation-anchor="saved-searches"]')
                                    else:
                                        button = dialog.locator("button.more-sheet-item").filter(
                                            has=page.locator("strong").get_by_text(label, exact=True))
                                    expect(button).to_be_visible()
                                    button.click()
                                expect(page.locator("main header h1")).to_have_text(title)
                                if anchor:
                                    expect(page.locator(f"#{anchor}")).to_have_count(1)
                                    expect(page.locator(f"#{anchor}")).to_be_visible()

                        self.assertEqual(errors, [])
                        self.assertEqual(external, [])
                    finally:
                        try:
                            for response in held_responses:
                                response.dispose()
                            held_responses.clear()
                        finally:
                            try:
                                context.close()
                            finally:
                                browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated company-activity API must stop")


if __name__ == "__main__":
    unittest.main()
