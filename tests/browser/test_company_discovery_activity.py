"""Connected browser proof for safe, durable company discovery activity."""
import copy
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
            with store.engine.begin() as connection:
                request_row = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.profile_id == "fixture"
                )).mappings().one())
                connection.execute(m.operations.insert().values(
                    id="browser-company-history-attempt", kind="COMPANY_DISCOVER",
                    entity_id=request_row["company_id"],
                    params={"profile_id": "fixture", "private_url": "https://private.invalid/?token=secret"},
                    state="DEAD_LETTERED", error="COMPANY_OFFICIAL_WEBSITE_NOT_FOUND",
                    updated_at="2026-10-08T09:20:00+00:00", attempt_count=2,
                    last_attempt_at="2026-10-08T09:19:00+00:00",
                    dead_lettered_at="2026-10-08T09:20:00+00:00",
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
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated company-activity API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    # Extend the live, profile-scoped API response with structured
                    # canonical labels to cover each literal renderer surface.
                    origins = ("Arbeitnow", "Remote OK", "Remotive", "USAJOBS",
                               "We Work Remotely", "YubHub")

                    def add_origin_surfaces(route):
                        response = route.fetch()
                        body = response.json()
                        body["events"].extend({
                            "event_type": "COMPANY_DISCOVERED",
                            "summary": f"Discovered Origin Surface {index}",
                            "origin": origin,
                            "timestamp": "2026-10-08T09:00:00+00:00",
                            "debug_payload": "SYNTHETIC_ORIGIN_DEBUG_SECRET",
                        } for index, origin in enumerate(origins))
                        route.fulfill(response=response, json=body)

                    page.route("**/profiles/fixture/company-discovery/activity*", add_origin_surfaces)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.locator("#active-profile").select_option("fixture")
                    navigate_to_tab(page, "Activity")
                    activity = page.get_by_role("list", name="Company discovery activity")
                    expect(activity).to_contain_text("Discovered Acme Systems")
                    for origin_label in origins:
                        expect(activity).to_contain_text(f"from {origin_label}")
                    expect(activity).not_to_contain_text("SYNTHETIC_ORIGIN_DEBUG_SECRET")
                    expect(activity).to_contain_text("Added direct employer source")
                    expect(activity).not_to_contain_text("SYNTHETIC_BROWSER_RAW_SECRET")
                    expect(activity).not_to_contain_text("synthetic-private-source-id")
                    expect(activity).not_to_contain_text("unknown")
                    expect(activity).to_contain_text("Company discovery attempt needs review.")
                    page.get_by_text("Discovery details for Example Public Employer", exact=True).click()
                    expect(activity).to_contain_text("Previously unseen company")
                    expect(activity).to_contain_text("High-match job")
                    expect(activity).to_contain_text("DEAD_LETTERED")
                    expect(activity).to_contain_text("94% confidence (ATS detection)")
                    expect(activity).to_contain_text("No official employer website could be verified.")
                    expect(activity).not_to_contain_text("private.invalid")
                    expect(activity).not_to_contain_text("PUBLIC_API_BOARD")

                    with page.expect_response(lambda response: response.request.method == "GET"
                                               and urlsplit(response.url).path.endswith("/company-discovery/activity")):
                        page.get_by_role("button", name="Refresh activity", exact=True).click()
                    expect(activity).to_contain_text("Discovered Acme Systems")
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Activity")
                    reloaded = page.get_by_role("list", name="Company discovery activity")
                    expect(reloaded).to_contain_text("Discovered Acme Systems")
                    expect(reloaded).to_contain_text("Added direct employer source")
                    expect(reloaded).not_to_contain_text("OTHER_PROFILE_BROWSER_SECRET")
                    page.unroute("**/profiles/fixture/company-discovery/activity*", add_origin_surfaces)

                    navigate_to_tab(page, "Profile")
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    navigate_to_tab(page, "Activity")
                    other_activity = page.get_by_role("list", name="Company discovery activity")
                    expect(other_activity).to_contain_text("Discovered Acme Systems")
                    expect(other_activity).not_to_contain_text("Company discovery attempt needs review.")
                    expect(other_activity).not_to_contain_text("Discovery details for Example Public Employer")
                    expect(other_activity).not_to_contain_text("Added direct employer source")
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

                            navigate_to_tab(page, "Profile")
                            held = []
                            activity_url = f"{origin}/profiles/fixture/company-discovery/activity?*"

                            def hold_fixture_response(route):
                                held.append((route, route.fetch()))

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
                            else:
                                expect(panel).to_contain_text(
                                    "The current API does not retain standalone ATS detection failures.")
                            expect(panel).not_to_contain_text(expected_failure)

                            with page.expect_response(lambda response:
                                    response.request.method == "GET"
                                    and urlsplit(response.url).path ==
                                    "/profiles/fixture/company-discovery/activity"):
                                held[0][0].fulfill(response=held[0][1])
                            # Wait for browser fetch continuations and React paint,
                            # rather than accepting an immediate pre-response check.
                            page.evaluate("() => new Promise(resolve => requestAnimationFrame("
                                          "() => requestAnimationFrame(resolve)))")
                            expect(page.get_by_label("Active profile", exact=True)).to_have_value("other")
                            expect(panel).not_to_contain_text(expected_failure)
                            if destination == "Activity":
                                expect(panel).to_contain_text("Discovered Acme Systems")
                            context.unroute(activity_url, hold_fixture_response)

                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated company-activity API must stop")


if __name__ == "__main__":
    unittest.main()
