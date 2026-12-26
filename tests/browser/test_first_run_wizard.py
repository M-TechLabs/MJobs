"""Connected, local-fixture acceptance for the first-run search workflow."""
import asyncio
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

from httpx import MockTransport, Response
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_e2e import wait_for_fixture_collection_ui_idle, wait_for_ui_action_idle
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.sources.collect import collect_source
from services.discovery.matching import recalculate
from tests.browser.test_profile_import import dispatch_queued_resume_extractions, resume_pdf
from workers.tasks import execute_operation
from tests.browser.jobs_ui import expand_job_setup, open_job_tools

ROOT = Path(__file__).resolve().parents[2]


def tab_to(page, target, *, max_tabs=100):
    """Reach a control using browser Tab navigation, never a mouse click."""
    for _ in range(max_tabs):
        page.keyboard.press("Tab")
        if target.evaluate("element => element === document.activeElement"):
            return
    active = page.locator("body").evaluate("element => ({tag: document.activeElement.tagName, "
                                           "id: document.activeElement.id, "
                                           "text: document.activeElement.innerText})")
    target_state = target.evaluate("element => ({tag: element.tagName, id: element.id, "
                                   "disabled: element.disabled, value: element.value, "
                                   "options: element.options ? Array.from(element.options, "
                                   "option => option.value) : null})")
    raise AssertionError(f"Control was not reachable with Tab: {target}; target={target_state}; "
                         f"active={active}")


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class FirstRunWizardBrowserTests(unittest.TestCase):
    def test_wizard_runs_profile_scoped_saved_search_and_reads_back_history(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-first-run-wizard-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'wizard.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            with fixture_server() as source_origin:
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                app = create_app(store, source_origin, root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                readback_gate = {"profile_id": None, "route": None, "continued": False, "holding": False}
                refresh_requests = []
                refresh_lock = threading.Lock()
                release_profile_refresh = threading.Event()

                @app.get("/__fixture__/profile-refresh-pending")
                async def profile_refresh_pending():
                    with refresh_lock:
                        return {"count": len(refresh_requests)}

                @app.middleware("http")
                async def delay_profile_refresh(request, call_next):
                    if request.method == "GET" and request.url.path == "/applications":
                        if readback_gate["holding"]:
                            with refresh_lock:
                                refresh_requests.append(str(request.url))
                            if not await asyncio.to_thread(release_profile_refresh.wait, 30):
                                raise RuntimeError("Timed out waiting to release profile refresh")
                        await asyncio.sleep(0.75)
                    if request.method == "GET" and request.url.path == "/jobs":
                        with collection_refresh_lock:
                            should_delay = (
                                collection_refresh_state["delayed"]
                                < collection_refresh_state["scheduled"]
                            )
                            if should_delay:
                                collection_refresh_state["delayed"] += 1
                        if should_delay:
                            await asyncio.sleep(0.4)
                    return await call_next(request)

                server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                server_thread = threading.Thread(target=server.run,
                                                 kwargs={"sockets": [sock]}, daemon=True)
                external_requests = []
                application_requests = []
                collect_bodies = []
                discovery_bodies = []
                worker_results = []
                discovery_worker_results = []
                scored_candidates = []
                source_requests = []
                page_errors = []
                collection_refresh_state = {"scheduled": 0, "delayed": 0}
                collection_refresh_lock = threading.Lock()

                synthetic_job = {
                    "id": 82021,
                    "title": "Python Engineer",
                    "location": {"name": "Remote - United States"},
                    "content": "<p>Full-time role. Build and support Python services.</p>",
                    "updated_at": "2026-10-01T12:00:00Z",
                    "absolute_url": "https://job-boards.greenhouse.io/fixture/jobs/82021",
                }

                def synthetic_greenhouse_transport(request):
                    source_requests.append(request.url.path)
                    if request.url.path.endswith("/jobs"):
                        return Response(200, json={"jobs": [synthetic_job, {
                            **synthetic_job, "id": 82022, "title": "Accountant",
                            "content": "<p>Prepare synthetic finance statements.</p>",
                            "absolute_url": "https://job-boards.greenhouse.io/fixture/jobs/82022",
                        }, {
                            **synthetic_job, "id": 82023,
                            "location": {"name": "Onsite - Austin, TX"},
                            "absolute_url": "https://job-boards.greenhouse.io/fixture/jobs/82023",
                        }], "meta": {"total": 3}})
                    return Response(200, json={"name": "Synthetic Greenhouse Employer"})

                def collect_with_synthetic_provider(current_store, current_source_id,
                                                    current_profile_id, **kwargs):
                    return collect_source(
                        current_store, current_source_id, current_profile_id,
                        transport=MockTransport(synthetic_greenhouse_transport), **kwargs)
                try:
                    server_thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not server_thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated first-run API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context()

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.netloc != urlsplit(origin).netloc:
                                external_requests.append(request.url)
                                route.abort()
                            elif parsed.path.lower().endswith(("/submit", "/mock-run", "/apply")):
                                application_requests.append((request.method, request.url))
                                route.abort()
                            else:
                                route.continue_()

                        def save_profile_with_readback_gate(route):
                            if route.request.method != "PUT" or readback_gate["profile_id"]:
                                route.fallback()
                                return
                            profile_id = route.request.post_data_json["id"]
                            response = route.fetch()
                            if response.status == 200:
                                readback_gate["profile_id"] = profile_id
                            route.fulfill(response=response)

                        def delay_profile_readback_route(route):
                            if (route.request.method == "GET" and readback_gate["profile_id"]
                                    and urlsplit(route.request.url).path ==
                                    "/profiles/" + readback_gate["profile_id"]
                                    and readback_gate["route"] is None):
                                readback_gate["route"] = route
                            else:
                                route.fallback()

                        def run_fixture_collection(route):
                            request = route.request
                            collect_bodies.append(request.post_data_json)
                            response = route.fetch()
                            if response.status == 202:
                                operation_id = response.json()["operation_id"]
                                with patch.dict(os.environ, {
                                    "MJOBS_DATABASE_URL": store.url,
                                    "MJOBS_MOCK_ORIGIN": source_origin,
                                    "MJOBS_OUTPUT_DIR": str(root),
                                    "MJOBS_OPERATION_MODE": "FIXTURE",
                                }):
                                    with patch("workers.tasks.collect_source",
                                               side_effect=collect_with_synthetic_provider), patch(
                                                   "workers.tasks.recalculate", wraps=recalculate) as scoring:
                                        worker_results.append(execute_operation(operation_id))
                                        scored_candidates.extend(call.kwargs.get("candidate_job_ids")
                                                                 for call in scoring.call_args_list)
                            route.fulfill(response=response)

                        def run_fixture_discovery(route):
                            discovery_bodies.append(route.request.post_data_json)
                            response = route.fetch()
                            if response.status == 202:
                                with collection_refresh_lock:
                                    collection_refresh_state["scheduled"] += 1
                                operation_id = response.json()["operation_id"]

                                def synthetic_discovery(*args, **kwargs):
                                    if kwargs.get("capture_only"):
                                        return {"postings_captured": 0, "job_ids": []}
                                    return []

                                with patch.dict(os.environ, {
                                    "MJOBS_DATABASE_URL": store.url,
                                    "MJOBS_MOCK_ORIGIN": source_origin,
                                    "MJOBS_OUTPUT_DIR": str(root),
                                    "MJOBS_OPERATION_MODE": "FIXTURE",
                                }), patch("workers.tasks.discover", side_effect=synthetic_discovery):
                                    discovery_worker_results.append(execute_operation(operation_id))
                            route.fulfill(response=response)

                        context.route("**/*", local_only)
                        context.route(origin + "/profiles", save_profile_with_readback_gate)
                        context.route(origin + "/profiles/*", delay_profile_readback_route)
                        context.route(origin + "/sources/**/collect", run_fixture_collection)
                        context.route(origin + "/discovery", run_fixture_discovery)
                        page = context.new_page()
                        page.expose_function("fixtureReadbackRoutePending", lambda: readback_gate["route"] is not None)
                        application_readbacks = []
                        page.on("response", lambda response: application_readbacks.append(response.url)
                                if response.request.method == "GET" and response.status == 200
                                and urlsplit(response.url).path == "/applications" else None)
                        page.expose_function("fixtureApplicationsReadbackCount", lambda: len(application_readbacks))
                        page.set_default_timeout(12000)
                        document_requests = []
                        page.on("request", lambda request: document_requests.append(request.url)
                                if request.is_navigation_request() else None)
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        health = page.request.get(origin + "/health")
                        self.assertEqual(health.status, 200, health.text())
                        self.assertEqual(health.json()["status"], "ok")
                        self.assertEqual(health.json()["operation_mode"], "FIXTURE")
                        self.assertFalse(health.json()["external_submission_enabled"])
                        expect(page.locator("main")).to_be_visible()
                        expect(page.get_by_role("heading", level=1)).to_be_visible()
                        wizard = page.get_by_role("region", name="First-run setup")
                        expect(wizard).to_be_visible()
                        expand_job_setup(page)
                        expect(wizard.get_by_role("listitem")).to_have_count(10)
                        expect(wizard).to_contain_text("External submission stays off")
                        # Tab through the real browser's focus order into the
                        # wizard, then activate its action without a pointer.
                        set_up_later = wizard.get_by_role("button", name="Set up later", exact=True)
                        tab_to(page, set_up_later)
                        page.keyboard.press("Tab")
                        open_profile = wizard.get_by_role("button", name="Open profile", exact=True)
                        expect(open_profile).to_be_focused()
                        self.assertTrue(open_profile.evaluate("element => element.matches(':focus-visible')"))
                        self.assertGreater(float(open_profile.evaluate(
                            "element => parseFloat(getComputedStyle(element).outlineWidth)")), 0)
                        document_request_count = len(document_requests)
                        page.keyboard.press("Enter")
                        expect(page.get_by_role("button", name="Profile", exact=True)).to_have_attribute(
                            "aria-current", "page")
                        self.assertEqual(len(document_requests), document_request_count,
                                         "Enter on a wizard action must not submit or navigate the page")
                        page.get_by_label("Full name", exact=True).fill("Example Applicant")
                        page.get_by_label("Email", exact=True).fill("imported@example.invalid")
                        page.get_by_role("group", name="Work arrangements", exact=True).get_by_label("Remote", exact=True).check()
                        # Drain the initial empty-profile refresh before arming the
                        # first save, so its requests cannot satisfy the gate.
                        page.wait_for_function("async () => await window.fixtureApplicationsReadbackCount() >= 1")
                        try:
                            # Pause the first save's profile GET after its successful
                            # PUT, then hold both refreshes it can trigger: action()
                            # and the profile-change effect. The form can still mount.
                            with page.expect_request(lambda request:
                                    request.method == "GET" and readback_gate["profile_id"] is not None
                                    and request.url == origin + "/profiles/" + readback_gate["profile_id"]) as readback:
                                with page.expect_response(lambda response:
                                        response.request.method == "PUT"
                                        and response.url == origin + "/profiles") as saved_profile:
                                    page.get_by_role("button", name="Save profile", exact=True).click()
                            self.assertEqual(saved_profile.value.status, 200, saved_profile.value.text())
                            page.wait_for_function("async () => await window.fixtureReadbackRoutePending()")
                            readback_gate["holding"] = True
                            with page.expect_response(lambda response: response.request == readback.value) as readback_response:
                                readback_gate["route"].continue_()
                                readback_gate["continued"] = True
                            profile_id = readback_gate["profile_id"]
                            self.assertTrue(profile_id)
                            self.assertEqual(readback_response.value.status, 200, readback_response.value.text())
                            self.assertEqual(readback_response.value.json()["id"], profile_id)
                            expect(page.get_by_role("status").filter(has_text="Profile saved")).to_be_visible()
                            self.assertEqual(page.get_by_label("Active profile", exact=True).input_value(), profile_id)
                            self.assertEqual(store.profile(profile_id)["facts"], [])
                            page.wait_for_function("async () => (await (await fetch('/__fixture__/profile-refresh-pending')).json()).count >= 2")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            save_search = page.get_by_role("button", name="Save search", exact=True)
                            expect(save_search).to_be_disabled()
                        finally:
                            readback_gate["holding"] = False
                            release_profile_refresh.set()
                            if readback_gate["route"] is not None and not readback_gate["continued"]:
                                readback_gate["route"].continue_()
                        expect(page.get_by_role("status").filter(has_text="Profile saved")).to_be_visible()
                        self.assertEqual(page.get_by_label("Active profile", exact=True).input_value(), profile_id)
                        self.assertEqual(store.profile(profile_id)["facts"], [])
                        wait_for_ui_action_idle(page, "Save search")
                        page.get_by_label("Search name", exact=True).fill("Busy state readiness probe")
                        page.get_by_label("Include titles", exact=True).fill("Synthetic Engineer")
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and response.url == origin + "/search-profiles") as readiness_search:
                            save_search.click()
                        self.assertEqual(readiness_search.value.status, 200,
                                         readiness_search.value.text())
                        expect(page.get_by_role("status").filter(
                            has_text="Search saved. Its schedule is off")).to_be_visible()

                        def collect_saved_search(name):
                            page.get_by_role("navigation").get_by_role(
                                "button", name="Jobs", exact=False).click()
                            search = next(row for row in page.request.get(
                                origin + "/search-profiles?profile_id=" + profile_id
                            ).json()["search_profiles"] if row["name"] == name)
                            search_filter = page.get_by_label("Saved search profile", exact=True).last
                            search_filter.select_option(search["id"])
                            expect(search_filter).to_have_value(search["id"])
                            page.get_by_role("button", name="Sources", exact=True).click()
                            with page.expect_response(lambda response:
                                    response.request.method == "POST"
                                    and response.url == origin + "/discovery") as discovery:
                                page.get_by_role(
                                    "button", name="Collect local fixture jobs", exact=True
                                ).click()
                            self.assertEqual(discovery.value.status, 202, discovery.value.text())
                            operation_id = discovery.value.json()["operation_id"]
                            operation = page.request.get(
                                origin + "/operations/" + operation_id).json()
                            self.assertEqual(operation["state"], "COMPLETED", operation)
                            started = time.monotonic()
                            wait_for_fixture_collection_ui_idle(page)
                            self.assertGreaterEqual(time.monotonic() - started, 0.3)
                            expect(page.get_by_role("navigation").get_by_role(
                                "button", name="Jobs", exact=False)).to_have_attribute(
                                "aria-current", "page")
                            with collection_refresh_lock:
                                self.assertEqual(collection_refresh_state["delayed"],
                                                 collection_refresh_state["scheduled"])
                            return search

                        collect_saved_search("Busy state readiness probe")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        page.get_by_label("Search name", exact=True).fill(
                            "Second delayed refresh collection")
                        page.get_by_label("Include titles", exact=True).fill("Synthetic Analyst")
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and response.url == origin + "/search-profiles") as second_search:
                            page.get_by_role("button", name="Save search", exact=True).click()
                        self.assertEqual(second_search.value.status, 200, second_search.value.text())
                        expect(page.get_by_role("status").filter(
                            has_text="Search saved. Its schedule is off")).to_be_visible()
                        collect_saved_search("Second delayed refresh collection")
                        self.assertEqual(len(discovery_bodies), 2)
                        self.assertEqual(len(discovery_worker_results), 2)

                        expand_job_setup(page)
                        wizard.get_by_role("button", name="Open resume library", exact=True).click()
                        page.get_by_label("Choose a resume (up to 10 MiB)").set_input_files({
                            "name": "synthetic-first-run.pdf",
                            "mimeType": "application/pdf",
                            "buffer": resume_pdf("Supported synthetic Linux servers for a fictional lab."),
                        })
                        page.get_by_label("Resume label", exact=True).fill("Synthetic first-run resume")
                        page.get_by_role("button", name="Store resume", exact=True).click()
                        resume_row = page.locator("[data-resume-version='1']")
                        expect(resume_row).to_be_visible()
                        with dispatch_queued_resume_extractions(store, root, operation_mode="FIXTURE"):
                            resume_row.get_by_role("button", name="Extract and review", exact=True).click()
                            review = page.get_by_role("region", name="Resume extraction review")
                            expect(review).to_be_visible()
                            expect(review.get_by_text(
                                "Supported synthetic Linux servers for a fictional lab.", exact=False
                            )).to_be_visible()
                        expect(review.get_by_label("Add contact email", exact=False)).not_to_be_checked()
                        pending_suggestion = review.locator("label.fact-suggestion").filter(
                            has_text="Supported synthetic Linux servers for a fictional lab.")
                        suggestion_check = pending_suggestion.locator('input[type="checkbox"]')
                        self.assertFalse(suggestion_check.is_checked())
                        suggestion_check.check()
                        review.get_by_role("button", name="Add selected to profile editor", exact=True).click()
                        pending_fact = page.locator("fieldset.fact").filter(
                            has_text="Supported synthetic Linux servers for a fictional lab.")
                        expect(pending_fact).to_contain_text("Pending")
                        expect(pending_fact.get_by_label("I verified this fact")).not_to_be_checked()
                        expect(pending_fact.get_by_label("I approve its use in documents")).not_to_be_checked()
                        expect(page.get_by_role("button", name="Submit application", exact=True)).to_have_count(0)
                        for fact in page.locator("fieldset.fact").all():
                            fact.get_by_label("I verified this fact").check()
                            fact.get_by_label("I approve its use in documents").check()
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and response.url == origin + "/profiles") as profile_saved:
                            page.get_by_role("button", name="Save profile", exact=True).click()
                        self.assertEqual(profile_saved.value.status, 200, profile_saved.value.text())
                        profile_readback = page.request.get(origin + f"/profiles/{profile_id}")
                        self.assertEqual(profile_readback.status, 200, profile_readback.text())
                        imported_facts = profile_readback.json()["facts"]
                        self.assertGreater(len(imported_facts), 0, profile_readback.text())
                        self.assertTrue(all(item["verified"] for item in imported_facts), imported_facts)
                        self.assertTrue(all(item["user_approved"] for item in imported_facts), imported_facts)
                        page.reload(wait_until="domcontentloaded")
                        expand_job_setup(page)
                        wizard = page.get_by_role("region", name="First-run setup")
                        expect(wizard.get_by_role("listitem").nth(2).get_by_text(
                            "Complete", exact=True)).to_be_visible()
                        wizard.get_by_role("button", name="Open profile", exact=True).click()
                        expect(page.get_by_role("button", name="Profile", exact=True)).to_have_attribute("aria-current", "page")
                        expect(wizard.get_by_role("listitem").nth(1).get_by_text("Complete", exact=True)).to_be_visible()
                        wizard.get_by_role("button", name="Open application preferences", exact=True).click()
                        page.get_by_label("Ask me to choose a route for each job", exact=True).check()
                        page.get_by_role("button", name="Save profile", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Profile saved")).to_be_visible()
                        expect(wizard.get_by_role("listitem").nth(4).get_by_text("Complete", exact=True)).to_be_visible()
                        expect(wizard.get_by_role("listitem").nth(5).get_by_text("Complete", exact=True)).to_be_visible()
                        wizard.get_by_role("button", name="Keep AI disabled", exact=True).click()
                        expect(wizard.get_by_role("listitem").nth(6).get_by_text("Complete", exact=True)).to_be_visible()
                        wizard.get_by_role("button", name="Choose sources", exact=True).click()
                        page.get_by_label("Board token", exact=True).fill("fixture")
                        page.get_by_role("button", name="Add board", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Source saved")).to_be_visible()
                        sources_response = page.request.get(origin + "/sources")
                        self.assertEqual(sources_response.status, 200, sources_response.text())
                        source = next(item for item in sources_response.json()["sources"]
                                      if item["tenant"] == "fixture")
                        self.assertTrue(source["enabled"], source)
                        source_id = source["id"]
                        page.reload(wait_until="domcontentloaded")
                        expand_job_setup(page)
                        wizard = page.get_by_role("region", name="First-run setup")
                        expect(wizard.get_by_role("listitem").nth(7).get_by_text("Complete", exact=True)).to_be_visible()
                        wizard.get_by_role("button", name="Open saved searches", exact=True).click()
                        expect(page.get_by_role("button", name="Sources", exact=True)).to_have_attribute("aria-current", "page")
                        expect(page.get_by_role("heading", name="Scheduled search profiles", exact=True)).to_be_visible()
                        page.get_by_label("Search name", exact=True).fill("Remote Python engineer roles")
                        page.get_by_label("Include titles", exact=True).fill("Python Engineer")
                        search_form = page.locator("form").filter(has=page.get_by_label("Search name", exact=True))
                        search_form.locator("label").filter(has_text="Remote preference").locator("select").select_option("REQUIRED")
                        search_form.locator("label").filter(has_text="Source").locator("select").select_option(source_id)
                        page.get_by_role("button", name="Save search", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Search saved")).to_be_visible()
                        search_response = page.request.get(
                            origin + f"/search-profiles?profile_id={profile_id}")
                        self.assertEqual(search_response.status, 200, search_response.text())
                        saved_search = next(item for item in search_response.json()["search_profiles"]
                        if item["name"] == "Remote Python engineer roles")
                        page.reload(wait_until="domcontentloaded")
                        expand_job_setup(page)
                        wizard = page.get_by_role("region", name="First-run setup")
                        expect(wizard.get_by_role("listitem").nth(3).get_by_text("Complete", exact=True)).to_be_visible()
                        automation_step = wizard.get_by_role("listitem").nth(8)
                        automation_step.get_by_role("button", name="Keep manual review only").click()
                        expect(automation_step.get_by_text("Complete", exact=True)).to_be_visible()
                        page.reload(wait_until="domcontentloaded")
                        expand_job_setup(page)
                        wizard = page.get_by_role("region", name="First-run setup")
                        expect(wizard.get_by_role("listitem").nth(8).get_by_text("Complete", exact=True)).to_be_visible()
                        source = wizard.get_by_label("Enabled source for this search", exact=True)
                        search = wizard.get_by_label("First-run saved search profile", exact=True)
                        run_saved_search = wizard.get_by_role("button", name="Run saved search", exact=True)
                        # Traverse the native selects in DOM order. Selecting
                        # the source intentionally clears the prior search, so
                        # move back to choose the compatible search afterward.
                        expect(source).to_be_enabled()
                        expect(search).to_be_enabled()
                        tab_to(page, search)
                        expect(search).to_be_focused()
                        self.assertTrue(search.evaluate("element => element.matches(':focus-visible')"))
                        self.assertGreater(float(search.evaluate(
                            "element => parseFloat(getComputedStyle(element).outlineWidth)")), 0)
                        page.keyboard.press("Home")
                        expect(search).to_have_value("")
                        expect(run_saved_search).to_be_disabled()
                        page.keyboard.press("Tab")
                        expect(source).to_be_focused()
                        self.assertTrue(source.evaluate("element => element.matches(':focus-visible')"))
                        self.assertGreater(float(source.evaluate(
                            "element => parseFloat(getComputedStyle(element).outlineWidth)")), 0)
                        page.keyboard.press("Home")
                        expect(source).to_have_value("")
                        expect(run_saved_search).to_be_disabled()
                        page.keyboard.press("ArrowDown")
                        expect(source).to_have_value(source_id)
                        page.keyboard.press("Shift+Tab")
                        expect(search).to_be_focused()
                        search_values = search.locator("option").evaluate_all(
                            "options => options.map(option => option.value)")
                        search_index = search_values.index(saved_search["id"])
                        self.assertGreater(search_index, 0)
                        for _ in range(search_index):
                            page.keyboard.press("ArrowDown")
                        expect(search).to_have_value(saved_search["id"])
                        self.assertTrue(run_saved_search.is_enabled(), {
                            "source": source.input_value(),
                            "search": search.input_value(),
                            "search_options": search_values,
                            "saved_search": saved_search,
                            "busy_status": page.get_by_role("status").all_inner_texts(),
                        })
                        page.keyboard.press("Tab")
                        expect(source).to_be_focused()
                        page.keyboard.press("Tab")
                        expect(run_saved_search).to_be_focused()
                        self.assertTrue(run_saved_search.evaluate("element => element.matches(':focus-visible')"))
                        self.assertGreater(float(run_saved_search.evaluate(
                            "element => parseFloat(getComputedStyle(element).outlineWidth)")), 0)
                        document_request_count = len(document_requests)
                        with page.expect_response(lambda response:
                                "/collect" in response.url and response.request.method == "POST") as keyboard_collect:
                            page.keyboard.press("Space")
                        self.assertEqual(keyboard_collect.value.status, 202)
                        last_step = wizard.get_by_role("listitem").nth(9)
                        expect(last_step.get_by_text("Complete", exact=True)).to_be_visible(timeout=20000)
                        self.assertEqual(len(document_requests), document_request_count,
                                         "Enter on Run saved search must not submit a form")
                        for step in wizard.get_by_role("listitem").all():
                            expect(step.get_by_text("Complete", exact=True)).to_be_visible()

                        self.assertEqual(len(collect_bodies), 1, collect_bodies)
                        self.assertEqual(collect_bodies[0]["profile_id"], profile_id)
                        self.assertEqual(collect_bodies[0]["search_profile_id"], saved_search["id"])
                        self.assertEqual(len(worker_results), 1)
                        self.assertEqual(worker_results[0]["status"], "COMPLETED", worker_results)
                        history_response = page.request.get(origin + f"/profiles/{profile_id}/search-history?limit=1")
                        self.assertEqual(history_response.status, 200, history_response.text())
                        history = history_response.json()
                        self.assertEqual(history["profile_id"], profile_id)
                        self.assertEqual(history["items"][0]["status"], "COMPLETED")
                        self.assertEqual(history["items"][0]["filters"]["include_titles"], ["Python Engineer"])
                        self.assertEqual(history["items"][0]["filters"]["remote"], "REQUIRED")
                        self.assertEqual(history["items"][0]["filters"]["employment_types"], ["FULL_TIME"])
                        self.assertEqual(history["items"][0]["results"], 3)
                        # Capture retains excluded postings; scoring and reload must
                        # honor the search created through the UI above.
                        from sqlalchemy import select
                        from packages.persistence import models as m
                        with store.engine.connect() as connection:
                            self.assertEqual(len(connection.execute(select(m.postings)).all()), 3)
                            matched_titles = connection.execute(select(m.jobs.c.title).join(
                                m.matches, m.matches.c.job_id == m.jobs.c.id).where(
                                    m.matches.c.profile_id == profile_id)).scalars().all()
                        self.assertEqual(matched_titles, ["Python Engineer"])
                        self.assertEqual(set(source_requests), {
                            "/v1/boards/fixture", "/v1/boards/fixture/jobs",
                        })
                        page.reload(wait_until="domcontentloaded")
                        wizard = page.get_by_role("region", name="First-run setup")
                        page.get_by_role("button", name=re.compile(r"^Jobs")).click()
                        expect(page.locator(".job-card").filter(
                            has_text="Python Engineer").filter(has_text="Remote - United States")).to_be_visible()
                        with page.expect_response(lambda response:
                                "/jobs?" in response.url
                                and f"search_profile_id={saved_search['id']}" in response.url):
                            page.get_by_label("Saved search profile", exact=True).select_option(saved_search["id"])
                        expect(page.locator(".job-card").filter(has_text="Accountant")).to_have_count(0)
                        expect(page.locator(".job-card").filter(has_text="Python Engineer")).to_have_count(1)
                        open_job_tools(page)
                        employers = page.get_by_role("region", name="Saved employer rules", exact=True)
                        employers.get_by_label("Included employers", exact=True).fill("Synthetic Greenhouse Employer")
                        employers.get_by_label("Included employers", exact=True).press("End")
                        employers.get_by_label("Included employers", exact=True).press("Enter")
                        employers.get_by_label("Included employers", exact=True).press_sequentially("Secondary employer")
                        included_names = "Synthetic Greenhouse Employer\nSecondary employer"
                        employers.get_by_label("Excluded employers", exact=True).fill("Staffing")
                        fail_employer_save = {"once": True}

                        def employer_save_outage(route):
                            if (fail_employer_save["once"] and route.request.method == "PUT"
                                    and "company_include" in route.request.post_data_json):
                                fail_employer_save["once"] = False
                                route.fulfill(status=503, content_type="application/json",
                                              body='{"detail":"fixture-employer-save-outage"}')
                            else:
                                route.fallback()

                        context.route(origin + "/search-profiles", employer_save_outage)
                        employers.get_by_role("button", name="Save employer rules", exact=True).click()
                        expect(page.get_by_role("alert").filter(has_text="fixture-employer-save-outage")).to_be_visible()
                        expect(employers.get_by_label("Included employers", exact=True)).to_have_value(included_names)
                        unchanged = page.request.get(origin + f"/search-profiles?profile_id={profile_id}").json()
                        self.assertEqual(next(item for item in unchanged["search_profiles"]
                                              if item["id"] == saved_search["id"])["criteria"]["company_include"], [])
                        employers.get_by_role("button", name="Save employer rules", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Employer rules saved")).to_be_visible()
                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role("button", name=re.compile(r"^Jobs")).click()
                        page.get_by_label("Saved search profile", exact=True).select_option(saved_search["id"])
                        open_job_tools(page)
                        expand_job_setup(page)
                        employers = page.get_by_role("region", name="Saved employer rules", exact=True)
                        expect(employers.get_by_label("Included employers", exact=True)).to_have_value(included_names)
                        expect(employers.get_by_label("Excluded employers", exact=True)).to_have_value("Staffing")
                        expect(page.locator(".job-card").filter(has_text="Python Engineer")).to_have_count(1)

                        def run_next_fixture_search():
                            current_wizard = page.get_by_role("region", name="First-run setup")
                            current_wizard.get_by_label("Enabled source for this search", exact=True).select_option(source_id)
                            current_wizard.get_by_label("First-run saved search profile", exact=True).select_option(saved_search["id"])
                            # Advance only the disposable fixture past its actual
                            # poll interval; production cooldown stays intact.
                            from sqlalchemy import update
                            with store.engine.begin() as connection:
                                interval = connection.execute(select(m.job_sources.c.poll_interval).where(
                                    m.job_sources.c.id == source_id)).scalar_one()
                                connection.execute(update(m.job_sources).where(m.job_sources.c.id == source_id)
                                                   .values(last_attempt=(datetime.now(timezone.utc) - timedelta(seconds=interval + 1)).isoformat()))
                            with page.expect_response(lambda response: "/collect" in response.url and response.request.method == "POST"):
                                current_wizard.get_by_role("button", name="Run saved search", exact=True).click()
                            self.assertEqual(worker_results[-1]["status"], "COMPLETED", worker_results)

                        run_next_fixture_search()
                        self.assertEqual(len(worker_results), 2)
                        self.assertEqual(len(scored_candidates[-1]), 1)
                        admitted = page.request.get(origin + f"/profiles/{profile_id}/search-history?limit=1").json()["items"][0]
                        self.assertEqual(admitted["filters"]["company_include"], ["Synthetic Greenhouse Employer", "Secondary employer"])
                        self.assertEqual(admitted["filters"]["company_exclude"], ["Staffing"])
                        employers.get_by_label("Excluded employers", exact=True).fill("Synthetic Greenhouse Employer")
                        employers.get_by_role("button", name="Save employer rules", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Employer rules saved")).to_be_visible()
                        expect(page.locator(".job-card")).to_have_count(0)
                        run_next_fixture_search()
                        self.assertEqual(len(worker_results), 3)
                        self.assertEqual(scored_candidates[-1], ())
                        latest = page.request.get(origin + f"/profiles/{profile_id}/search-history?limit=1").json()["items"][0]
                        self.assertEqual(latest["filters"]["company_include"], ["Synthetic Greenhouse Employer", "Secondary employer"])
                        self.assertEqual(latest["filters"]["company_exclude"], ["Synthetic Greenhouse Employer"])
                        self.assertEqual(latest["results"], 3)  # Captured rows remain durable.
                        # Clearing rules restores the existing title/remote search;
                        # another profile's employer rules remain private and separate.
                        employers.get_by_label("Included employers", exact=True).fill("")
                        employers.get_by_label("Excluded employers", exact=True).fill("")
                        employers.get_by_role("button", name="Save employer rules", exact=True).click()
                        expect(page.get_by_role("status").filter(has_text="Employer rules saved")).to_be_visible()
                        expect(page.locator(".job-card").filter(has_text="Python Engineer")).to_have_count(1)
                        from tests.integration.test_spine import PROFILE
                        store.save_profile({**PROFILE, "id": "employer-other", "name": "Other employer fixture"})
                        created_other = page.request.put(origin + "/search-profiles", data={
                            "id": "other-employer-search", "profile_id": "employer-other",
                            "name": "Other employers", "company_exclude": ["Other private employer"],
                        })
                        self.assertEqual(created_other.status, 200, created_other.text())
                        page.reload(wait_until="domcontentloaded")
                        expand_job_setup(page)
                        page.get_by_label("Active profile", exact=True).select_option("employer-other")
                        page.get_by_role("button", name=re.compile(r"^Jobs")).click()
                        open_job_tools(page)
                        page.get_by_label("Saved search profile", exact=True).select_option("other-employer-search")
                        expect(page.get_by_label("Excluded employers", exact=True)).to_have_value("Other private employer")
                        page.get_by_label("Active profile", exact=True).select_option(profile_id)
                        page.get_by_label("Saved search profile", exact=True).select_option(saved_search["id"])
                        expect(page.get_by_label("Included employers", exact=True)).to_have_value("")
                        expect(page.get_by_label("Excluded employers", exact=True)).to_have_value("")
                        expect(page.locator(".job-card").filter(has_text="Onsite - Austin, TX")).to_have_count(0)
                        # Preview real worker/adapter output through the actual
                        # selected search. Cheap title filtering precedes the
                        # separate remote eligibility filter: two Python rows.
                        prefilter = page.get_by_role(
                            "region", name="Cheap job title and keyword prefilter", exact=True)
                        for reopened in (False, True):
                            if reopened:
                                page.reload(wait_until="domcontentloaded")
                                expand_job_setup(page)
                                page.get_by_role("button", name=re.compile(r"^Jobs")).click()
                                open_job_tools(page)
                                with page.expect_response(lambda response:
                                        "/jobs?" in response.url
                                        and f"search_profile_id={saved_search['id']}" in response.url):
                                    page.get_by_label("Saved search profile", exact=True).select_option(saved_search["id"])
                            with page.expect_response(lambda response:
                                    response.url.endswith("/cheap-prefilter-preview")
                                    and response.request.method == "POST") as previewed:
                                prefilter.get_by_role("button", name="Preview title and keyword filter",
                                                      exact=True).click()
                            self.assertEqual(previewed.value.status, 200, previewed.value.text())
                            self.assertEqual(previewed.value.json()["stage_counts"],
                                             {"captured": 3, "prefiltered": 2})
                            counts = prefilter.get_by_role("region", name="Prefilter stage counts", exact=True)
                            expect(counts.get_by_text("Captured: 3", exact=True)).to_be_visible()
                            expect(counts.get_by_text("Prefiltered candidates: 2", exact=True)).to_be_visible()
                        wizard = page.get_by_role("region", name="First-run setup")
                        set_up_later = wizard.get_by_role("button", name="Set up later", exact=True)
                        tab_to(page, set_up_later)
                        page.keyboard.press("Enter")
                        resume = page.get_by_role("button", name=re.compile(r"^Resume first-run setup"))
                        expect(resume).to_be_visible()
                        self.assertEqual(page.evaluate(
                            "key => localStorage.getItem(key)",
                            f"mjobs-first-run-wizard-hidden:{profile_id}"), "1")
                        page.reload(wait_until="domcontentloaded")
                        expect(resume).to_be_visible()
                        resume = page.get_by_role("button", name=re.compile(r"^Resume first-run setup"))
                        tab_to(page, resume)
                        expect(resume).to_be_focused()
                        self.assertTrue(resume.evaluate("element => element.matches(':focus-visible')"))
                        self.assertGreater(float(resume.evaluate(
                            "element => parseFloat(getComputedStyle(element).outlineWidth)")), 0)
                        page.keyboard.press("Space")
                        resumed_wizard = page.get_by_role("region", name="First-run setup")
                        expect(resumed_wizard).to_be_visible()
                        self.assertIsNone(page.evaluate(
                            "key => localStorage.getItem(key)",
                            f"mjobs-first-run-wizard-hidden:{profile_id}"))
                        expect(resumed_wizard.get_by_role("listitem").nth(9).get_by_text("Complete", exact=True)).to_be_visible()
                        self.assertEqual(external_requests, [])
                        self.assertEqual(application_requests, [])
                        self.assertEqual(page_errors, [])
                        browser.close()
                finally:
                    server.should_exit = True
                    server_thread.join(timeout=5)
                    store.engine.dispose()
                    self.assertFalse(server_thread.is_alive(), "API server did not stop cleanly")
