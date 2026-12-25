"""Connected Chromium coverage for saved-search campaign configuration."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CampaignConfigurationConnectedTests(unittest.TestCase):
    def test_saved_search_configuration_create_edit_pause_resume_and_schedule_lineage(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-campaign-config-browser-") as directory:
            root = Path(directory)
            profile_id = "campaign-config-browser-profile"
            search_name = "Connected campaign configuration"
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile({**PROFILE, "id": profile_id})
                source_id = configure_source(
                    store, "campaign-config-browser-source", provider="greenhouse",
                    enabled=True, poll_interval=300, jitter_seconds=0,
                )
            except BaseException:
                store.engine.dispose()
                raise

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error", timeout_graceful_shutdown=3,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated campaign-configuration API did not start")
                    time.sleep(0.02)

                external_requests = []
                observed_requests = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()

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
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate(f"localStorage.setItem('mjobs-profile', {profile_id!r})")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile_id)
                    page.get_by_role("button", name="Sources", exact=True).click()
                    expect(page.get_by_role("heading", name="Scheduled search profiles")).to_be_visible()

                    page.get_by_label("Search name", exact=True).fill(search_name)
                    page.get_by_label("Include titles", exact=True).fill("Synthetic systems engineer")
                    page.get_by_label("Campaign document policy", exact=True).select_option(
                        "USER_REQUESTED_REVIEWED_DRAFTS",
                    )
                    page.get_by_label("Allow scheduled discovery for this campaign", exact=True).check()
                    page.get_by_label("Campaign daily limit", exact=True).fill("7")
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "PUT") as created:
                        page.get_by_role("button", name="Save search", exact=True).click()
                    self.assertEqual(created.value.status, 200, created.value.text())
                    search_id = created.value.json()["id"]

                    schedule = page.get_by_role(
                        "region", name=f'Schedule “{search_name}”',
                    )
                    schedule.get_by_label("Enable scheduled discovery", exact=True).check()
                    schedule.get_by_label("Interval (seconds)", exact=True).fill("300")
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "PUT") as schedule_saved:
                        page.get_by_role("button", name="Save schedule", exact=True).click()
                    self.assertEqual(schedule_saved.value.status, 200, schedule_saved.value.text())

                    def read_search():
                        response = page.request.get(origin + f"/search-profiles/{search_id}")
                        self.assertEqual(response.status, 200, response.text())
                        return response.json()

                    def configuration(search):
                        return search["criteria"]["campaign_configuration"]

                    def assert_configuration(search, *, mode, daily_limit):
                        value = configuration(search)
                        self.assertEqual(value["schema_version"], 1)
                        self.assertRegex(value["configuration_version"], r"^sha256:[0-9a-f]{64}$")
                        self.assertEqual(value["document_policy"], {
                            "mode": mode, "require_user_review": True,
                        })
                        self.assertEqual(value["automation_policy"], {
                            "allow_scheduled_discovery": True,
                            "require_user_review": True,
                            "external_submission_enabled": False,
                        })
                        self.assertEqual(value["limits"], {
                            "hourly": None, "daily": daily_limit, "company": None,
                        })
                        self.assertEqual(search["criteria"]["scheduler"], {
                            "enabled": True, "interval_seconds": 300,
                        })
                        return value

                    created_search = read_search()
                    created_config = assert_configuration(
                        created_search, mode="USER_REQUESTED_REVIEWED_DRAFTS", daily_limit=7,
                    )
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    card = page.locator(".document").filter(has_text=search_name)
                    card.get_by_role("button", name="Edit search", exact=True).click()
                    expect(page.get_by_label("Campaign document policy", exact=True)).to_have_value(
                        "USER_REQUESTED_REVIEWED_DRAFTS",
                    )
                    expect(page.get_by_label("Allow scheduled discovery for this campaign", exact=True)).to_be_checked()
                    expect(page.get_by_label("Campaign daily limit", exact=True)).to_have_value("7")
                    page.get_by_label("Campaign document policy", exact=True).select_option(
                        "APPROVED_PROFILE_ONLY",
                    )
                    page.get_by_label("Campaign daily limit", exact=True).fill("9")
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "PUT") as edited:
                        page.get_by_role("button", name="Update search", exact=True).click()
                    self.assertEqual(edited.value.status, 200, edited.value.text())
                    self.assertIn("campaign_configuration", edited.value.request.post_data_json)

                    edited_search = read_search()
                    edited_config = assert_configuration(
                        edited_search, mode="APPROVED_PROFILE_ONLY", daily_limit=9,
                    )
                    self.assertNotEqual(
                        edited_config["configuration_version"],
                        created_config["configuration_version"],
                    )

                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("button", name="Sources", exact=True).click()
                    card = page.locator(".document").filter(has_text=search_name)
                    card.get_by_role("button", name="Edit search", exact=True).click()
                    expect(page.get_by_label("Campaign document policy", exact=True)).to_have_value(
                        "APPROVED_PROFILE_ONLY",
                    )
                    expect(page.get_by_label("Allow scheduled discovery for this campaign", exact=True)).to_be_checked()
                    expect(page.get_by_label("Campaign daily limit", exact=True)).to_have_value("9")
                    reloaded_search = read_search()
                    self.assertEqual(configuration(reloaded_search), edited_config)
                    page.get_by_role("button", name="Cancel editing", exact=True).click()

                    card = page.locator(".document").filter(has_text=search_name)
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "PUT") as paused:
                        card.get_by_role("button", name="Pause search", exact=True).click()
                    self.assertEqual(paused.value.status, 200, paused.value.text())
                    paused_search = read_search()
                    self.assertFalse(paused_search["enabled"])
                    self.assertEqual(configuration(paused_search), edited_config)

                    due_at = datetime(2030, 1, 1, tzinfo=timezone.utc)
                    self.assertEqual(schedule_due_search_profiles(store, due_at)["scheduled"], [])
                    with store.engine.connect() as connection:
                        self.assertEqual(connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == "DISCOVER",
                        )).all(), [])

                    card = page.locator(".document").filter(has_text=search_name)
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == "/search-profiles"
                            and response.request.method == "PUT") as resumed:
                        card.get_by_role("button", name="Resume search", exact=True).click()
                    self.assertEqual(resumed.value.status, 200, resumed.value.text())
                    resumed_search = read_search()
                    self.assertTrue(resumed_search["enabled"])
                    self.assertEqual(configuration(resumed_search), edited_config)

                    card = page.locator(".document").filter(has_text=search_name)
                    with page.expect_response(
                            lambda response: urlsplit(response.url).path == f"/sources/{source_id}/collect"
                            and response.request.method == "POST") as collected:
                        card.get_by_role(
                            "button", name=f"Collect {search_name} from campaign-config-browser-source",
                            exact=True,
                        ).click()
                    self.assertEqual(collected.value.status, 202, collected.value.text())
                    manual_operation_id = collected.value.json()["operation_id"]
                    with store.engine.connect() as connection:
                        manual = connection.execute(select(m.operations).where(
                            m.operations.c.id == manual_operation_id,
                        )).mappings().one()
                    self.assertEqual(manual["state"], "QUEUED")
                    self.assertEqual(manual["kind"], "DISCOVER")
                    self.assertEqual(
                        manual["params"]["campaign_snapshot"]["criteria"]
                        ["campaign_configuration"]["configuration_version"],
                        edited_config["configuration_version"],
                    )
                    finished_at = datetime.now(timezone.utc).isoformat()
                    with store.engine.begin() as connection:
                        connection.execute(update(m.operations).where(
                            m.operations.c.id == manual_operation_id,
                        ).values(state="COMPLETED", error=None, attempt_count=1,
                                 last_attempt_at=finished_at, updated_at=finished_at))
                    expect(page.get_by_text("Collection completed successfully.", exact=True)).to_be_visible()

                    scheduled = schedule_due_search_profiles(store, due_at)
                    self.assertEqual(len(scheduled["scheduled"]), 1, scheduled)
                    self.assertEqual(scheduled["scheduled"][0]["source_id"], source_id)
                    with store.engine.connect() as connection:
                        operation = connection.execute(select(m.operations).where(
                            m.operations.c.id == scheduled["scheduled"][0]["operation_id"],
                        )).mappings().one()
                    self.assertEqual(operation["state"], "QUEUED")
                    self.assertEqual(operation["kind"], "DISCOVER")
                    snapshot = operation["params"]["campaign_snapshot"]
                    self.assertEqual(set(snapshot), {
                        "id", "name", "criteria", "source_ids", "updated_at",
                    })
                    self.assertEqual(snapshot, {
                        key: resumed_search[key]
                        for key in ("id", "name", "criteria", "source_ids", "updated_at")
                    })
                    self.assertEqual(
                        snapshot["criteria"]["campaign_configuration"]["configuration_version"],
                        edited_config["configuration_version"],
                    )
                    self.assertEqual(store.count("canonical_jobs"), 0)
                    self.assertEqual(store.count("job_postings"), 0)

                    self.assertEqual(external_requests, [])
                    self.assertFalse(any(
                        method == "POST" and (
                            (path.endswith("/collect") and path != f"/sources/{source_id}/collect")
                            or path == "/discovery"
                            or path == "/applications" or "submit" in path.casefold()
                            or "apply" in path.casefold()
                        )
                        for method, path in observed_requests
                    ), observed_requests)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    server.force_exit = True
                    thread.join(timeout=5)
                sock.close()
                store.engine.dispose()

            self.assertFalse(thread.is_alive(), "Isolated campaign-configuration API did not stop")

    def test_campaign_preparation_policy_selection_versions_request(self):
        profile_id = "campaign-prep-profile"
        search_id = "campaign-prep"
        with tempfile.TemporaryDirectory(prefix="mjobs-campaign-prep-browser-") as directory, \
                fixture_server() as mock_origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile({**PROFILE, "id": profile_id, "name": "Campaign Prep Fixture",
                                    "email": "campaign-prep@example.test"})
                discover(store, mock_origin, profile_id)
                save_search_profile(store, {
                    "id": search_id, "profile_id": profile_id,
                    "name": "Reviewed systems campaign", "enabled": True,
                    "include_titles": ["Systems Engineer"], "source_ids": [],
                    "campaign_configuration": {
                        "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                        "automation_policy": {"allow_scheduled_discovery": True},
                        "limits": {"daily": 7, "company": 2},
                    },
                })
                version = get_search_profile(
                    store, search_id,
                )["criteria"]["campaign_configuration"]["configuration_version"]
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    create_app(store, mock_origin, root,
                               "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                    log_level="error", timeout_graceful_shutdown=3,
                ))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                try:
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated campaign-preparation API did not start")
                        time.sleep(0.02)

                    external_requests = []
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context(viewport={"width": 1280, "height": 900})

                        def local_only(route):
                            request = route.request
                            parts = urlsplit(request.url)
                            if (parts.scheme in ("http", "https")
                                    and parts.netloc != urlsplit(origin).netloc):
                                external_requests.append(request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate(f"localStorage.setItem('mjobs-profile', {profile_id!r})")
                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label(
                            "Active profile", exact=True)).to_have_value(profile_id)
                        page.get_by_role(
                            "navigation", name="Main navigation",
                        ).get_by_role("button", name="Jobs", exact=False).click()
                        page.locator(".job-ledger-row").first.wait_for()
                        if page.get_by_role(
                                "button", name="Collapse setup", exact=True).is_visible():
                            page.get_by_role(
                                "button", name="Collapse setup", exact=True).click()
                        page.locator(".job-ledger-row").first.click()
                        selector = page.get_by_label(
                            "Campaign policy for document preparation", exact=True)
                        expect(selector).to_be_visible()
                        expect(selector).to_have_value("")
                        self.assertIn(
                            "Reviewed systems campaign: Create drafts only on request, with review",
                            selector.locator("option").all_inner_texts(),
                        )
                        selector.select_option(search_id)
                        expect(selector).to_have_value(search_id)
                        with page.expect_response(
                                lambda response: urlsplit(response.url).path == "/applications"
                                and response.request.method == "POST") as prepared:
                            page.get_by_role(
                                "button", name="Prepare Application", exact=True).click()
                        self.assertEqual(prepared.value.status, 202, prepared.value.text())
                        payload = prepared.value.request.post_data_json
                        self.assertEqual(payload["campaign_id"], search_id)
                        self.assertEqual(payload["campaign_configuration_version"], version)
                        operation_id = prepared.value.json()["operation_id"]
                        self.assertEqual(external_requests, [])
                        context.close()
                        browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    if thread.is_alive():
                        server.force_exit = True
                        thread.join(timeout=5)
                    sock.close()
                with store.engine.connect() as connection:
                    params = connection.execute(select(m.operations.c.params).where(
                        m.operations.c.id == operation_id,
                    )).scalar_one()
                self.assertEqual(params["campaign_id"], search_id)
                self.assertEqual(params["campaign_configuration_version"], version)
                self.assertFalse(
                    thread.is_alive(), "Isolated campaign-preparation API did not stop")
            finally:
                store.engine.dispose()
