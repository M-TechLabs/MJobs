"""Connected FIXTURE browser acceptance for saved Jobs filters."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from cli.ui_e2e_jobs_journey import reset_annual_salary_filters
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import register_ats_tenant
from services.discovery.pipeline import discover
from services.discovery.scheduler import schedule_due_sources
from services.discovery.search_history import record_search_history
from services.discovery.search_history_events import build_search_history_record
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from tests.browser.jobs_ui import open_job_filters, open_job_tools

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class SavedSearchFiltersBrowserTests(unittest.TestCase):
    def test_saved_search_receipt_refreshes_on_terminal_collection_in_its_own_scope(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-saved-search-receipt-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})
            source = "fixture-receipt-board"
            source_id = configure_source(store, source)
            for search_id, profile_id, name in (
                (" receipt-search ", "fixture", "Receipt search"),
                ("receipt-search", "fixture", "Unpadded receipt search"),
                ("other-search", "other", "Other receipt search"),
            ):
                save_search_profile(store, {
                    "id": search_id, "profile_id": profile_id, "name": name, "enabled": True,
                    "include_titles": ["Synthetic title"], "source_ids": [source_id],
                })

            def finish_collection(operation_id, state, error):
                # Finish an operation queued by the real API without contacting any board.
                finished_at = datetime.now(timezone.utc).isoformat()
                outcome = {"state": state, "error": error, "attempt_count": 1,
                           "last_attempt_at": finished_at, "updated_at": finished_at}
                with store.engine.begin() as connection:
                    operation = connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one()
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["entity_id"], "fixture")
                    self.assertEqual(operation["params"]["search_profile_id"], " receipt-search ")
                    receipt = build_search_history_record(
                        {**operation, **outcome},
                        {"source": source, "results": 0} if state == "COMPLETED" else {"source": source},
                    )
                    self.assertIsNotNone(receipt)
                    record_search_history(store, receipt, connection=connection)
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation_id).values(**outcome))

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated saved-search receipt API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("""() => {
                        localStorage.setItem('mjobs-profile', 'fixture');
                        localStorage.setItem('mjobs-search-profile:fixture', ' receipt-search ');
                        localStorage.setItem('mjobs-search-profile:other', 'other-search');
                    }""")
                    page.reload(wait_until="domcontentloaded")
                    empty = page.get_by_role("region", name="Empty jobs for Receipt search")
                    expect(empty).to_contain_text("No completed collection has been recorded")

                    def collect():
                        page.get_by_role("button", name="Sources", exact=True).click()
                        with page.expect_response(lambda response:
                                urlsplit(response.url).path == f"/sources/{source_id}/collect"
                                and response.request.method == "POST") as queued:
                            page.get_by_role("button", name=f"Collect Receipt search from {source}",
                                             exact=True).click()
                        self.assertEqual(queued.value.status, 202)
                        return queued.value.json()["operation_id"]

                    for state, error, message in (
                        ("FAILED", "Fixture collection failed", "failed. Review Activity"),
                        ("CANCELLED", "Fixture collection cancelled", "was cancelled"),
                        ("COMPLETED", None, "completed with zero results"),
                    ):
                        with self.subTest(state=state):
                            finish_collection(collect(), state, error)
                            if error:
                                expect(page.get_by_text(
                                    f"Collection {state.lower()}. Review Activity for details.",
                                    exact=True)).to_be_visible()
                                expect(page.get_by_text(f"{state}: {error}", exact=True)).to_have_count(0)
                                page.get_by_role("button", name="Jobs", exact=True).click()
                            expect(empty).to_contain_text(message)

                    operation_id = collect()
                    active_profile = page.get_by_label("Active profile", exact=True)
                    expect(active_profile).to_be_disabled()
                    finish_collection(operation_id, "FAILED", "Fixture collection failed before switch")
                    expect(page.get_by_text("Collection failed. Review Activity for details.",
                                            exact=True)).to_be_visible()
                    expect(page.get_by_text("FAILED: Fixture collection failed before switch",
                                            exact=True)).to_have_count(0)
                    active_profile.select_option("other")
                    page.get_by_role("button", name="Jobs", exact=True).click()
                    other_empty = page.get_by_role("region", name="Empty jobs for Other receipt search")
                    expect(other_empty).to_contain_text("No completed collection has been recorded")
                    active_profile.select_option("fixture")
                    expect(empty).to_contain_text("failed. Review Activity")
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=15)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated saved-search receipt API did not stop")

    def test_saved_priority_and_visibility_choices_restore_and_clear_without_policy_changes(self):
        from services.matching.company_preferences import get_company_preference, set_company_preference
        from services.tracking.jobs import read_job_tracking, set_job_disposition

        with tempfile.TemporaryDirectory(prefix="mjobs-saved-visibility-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'browser.db').as_posix()}"
            store = Store(database_url)
            self.addCleanup(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            with store.engine.connect() as connection:
                hidden = dict(connection.execute(select(m.jobs).where(
                    m.jobs.c.title == "Data Engineer")).mappings().one())
            set_job_disposition(store, "fixture", hidden["id"], "HIDDEN", "browser-save-hide")
            set_company_preference(store, "fixture", hidden["company_id"], "BLACKLISTED", "browser-save-blacklist")
            preference_before = get_company_preference(store, "fixture", hidden["company_id"])
            tracking_before = read_job_tracking(store, "fixture", hidden["id"])
            operations_before = store.count("worker_operations")
            applications_before = store.count("applications")
            store.engine.dispose()
            store = Store(database_url)
            self.addCleanup(store.engine.dispose)

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated saved-visibility API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    legacy = context.request.put(origin + "/search-profiles", data={
                        "id": "legacy-visibility", "profile_id": "fixture", "name": "Legacy saved filters",
                        "enabled": False, "include_titles": [], "remote": "ANY",
                        "employment_types": [], "source_ids": [],
                        "job_filters": {"q": "", "remote_type": "", "provider": "", "sort": "title"},
                    })
                    self.assertEqual(legacy.status, 200, legacy.text())
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    searches = page.get_by_label("Saved search profile", exact=True)
                    expect(searches.locator("option", has_text="Legacy saved filters")).to_have_count(1)
                    dismissed = page.get_by_label("Show hidden and not interested", exact=True)
                    blacklisted = page.get_by_label("Show blacklisted companies", exact=True)
                    job_list = page.locator(".job-list")
                    python_card = job_list.get_by_role("button", name="Example Systems Inc. Python Developer", exact=True)
                    hidden_card = job_list.get_by_role("button", name="Example Systems Inc. Data Engineer", exact=True)
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    blacklisted.check()
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_have_count(0)
                    dismissed.check()
                    expect(hidden_card).to_be_visible()
                    page.get_by_label("Sort", exact=True).select_option("application_priority")
                    open_job_tools(page)
                    page.get_by_label("Saved search name", exact=True).fill("Review hidden employers")
                    with page.expect_response(lambda response:
                            response.url == origin + "/search-profiles"
                            and response.request.method == "PUT") as saved_response:
                        page.get_by_role("button", name="Save current filters", exact=True).click()
                    self.assertEqual(saved_response.value.status, 200, saved_response.value.text())
                    expect(searches.locator("option", has_text="Review hidden employers")).to_have_count(1)
                    saved_id = searches.locator("option", has_text="Review hidden employers").get_attribute("value")
                    persisted = context.request.get(origin + "/search-profiles", params={"profile_id": "fixture"})
                    record = next(row for row in persisted.json()["search_profiles"] if row["id"] == saved_id)
                    self.assertEqual(record["criteria"]["job_filters"]["sort"], "application_priority")
                    self.assertIs(record["criteria"]["job_filters"]["include_dismissed"], True)
                    self.assertIs(record["criteria"]["job_filters"]["include_blacklisted"], True)
                    self.assertFalse(record["enabled"])
                    rejected = context.request.put(origin + "/search-profiles", data={
                        "id": saved_id, "profile_id": "fixture", "name": record["name"], "enabled": True,
                    })
                    self.assertEqual(rejected.status, 422, rejected.text())
                    self.assertIn("Saved Jobs filters must be disabled", rejected.text())
                    page.get_by_role("button", name="Sources", exact=True).click()
                    snapshot = page.locator(".document").filter(
                        has=page.get_by_text("Review hidden employers", exact=True),
                    )
                    expect(snapshot.get_by_text("View only", exact=True)).to_be_visible()
                    expect(snapshot.get_by_role("button", name="Resume search", exact=True)).to_have_count(0)
                    expect(snapshot.get_by_role("button", name=re.compile(r"^Collect"))).to_have_count(0)
                    expect(snapshot.get_by_role("region", name="Schedule “Review hidden employers”")).to_have_count(0)
                    expect(snapshot.get_by_text("Resume this search to collect jobs with it.")).to_have_count(0)
                    expect(snapshot.get_by_role("button", name="Edit search", exact=True)).to_be_visible()
                    expect(page.get_by_role("button", name="Collect local fixture jobs", exact=True)).to_have_count(0)
                    page.get_by_role("button", name=re.compile(r"^Jobs \d+$")).click()
                    expect(searches).to_have_value(saved_id)

                    searches.select_option("")
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_have_count(0)
                    searches.select_option(saved_id)
                    expect(dismissed).to_be_checked()
                    expect(blacklisted).to_be_checked()
                    expect(page.get_by_label("Sort", exact=True)).to_have_value("application_priority")
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_be_visible()

                    def saved_jobs(response):
                        parsed = urlsplit(response.url)
                        return (parsed.path == "/jobs"
                                and dict(parse_qsl(parsed.query)).get("search_profile_id") == saved_id)

                    with page.expect_response(saved_jobs) as dismiss_off:
                        dismissed.uncheck()
                    flags = dict(parse_qsl(urlsplit(dismiss_off.value.url).query))
                    self.assertEqual((flags.get("include_dismissed"), flags.get("include_blacklisted")),
                                     ("false", "true"))
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_have_count(0)
                    dismissed.check()
                    expect(hidden_card).to_be_visible()
                    with page.expect_response(saved_jobs) as blacklist_off:
                        blacklisted.uncheck()
                    flags = dict(parse_qsl(urlsplit(blacklist_off.value.url).query))
                    self.assertEqual((flags.get("include_dismissed"), flags.get("include_blacklisted")),
                                     ("true", "false"))
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    blacklisted.check()
                    expect(hidden_card).to_be_visible()

                    # A reload restores the selected search and its explicit visibility
                    # opt-ins. Choosing All jobs must clear those opt-ins again.
                    page.reload(wait_until="domcontentloaded")
                    expect(searches.locator("option", has_text="Review hidden employers")).to_have_count(1)
                    expect(searches).to_have_value(saved_id)
                    expect(dismissed).to_be_checked()
                    expect(blacklisted).to_be_checked()
                    expect(page.get_by_label("Sort", exact=True)).to_have_value("application_priority")
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_be_visible()
                    searches.select_option("")
                    expect(searches).to_have_value("")
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    searches.select_option(saved_id)
                    expect(dismissed).to_be_checked()
                    expect(blacklisted).to_be_checked()

                    # Old records do not inherit a previous search's opt-ins.
                    searches.select_option("legacy-visibility")
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    empty_snapshot = page.get_by_role("region", name="Empty jobs for Legacy saved filters")
                    expect(empty_snapshot).to_contain_text("Adjust these filters to see jobs already in the workspace.")
                    expect(empty_snapshot.get_by_role("button", name="Manage sources", exact=True)).to_have_count(0)
                    searches.select_option(saved_id)
                    expect(dismissed).to_be_checked()
                    expect(blacklisted).to_be_checked()
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(searches).to_have_value("")
                    expect(searches.locator("option", has_text="Review hidden employers")).to_have_count(0)
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_be_visible()
                    page.get_by_label("Active profile", exact=True).select_option("fixture")

                    # Returning restores this profile's own last selected search.
                    expect(searches).to_have_value(saved_id)
                    expect(dismissed).to_be_checked()
                    expect(blacklisted).to_be_checked()
                    expect(page.get_by_label("Sort", exact=True)).to_have_value("application_priority")
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_be_visible()

                    # An explicit All jobs selection also survives a profile round-trip.
                    searches.select_option("")
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    page.get_by_label("Active profile", exact=True).select_option("other")
                    expect(searches.locator("option", has_text="Review hidden employers")).to_have_count(0)
                    expect(python_card).to_be_visible()
                    expect(hidden_card).to_be_visible()
                    page.get_by_label("Active profile", exact=True).select_option("fixture")
                    expect(searches.locator("option", has_text="Review hidden employers")).to_have_count(1)
                    expect(searches).to_have_value("")
                    expect(dismissed).not_to_be_checked()
                    expect(blacklisted).not_to_be_checked()
                    expect(python_card).to_have_count(0)
                    expect(hidden_card).to_have_count(0)
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()

                self.assertEqual(get_company_preference(store, "fixture", hidden["company_id"]), preference_before)
                self.assertEqual(read_job_tracking(store, "fixture", hidden["id"]), tracking_before)
                self.assertEqual(store.count("worker_operations"), operations_before)
                self.assertEqual(store.count("applications"), applications_before)
                self.assertEqual(schedule_due_sources(store)["scheduled"], [])
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated saved-visibility API did not stop")

    def test_saved_filters_restore_controls_results_and_clear_with_profile_isolation(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-saved-filters-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'browser.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                "email": "other@example.test"})
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            source_a = configure_source(store, "saved-filter-source-a")
            source_b = configure_source(store, "saved-filter-source-b")
            ats_routes = [
                ("Python Developer", "python-board", "python-board", 0.95, ["QUALIFIED_GREENHOUSE_ROUTE"]),
                ("Data Engineer", "source-only-board", None, 0.95, ["TEST_EVIDENCE"]),
                ("Data Engineer", "route-mismatch", "different-tenant", 0.95, ["TEST_EVIDENCE"]),
                ("Data Engineer", "low-confidence-board", "low-confidence-board", 0.74, ["TEST_EVIDENCE"]),
                ("Data Engineer", "blank-evidence-board", "blank-evidence-board", 0.95, ["  "]),
                ("Data Engineer", "ambiguous-board", "ambiguous-board", 0.95, ["TEST_EVIDENCE"]),
            ]
            for title, route_tenant, identity_tenant, confidence, evidence in ats_routes:
                with store.engine.connect() as connection:
                    job = connection.execute(select(m.jobs).where(m.jobs.c.title == title)).mappings().one()
                if identity_tenant is not None:
                    register_ats_tenant(store, job["company_id"], provider="greenhouse",
                                        tenant_identifier=identity_tenant,
                                        confidence=confidence, evidence=evidence)
                with store.engine.begin() as connection:
                    upsert(connection, m.routes, {
                        "id": identity("browser-ats-route", title, route_tenant),
                        "job_id": job["id"], "company_id": job["company_id"],
                        "provider": "greenhouse", "tenant": route_tenant,
                        "requisition": "browser-ats-filter-" + route_tenant,
                        "url": f"https://jobs.example.test/greenhouse/{route_tenant}/{title}",
                    })
            with store.engine.connect() as connection:
                ambiguous_job = connection.execute(select(m.jobs).where(
                    m.jobs.c.title == "Data Engineer")).mappings().one()
            register_ats_tenant(store, ambiguous_job["company_id"], provider="greenhouse",
                                tenant_identifier="ambiguous-board",
                                organization_identifier="second-organization",
                                confidence=0.95, evidence=["SECOND_TEST_EVIDENCE"])
            fixture_now = datetime.now(timezone.utc)
            with store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.title == "Python Developer")
                                   .values(location="Boston, MA", attributes={
                                       "salary_min": 80000, "salary_max": 100000,
                                       "salary_currency": "USD", "salary_period": "YEAR",
                                       "experience_level": "SENIOR", "employment_type": "FULL_TIME",
                                       "skill_ids": ["PYTHON"],
                                       "education_requirement": "BACHELORS_REQUIRED",
                                       "clearance": {"level": "PUBLIC_TRUST"},
                                       "source_id": source_a,
                                       "reported_posted_at": (fixture_now - timedelta(days=1)).isoformat(),
                                       "first_seen_at": (fixture_now - timedelta(days=2)).isoformat(),
                                       "last_seen_at": fixture_now.isoformat()}))
                connection.execute(update(m.jobs).where(m.jobs.c.title == "Data Engineer")
                                   .values(location="Berlin", attributes={
                                       "salary_min": 150000, "salary_max": 180000,
                                       "salary_currency": "EUR", "salary_period": "YEAR",
                                       "experience_level": "STAFF_PLUS", "employment_type": "OTHER",
                                       "skill_ids": ["SQL"],
                                       "education_requirement": "ASSOCIATE_REQUIRED",
                                       "clearance": {"level": "SECRET"},
                                       "source_id": source_b,
                                       "reported_posted_at": (fixture_now - timedelta(days=60)).isoformat(),
                                       "first_seen_at": (fixture_now - timedelta(days=61)).isoformat(),
                                       "last_seen_at": fixture_now.isoformat()}))
                connection.execute(update(m.jobs).where(m.jobs.c.title == "Python Developer")
                                   .values(skills=["Python"]))
                connection.execute(update(m.jobs).where(m.jobs.c.title == "Data Engineer")
                                   .values(skills=["SQL"]))
            operations_before = store.count("worker_operations")
            store.engine.dispose()
            store = Store(database_url)
            with store.engine.connect() as connection:
                durable_dates = {
                    row["title"]: {
                        key: row["attributes"].get(key)
                        for key in ("reported_posted_at", "first_seen_at", "last_seen_at")
                    }
                    for row in connection.execute(select(m.jobs).where(
                        m.jobs.c.title.in_(("Python Developer", "Data Engineer")))).mappings()
                }
            self.assertEqual(durable_dates, {
                "Python Developer": {
                    "reported_posted_at": (fixture_now - timedelta(days=1)).isoformat(),
                    "first_seen_at": (fixture_now - timedelta(days=2)).isoformat(),
                    "last_seen_at": fixture_now.isoformat(),
                },
                "Data Engineer": {
                    "reported_posted_at": (fixture_now - timedelta(days=60)).isoformat(),
                    "first_seen_at": (fixture_now - timedelta(days=61)).isoformat(),
                    "last_seen_at": fixture_now.isoformat(),
                },
            })

            def set_reported_dates(python_date, data_date):
                with store.engine.begin() as connection:
                    for title, value in (("Python Developer", python_date),
                                         ("Data Engineer", data_date)):
                        row = connection.execute(select(m.jobs).where(
                            m.jobs.c.title == title)).mappings().one()
                        connection.execute(update(m.jobs).where(m.jobs.c.id == row["id"]).values(
                            attributes={**row["attributes"], "reported_posted_at": value}))


            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error"))
            try:
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated saved-search API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            parts = urlsplit(route.request.url)
                            query = dict(parse_qsl(parts.query, keep_blank_values=True))
                            if parts.path == "/jobs" and query.get("search_profile_id") == "limited-semantic":
                                # Exercise the real selected-search UI against a one-row API page.
                                query["limit"] = "1"
                                route.continue_(url=urlunsplit(parts._replace(query=urlencode(query))))
                            else:
                                route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    filters = page.locator(".filters")
                    job_list = page.locator(".job-list")
                    python_card = job_list.get_by_role(
                        "button", name="Example Systems Inc. Python Developer", exact=True)
                    data_card = job_list.get_by_role(
                        "button", name="Example Systems Inc. Data Engineer", exact=True)
                    created = context.request.put(origin + "/search-profiles", data={
                        "id": "limited-semantic", "profile_id": "fixture", "name": "Semantic Python only",
                        "enabled": False, "include_titles": ["Python Developer"], "remote": "ANY",
                        "employment_types": [], "source_ids": [], "date_window": "LAST_7_DAYS",
                        "job_filters": {"q": "", "remote_type": "", "provider": "", "sort": "title"},
                    })
                    self.assertEqual(created.status, 200, created.text())
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    open_job_filters(page)
                    selected_search = filters.get_by_label("Saved search profile", exact=True)
                    with page.expect_response(lambda response:
                            "/jobs?" in response.url and "search_profile_id=limited-semantic" in response.url) as limited:
                        selected_search.select_option("limited-semantic")
                    self.assertEqual([job["title"] for job in limited.value.json()["jobs"]], ["Python Developer"])
                    forwarded = dict(parse_qsl(urlsplit(limited.value.request.url).query, keep_blank_values=True))
                    self.assertEqual(forwarded["limit"], "1")
                    for cleared_filter in ("q", "application_link_status", "application_pipeline_status",
                                           "application_capability"):
                        self.assertEqual(forwarded[cleared_filter], "")
                    membership = limited.value.json()["membership_context"]
                    for cleared_filter in ("q", "application_link_status", "application_pipeline_status",
                                           "application_capability"):
                        self.assertEqual(membership["query"][cleared_filter], "")
                    expect(python_card).to_be_visible()
                    expect(page.get_by_label("Posted within", exact=True)).to_have_value("LAST_7_DAYS")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "search_profile_id=limited-semantic" in response.url
                            and "date_window=ANY" in response.url
                            and "posted_within_days" not in response.url) as saved_date_cleared:
                        page.get_by_label("Posted within", exact=True).select_option("")
                    self.assertEqual(saved_date_cleared.value.status, 200)
                    selected_search.select_option("")
                    expect(page.get_by_label("Education requirement", exact=True)).to_have_value("")
                    expect(page.get_by_label("Education requirement", exact=True).locator("option")).to_have_count(6)
                    expect(page.get_by_label("Skill", exact=True)).to_have_value("")
                    expect(page.get_by_label("Skill", exact=True).locator("option", has_text="Active Directory")).to_have_count(1)

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and f"job_source_id={source_a}" in response.url) as source_only:
                        page.get_by_label("Job source", exact=True).select_option(source_a)
                    self.assertEqual(source_only.value.status, 200, source_only.value.text())
                    self.assertEqual([job["title"] for job in source_only.value.json()["jobs"]],
                                     ["Python Developer"])
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "job_source_id=" not in response.url) as source_cleared:
                        page.get_by_label("Job source", exact=True).select_option("")
                    self.assertEqual(len(source_cleared.value.json()["jobs"]), 2)

                    # Every canonical option is user-visible and fetches its literal API window.
                    posted_within = page.get_by_label("Posted within", exact=True)
                    required_windows = {
                        "LAST_HOUR": "Last hour",
                        "TODAY": "Today (UTC)",
                        "LAST_24_HOURS": "24 hours",
                        "LAST_3_DAYS": "3 days",
                        "LAST_7_DAYS": "7 days",
                        "LAST_30_DAYS": "30 days",
                        "CUSTOM": "Custom UTC range",
                    }
                    for value, label in required_windows.items():
                        expect(posted_within.locator(f'option[value="{value}"]')).to_have_text(label)
                    for value in tuple(required_windows)[:-1]:
                        with page.expect_response(lambda response, window=value:
                                response.url.startswith(origin + "/jobs?")
                                and f"date_window={window}" in response.url) as relative:
                            posted_within.select_option(value)
                        self.assertEqual(relative.value.status, 200, relative.value.text())

                    boundary_start = datetime(2026, 10, 1, tzinfo=timezone.utc)
                    boundary_end = datetime(2026, 10, 2, tzinfo=timezone.utc)
                    set_reported_dates(boundary_start.isoformat(), boundary_end.isoformat())
                    posted_within.select_option("CUSTOM")
                    expect(page.get_by_label("Posted after (UTC)", exact=True)).to_be_visible()
                    expect(page.get_by_label("Posted before (UTC)", exact=True)).to_be_visible()
                    page.get_by_label("Posted after (UTC)", exact=True).fill("2026-10-01T00:00")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "date_window=CUSTOM" in response.url
                            and "date_start=2026-10-01T00%3A00%3A00Z" in response.url
                            and "date_end=2026-10-02T00%3A00%3A00Z" in response.url) as custom:
                        page.get_by_label("Posted before (UTC)", exact=True).fill("2026-10-02T00:00")
                    self.assertEqual(custom.value.status, 200)
                    self.assertEqual(
                        {job["title"] for job in custom.value.json()["jobs"]},
                        {"Python Developer", "Data Engineer"},
                    )

                    # Exact endpoints are inclusive; just-before, unknown, and future dates are excluded.
                    set_reported_dates(
                        (boundary_start - timedelta(microseconds=1)).isoformat(),
                        (fixture_now + timedelta(days=1)).isoformat(),
                    )
                    outside = context.request.get(origin + "/jobs", params={
                        "profile_id": "fixture",
                        "date_window": "CUSTOM",
                        "date_start": boundary_start.isoformat().replace("+00:00", "Z"),
                        "date_end": boundary_end.isoformat().replace("+00:00", "Z"),
                    })
                    self.assertEqual(outside.status, 200, outside.text())
                    self.assertEqual(outside.json()["jobs"], [])
                    set_reported_dates(None, (fixture_now + timedelta(days=1)).isoformat())
                    unknown_and_future = context.request.get(origin + "/jobs", params={
                        "profile_id": "fixture", "date_window": "LAST_30_DAYS",
                    })
                    self.assertEqual(unknown_and_future.status, 200, unknown_and_future.text())
                    self.assertEqual(unknown_and_future.json()["jobs"], [])
                    set_reported_dates(
                        (fixture_now - timedelta(days=1)).isoformat(),
                        (fixture_now - timedelta(days=60)).isoformat(),
                    )
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "date_window" not in response.url
                            and "date_start" not in response.url
                            and "date_end" not in response.url
                            and "posted_within_days" not in response.url) as date_cleared:
                        page.get_by_label("Posted within", exact=True).select_option("")
                    self.assertEqual(date_cleared.value.status, 200)
                    expect(page.get_by_label("Posted after (UTC)", exact=True)).to_have_count(0)

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "skill=PYTHON" in response.url) as skill_only:
                        page.get_by_label("Skill", exact=True).select_option("PYTHON")
                    self.assertEqual([job["title"] for job in skill_only.value.json()["jobs"]], ["Python Developer"])
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?") and "skill=" not in response.url) as skill_cleared:
                        page.get_by_label("Skill", exact=True).select_option("")
                    self.assertEqual(skill_cleared.value.status, 200)

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "ats_provider=greenhouse" in response.url) as greenhouse_jobs:
                        page.get_by_label("ATS", exact=True).select_option("greenhouse")
                    self.assertEqual([job["title"] for job in greenhouse_jobs.value.json()["jobs"]],
                                     ["Python Developer"])
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "ats_provider=mock-ats" in response.url) as mock_jobs:
                        page.get_by_label("ATS", exact=True).select_option("mock-ats")
                    self.assertEqual(len(mock_jobs.value.json()["jobs"]), 2)
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?") and "ats_provider=" not in response.url) as ats_cleared:
                        page.get_by_label("ATS", exact=True).select_option("")
                    self.assertEqual(len(ats_cleared.value.json()["jobs"]), 2)

                    page.get_by_label("Search jobs", exact=True).fill("Developer")
                    page.get_by_label("Job title", exact=True).fill("Python")
                    page.get_by_label("Company", exact=True).fill("Example Systems")
                    page.get_by_label("Location text", exact=True).fill("bOsToN")
                    page.get_by_label("Minimum annual salary (USD)", exact=True).fill("80000")
                    page.get_by_label("Maximum annual salary (USD)", exact=True).fill("100000")
                    page.get_by_label("Experience level", exact=True).select_option("SENIOR")
                    page.get_by_label("Employment type", exact=True).select_option("FULL_TIME")
                    page.get_by_label("Skill", exact=True).select_option("PYTHON")
                    page.get_by_label("Education requirement", exact=True).select_option("BACHELORS_REQUIRED")
                    page.get_by_label("Clearance requirement", exact=True).select_option("PUBLIC_TRUST")
                    page.get_by_label("Posted within", exact=True).select_option("LAST_7_DAYS")
                    page.get_by_label("Work location", exact=True).select_option("REMOTE")
                    page.get_by_label("Application provider", exact=True).select_option("mock-ats")
                    page.get_by_label("Job source", exact=True).select_option(source_a)
                    page.get_by_label("ATS", exact=True).select_option("greenhouse")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "experience_level=SENIOR" in response.url
                            and "employment_type=FULL_TIME" in response.url
                            and "skill=PYTHON" in response.url
                            and "education_requirement=BACHELORS_REQUIRED" in response.url
                            and "clearance_level=PUBLIC_TRUST" in response.url
                            and "ats_provider=greenhouse" in response.url
                            and f"job_source_id={source_a}" in response.url
                            and "salary_min=80000" in response.url
                            and "salary_max=100000" in response.url
                            and "sort=company" in response.url) as sorted_jobs:
                        page.get_by_label("Sort", exact=True).select_option("company")
                    self.assertEqual([job["title"] for job in sorted_jobs.value.json()["jobs"]],
                                     ["Python Developer"])
                    open_job_tools(page)
                    page.get_by_label("Saved search name", exact=True).fill("Remote Python roles")
                    page.get_by_role("button", name="Save current filters", exact=True).click()
                    saved = filters.get_by_label("Saved search profile", exact=True)
                    expect(saved.locator("option", has_text="Remote Python roles")).to_have_count(1)

                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    open_job_filters(page)
                    saved = filters.get_by_label("Saved search profile", exact=True)
                    expect(saved.locator("option", has_text="Remote Python roles")).to_have_count(1)
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "q=Developer" in response.url
                            and "title=Python" in response.url
                            and "company=Example+Systems" in response.url
                            and "location=bOsToN" in response.url
                            and "experience_level=SENIOR" in response.url
                            and "employment_type=FULL_TIME" in response.url
                            and "skill=PYTHON" in response.url
                            and "education_requirement=BACHELORS_REQUIRED" in response.url
                            and "clearance_level=PUBLIC_TRUST" in response.url
                            and "ats_provider=greenhouse" in response.url
                            and f"job_source_id={source_a}" in response.url
                            and "salary_min=80000" in response.url
                            and "salary_max=100000" in response.url
                            and "date_window=LAST_7_DAYS" in response.url
                            and "remote_type=REMOTE" in response.url
                            and "provider=mock-ats" in response.url
                            and "sort=company" in response.url) as restored_jobs:
                        saved.select_option(saved.locator("option", has_text="Remote Python roles").get_attribute("value"))
                    self.assertEqual([job["title"] for job in restored_jobs.value.json()["jobs"]],
                                     ["Python Developer"])
                    expect(page.get_by_label("Search jobs", exact=True)).to_have_value("Developer")
                    expect(page.get_by_label("Job title", exact=True)).to_have_value("Python")
                    expect(page.get_by_label("Company", exact=True)).to_have_value("Example Systems")
                    expect(page.get_by_label("Location text", exact=True)).to_have_value("bOsToN")
                    expect(page.get_by_label("Minimum annual salary (USD)", exact=True)).to_have_value("80000")
                    expect(page.get_by_label("Maximum annual salary (USD)", exact=True)).to_have_value("100000")
                    expect(page.get_by_label("Experience level", exact=True)).to_have_value("SENIOR")
                    expect(page.get_by_label("Employment type", exact=True)).to_have_value("FULL_TIME")
                    expect(page.get_by_label("Skill", exact=True)).to_have_value("PYTHON")
                    expect(page.get_by_label("Education requirement", exact=True)).to_have_value("BACHELORS_REQUIRED")
                    expect(page.get_by_label("Clearance requirement", exact=True)).to_have_value("PUBLIC_TRUST")
                    expect(page.get_by_label("ATS", exact=True)).to_have_value("greenhouse")
                    expect(page.get_by_label("Posted within", exact=True)).to_have_value("LAST_7_DAYS")
                    expect(page.get_by_label("Work location", exact=True)).to_have_value("REMOTE")
                    expect(page.get_by_label("Application provider", exact=True)).to_have_value("mock-ats")
                    expect(page.get_by_label("Job source", exact=True)).to_have_value(source_a)
                    expect(page.get_by_label("Sort", exact=True)).to_have_value("company")
                    expect(python_card).to_be_visible()
                    expect(data_card).to_have_count(0)

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "employment_type=" not in response.url) as employment_cleared:
                        page.get_by_label("Employment type", exact=True).select_option("")
                    self.assertEqual(employment_cleared.value.status, 200)
                    expect(page.get_by_label("Employment type", exact=True)).to_have_value("")

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "skill=" not in response.url) as saved_skill_cleared:
                        page.get_by_label("Skill", exact=True).select_option("")
                    self.assertEqual(saved_skill_cleared.value.status, 200)
                    expect(page.get_by_label("Skill", exact=True)).to_have_value("")

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "education_requirement=" not in response.url) as education_cleared:
                        page.get_by_label("Education requirement", exact=True).select_option("")
                    self.assertEqual(education_cleared.value.status, 200)
                    expect(page.get_by_label("Education requirement", exact=True)).to_have_value("")

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "clearance_level=" not in response.url) as clearance_cleared:
                        page.get_by_label("Clearance requirement", exact=True).select_option("")
                    self.assertEqual(clearance_cleared.value.status, 200)
                    expect(page.get_by_label("Clearance requirement", exact=True)).to_have_value("")

                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "q=" in response.url
                            and "title=" not in response.url
                            and "company=" not in response.url
                            and "location=" not in response.url
                            and "experience_level=" not in response.url
                            and "employment_type=" not in response.url
                            and "skill=" not in response.url
                            and "education_requirement=" not in response.url
                            and "clearance_level=" not in response.url
                            and "ats_provider=" not in response.url
                            and "job_source_id=" not in response.url
                            and "salary_min=" not in response.url
                            and "salary_max=" not in response.url
                            and "remote_type=" not in response.url
                            and "provider=" not in response.url
                            and "sort=score" in response.url) as cleared_jobs:
                        saved.select_option("")
                    self.assertEqual(len(cleared_jobs.value.json()["jobs"]), 2)
                    expect(page.get_by_label("Search jobs", exact=True)).to_have_value("")
                    expect(page.get_by_label("Job title", exact=True)).to_have_value("")
                    expect(page.get_by_label("Company", exact=True)).to_have_value("")
                    expect(page.get_by_label("Location text", exact=True)).to_have_value("")
                    expect(page.get_by_label("Minimum annual salary (USD)", exact=True)).to_have_value("")
                    expect(page.get_by_label("Maximum annual salary (USD)", exact=True)).to_have_value("")
                    expect(page.get_by_label("Experience level", exact=True)).to_have_value("")
                    expect(page.get_by_label("Employment type", exact=True)).to_have_value("")
                    expect(page.get_by_label("Skill", exact=True)).to_have_value("")
                    expect(page.get_by_label("Education requirement", exact=True)).to_have_value("")
                    expect(page.get_by_label("Clearance requirement", exact=True)).to_have_value("")
                    expect(page.get_by_label("ATS", exact=True)).to_have_value("")
                    expect(page.get_by_label("Posted within", exact=True)).to_have_value("")
                    expect(page.get_by_label("Work location", exact=True)).to_have_value("")
                    expect(page.get_by_label("Application provider", exact=True)).to_have_value("")
                    expect(page.get_by_label("Job source", exact=True)).to_have_value("")
                    expect(page.get_by_label("Sort", exact=True)).to_have_value("score")

                    # MJ-TH-013: hourly pay, unknown-pay opt-in and reloadable,
                    # profile-scoped saved-search controls use the connected Jobs API.
                    page.get_by_label("Salary unit", exact=True).select_option("HOUR")
                    expect(page.get_by_label("Minimum hourly salary (USD)", exact=True)).to_have_value("")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "salary_period=HOUR" in response.url
                            and "salary_min=25" in response.url) as hourly_jobs:
                        page.get_by_label("Minimum hourly salary (USD)", exact=True).fill("25")
                    self.assertEqual(hourly_jobs.value.status, 200)
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "salary_period=HOUR" in response.url
                            and "salary_min=25" in response.url
                            and "salary_unknown_allowed=true" in response.url) as unknown_jobs:
                        page.get_by_label("Salary availability", exact=True).select_option("ALLOW_UNKNOWN")
                    self.assertEqual(unknown_jobs.value.status, 200)
                    self.assertIn("salary_period=HOUR", page.url)
                    self.assertIn("salary_policy=ALLOW_UNKNOWN", page.url)
                    open_job_tools(page)
                    page.get_by_label("Saved search name", exact=True).fill("Hourly salary transparency")
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "GET"
                            and dict(parse_qsl(urlsplit(response.url).query)).get("profile_id") == "fixture", timeout=5000) as refreshed_searches:
                        with page.expect_response(lambda response:
                                response.url == origin + "/search-profiles"
                                and response.request.method == "PUT", timeout=5000) as saved_response:
                            page.get_by_role("button", name="Save current filters", exact=True).click()
                        self.assertEqual(saved_response.value.status, 200, saved_response.value.text())
                    hourly_search_id = saved_response.value.json()["id"]
                    self.assertEqual(refreshed_searches.value.status, 200)
                    hourly_search = next(row for row in refreshed_searches.value.json()["search_profiles"]
                                         if row["id"] == hourly_search_id)
                    self.assertEqual(hourly_search["name"], "Hourly salary transparency")
                    self.assertEqual(hourly_search["criteria"]["job_filters"]["salary_min"], "25")
                    self.assertEqual(hourly_search["criteria"]["job_filters"]["salary_period"], "HOUR")
                    self.assertEqual(hourly_search["criteria"]["job_filters"]["salary_policy"], "ALLOW_UNKNOWN")
                    saved = filters.get_by_label("Saved search profile", exact=True)
                    expect(saved.locator("option", has_text="Hourly salary transparency")).to_have_count(1)
                    expect(saved).to_have_value(hourly_search_id)
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "GET"
                            and dict(parse_qsl(urlsplit(response.url).query)).get("profile_id") == "fixture", timeout=5000) as reloaded_searches:
                        page.reload(wait_until="domcontentloaded")
                    self.assertEqual(reloaded_searches.value.status, 200)
                    reloaded_hourly_search = next(row for row in reloaded_searches.value.json()["search_profiles"]
                                                  if row["id"] == hourly_search_id)
                    self.assertEqual(reloaded_hourly_search["name"], "Hourly salary transparency")
                    self.assertEqual(reloaded_hourly_search["criteria"]["job_filters"],
                                     hourly_search["criteria"]["job_filters"])
                    expect(saved.locator("option", has_text="Hourly salary transparency")).to_have_count(1)
                    # URL salary values can appear before saved-search hydration reapplies
                    # the selected search. Wait for that restoration before editing them.
                    expect(saved).to_have_value(hourly_search_id)
                    open_job_filters(page)
                    expect(page.get_by_label("Salary unit", exact=True)).to_have_value("HOUR")
                    expect(page.get_by_label("Salary availability", exact=True)).to_have_value("ALLOW_UNKNOWN")
                    expect(page.get_by_label("Minimum hourly salary (USD)", exact=True)).to_have_value("25")
                    page.get_by_label("Salary unit", exact=True).select_option("YEAR")
                    annual_min = page.get_by_label("Minimum annual salary (USD)", exact=True)
                    annual_max = page.get_by_label("Maximum annual salary (USD)", exact=True)
                    annual_min.fill("70000")
                    annual_max.fill("120000")
                    reset_annual_salary_filters(page)
                    expect(annual_min).to_have_value("")
                    expect(annual_max).to_have_value("")
                    expect(page.get_by_label("Salary availability", exact=True)).to_have_value("DEFAULT")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "salary_period=HOUR" in response.url
                            and "salary_min=25" in response.url
                            and "salary_unknown_allowed=true" in response.url) as reopened_hourly:
                        saved.select_option(saved.locator("option", has_text="Hourly salary transparency").get_attribute("value"))
                    self.assertEqual(reopened_hourly.value.status, 200)
                    expect(page.get_by_label("Salary unit", exact=True)).to_have_value("HOUR")
                    expect(page.get_by_label("Salary availability", exact=True)).to_have_value("ALLOW_UNKNOWN")
                    expect(page.get_by_label("Minimum hourly salary (USD)", exact=True)).to_have_value("25")

                    # Controls replace the current URL rather than adding one
                    # entry per keystroke. Retain an entry to exercise real
                    # same-document Back/Forward restoration via popstate.
                    page.evaluate("history.pushState({}, '', location.href)")
                    page.get_by_label("Salary unit", exact=True).select_option("YEAR")
                    expect(page.get_by_label("Minimum annual salary (USD)", exact=True)).to_have_value("")
                    page.get_by_label("Salary availability", exact=True).select_option("KNOWN_ONLY")
                    expect(page).to_have_url(re.compile("salary_policy=KNOWN_ONLY"))
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "salary_period=HOUR" in response.url
                            and "salary_min=25" in response.url
                            and "salary_unknown_allowed=true" in response.url) as history_hourly:
                        page.go_back()
                    self.assertEqual(history_hourly.value.status, 200)
                    expect(page.get_by_label("Salary unit", exact=True)).to_have_value("HOUR")
                    expect(page.get_by_label("Salary availability", exact=True)).to_have_value("ALLOW_UNKNOWN")
                    expect(page.get_by_label("Minimum hourly salary (USD)", exact=True)).to_have_value("25")
                    page.go_forward()
                    expect(page.get_by_label("Salary unit", exact=True)).to_have_value("YEAR")
                    expect(page.get_by_label("Salary availability", exact=True)).to_have_value("KNOWN_ONLY")
                    expect(page.get_by_label("Minimum annual salary (USD)", exact=True)).to_have_value("")
                    page.go_back()
                    expect(page.get_by_label("Salary unit", exact=True)).to_have_value("HOUR")
                    with page.expect_response(lambda response:
                            response.url.startswith(origin + "/jobs?")
                            and "salary_period=HOUR" in response.url
                            and "salary_min=25" in response.url
                            and "sort=salary_high" in response.url) as sorted_hourly:
                        page.get_by_label("Sort", exact=True).select_option("salary_high")
                    self.assertEqual(sorted_hourly.value.status, 200)

                    page.get_by_label("Active profile", exact=True).select_option("other")
                    isolated_search = filters.get_by_label("Saved search profile", exact=True)
                    expect(isolated_search).to_have_value("")
                    expect(isolated_search.locator("option", has_text="Remote Python roles")).to_have_count(0)
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
                self.assertEqual(store.count("worker_operations"), operations_before)
                self.assertEqual(schedule_due_sources(store)["scheduled"], [])
            finally:
                server.should_exit = True
                if 'thread' in locals():
                    # Browser-driven fixture requests may take longer to drain on
                    # Windows' Proactor loop. Keep a bounded, verified shutdown;
                    # the assertion below still fails if the server is alive.
                    thread.join(timeout=15)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated saved-search API did not stop")


if __name__ == "__main__":
    unittest.main()
