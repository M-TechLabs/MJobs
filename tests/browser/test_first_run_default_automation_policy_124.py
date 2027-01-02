"""Fresh-profile composed proof for default local preparation boundaries.

This deliberately stops at FORM_REVIEW_REQUIRED: ordinary document preparation
must not manufacture an inspection receipt or make the rehearsal ready.
"""
from contextlib import ExitStack
import os
from pathlib import Path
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
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.company_discovery.domains import confirm_company_name
from services.discovery.sources.collect import collect_source
from services.discovery.matching import recalculate
from services.documents.history import application_documents
from services.matching.engine import format_match_score
from services.documents.templates import BASE_TEMPLATE
from workers.tasks import execute_operation
from tests.browser.jobs_ui import expand_job_setup

ROOT = Path(__file__).resolve().parents[2]


# Public rehearsal service codes (apps/api/application_rehearsal.py) allowed in failure messages.
REHEARSAL_SERVICE_CODES = frozenset({
    "APPLICATION_NOT_FOUND",
    "APPLICATION_REHEARSAL_FORM_REVIEW_REQUIRED",
    "APPLICATION_REHEARSAL_STALE",
    "APPLICATION_REHEARSAL_FORM_ANALYSIS_INVALID",
    "APPLICATION_REHEARSAL_REQUEST_ID_REUSED",
    "APPLICATION_REHEARSAL_INVALID_REQUEST",
    "APPLICATION_REHEARSAL_INVALID",
    "APPLICATION_REHEARSAL_UNAVAILABLE",
})


def _rehearsal_code(response):
    """Return one allowlisted code or a fixed marker from the same intercepted API response."""
    try:
        detail = response.json().get("detail")
    except Exception:
        return "NO_JSON"
    code = detail.get("code") if isinstance(detail, dict) else None
    if code is None:
        return "NO_DETAIL_CODE"
    return code if code in REHEARSAL_SERVICE_CODES else "UNLISTED"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class FirstRunDefaultAutomationPolicy124Tests(unittest.TestCase):
    def test_fresh_wizard_prepares_and_auto_loads_blocked_local_rehearsal(self):
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-first-run-policy-124-"))
            root = Path(directory)
            output = root / "output"
            store = Store(f"sqlite:///{(root / 'first-run.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")

            synthetic_job = {
                "id": 920124, "title": "Synthetic Python Engineer",
                "location": {"name": "Remote - United States"},
                "content": "<p>Build and maintain Python services.</p>",
                "updated_at": "2026-12-01T12:00:00Z",
                "absolute_url": "https://job-boards.greenhouse.io/fixture/jobs/920124",
            }

            def synthetic_transport(request):
                source_requests.append(request.url.path)
                if request.url.path.endswith("/jobs"):
                    return Response(200, json={"jobs": [synthetic_job], "meta": {"total": 1}})
                return Response(200, json={"name": "Synthetic Fixture Employer"})

            def controlled_collect(current_store, source_id, profile_id, **kwargs):
                return collect_source(
                    current_store, source_id, profile_id,
                    transport=MockTransport(synthetic_transport), **kwargs)

            with fixture_server() as fixture_origin:
                sock = bound_browser_socket()
                cleanup.callback(sock.close)
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                app = create_app(store, fixture_origin, output,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
                server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                cleanup.callback(lambda: (setattr(server, "should_exit", True),
                                          thread.join(timeout=10) if thread.is_alive() else None))
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated first-run policy API did not start")
                    time.sleep(0.02)

                external_requests = []
                forbidden_requests = []
                match_operations = []
                collection_operations = []
                prepare_operations = []
                source_requests = []
                with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    browser_cleanup.callback(browser.close)
                    context = browser.new_context()
                    browser_cleanup.callback(context.close)

                    def local_only(route):
                        request = route.request
                        if urlsplit(request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(request.url)
                            route.abort()
                            return
                        path = urlsplit(request.url).path.lower()
                        if request.method == "POST" and (
                                "form-reviews" in path or path.endswith(("/submit", "/mock-run", "/apply"))):
                            forbidden_requests.append((request.method, path))
                            route.abort()
                            return
                        route.continue_()

                    def run_collection(route):
                        response = route.fetch()
                        if response.status == 202:
                            operation_id = response.json()["operation_id"]
                            collection_operations.append(operation_id)
                            with patch.dict(os.environ, {
                                "MJOBS_DATABASE_URL": store.url,
                                "MJOBS_MOCK_ORIGIN": fixture_origin,
                                "MJOBS_OUTPUT_DIR": str(output),
                                "MJOBS_OPERATION_MODE": "FIXTURE",
                            }), patch("workers.tasks.collect_source",
                                      side_effect=controlled_collect), patch(
                                          "workers.tasks.recalculate", wraps=recalculate):
                                self.assertEqual(execute_operation(operation_id)["status"], "COMPLETED")
                        route.fulfill(response=response)

                    def run_profile_match(route):
                        request = route.request
                        self.assertEqual(request.method, "POST")
                        self.assertEqual(urlsplit(request.url).path, "/matches")
                        request_body = request.post_data_json
                        requested_profile_id = request_body["profile_id"]
                        self.assertTrue(requested_profile_id)
                        self.assertTrue(request_body["request_id"])
                        response = route.fetch()
                        self.assertEqual(response.status, 202, response.text())
                        operation_id = response.json()["operation_id"]
                        with patch.dict(os.environ, {
                            "MJOBS_DATABASE_URL": store.url,
                            "MJOBS_MOCK_ORIGIN": fixture_origin,
                            "MJOBS_OUTPUT_DIR": str(output),
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                        }):
                            execution = execute_operation(operation_id)
                        self.assertEqual(execution["status"], "COMPLETED", execution)
                        operation_response = page.request.get(
                            origin + f"/operations/{operation_id}")
                        self.assertEqual(operation_response.status, 200,
                                         operation_response.text())
                        operation = operation_response.json()
                        self.assertEqual(operation["id"], operation_id)
                        self.assertEqual(operation["kind"], "DISCOVER")
                        self.assertEqual(operation["entity_id"], requested_profile_id)
                        self.assertTrue(operation["params"]["rescore_only"])
                        self.assertEqual(operation["params"]["request_id"],
                                         request_body["request_id"])
                        self.assertEqual(operation["state"], "COMPLETED")
                        match_operations.append({
                            "profile_id": requested_profile_id,
                            "profile_version": operation["params"]["profile_version"],
                            "operation_id": operation_id,
                            "state": operation["state"],
                        })
                        route.fulfill(response=response)

                    def run_prepare(route):
                        response = route.fetch()
                        if response.status == 202:
                            operation_id = response.json()["operation_id"]
                            prepare_operations.append(operation_id)
                            with patch.dict(os.environ, {
                                "MJOBS_DATABASE_URL": store.url,
                                "MJOBS_MOCK_ORIGIN": fixture_origin,
                                "MJOBS_OUTPUT_DIR": str(output),
                                "MJOBS_OPERATION_MODE": "FIXTURE",
                            }):
                                self.assertEqual(execute_operation(operation_id)["status"], "COMPLETED")
                        route.fulfill(response=response)

                    context.route("**/*", local_only)
                    context.route(origin + "/matches", run_profile_match)
                    context.route(origin + "/sources/*/collect", run_collection)
                    context.route(origin + "/applications", run_prepare)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.goto(origin, wait_until="domcontentloaded")
                    health = page.request.get(origin + "/health")
                    self.assertEqual(health.status, 200, health.text())
                    self.assertEqual(health.json()["operation_mode"], "FIXTURE")
                    self.assertFalse(health.json()["external_submission_enabled"])

                    wizard = page.get_by_role("region", name="First-run setup")
                    expect(wizard).to_be_visible()
                    expand_job_setup(page)
                    wizard.get_by_role("button", name="Open profile", exact=True).click()
                    page.get_by_label("Full name", exact=True).fill("Synthetic Applicant")
                    page.get_by_label("Email", exact=True).fill("applicant@example.invalid")
                    page.get_by_role("button", name="Add fact", exact=True).click()
                    fact = page.locator("fieldset.fact").last
                    fact.get_by_label("Fact text", exact=True).fill("Built Python services")
                    fact.get_by_label("Evidence / source", exact=True).fill("User-provided synthetic evidence")
                    fact.get_by_label("Confidence (0–100)", exact=True).fill("95")
                    fact.get_by_label("I verified this fact", exact=True).check()
                    fact.get_by_label("I approve its use in documents", exact=True).check()
                    with page.expect_response(lambda response:
                            response.url == origin + "/profiles" and
                            response.request.method == "PUT") as profile_save:
                        page.get_by_role("button", name="Save profile", exact=True).click()
                    self.assertEqual(profile_save.value.status, 200, profile_save.value.text())
                    saved_profile = profile_save.value.json()
                    profile_id = saved_profile["id"]
                    profile_version = saved_profile["version"]
                    self.assertTrue(profile_id)
                    self.assertIsInstance(profile_version, str)
                    self.assertTrue(profile_version)
                    expect(page.get_by_role("status").filter(has_text="Profile saved")).to_be_visible()
                    self.assertEqual(len(match_operations), 1, match_operations)
                    self.assertEqual(match_operations[0]["profile_id"], profile_id)
                    self.assertEqual(match_operations[0]["profile_version"], profile_version)
                    self.assertEqual(match_operations[0]["state"], "COMPLETED")
                    active_profile = page.get_by_label("Active profile", exact=True)
                    expect(active_profile).to_have_value(profile_id)
                    self.assertEqual(active_profile.input_value(), profile_id)
                    profile_readback = page.request.get(origin + f"/profiles/{profile_id}")
                    self.assertEqual(profile_readback.status, 200, profile_readback.text())
                    self.assertEqual(profile_readback.json()["id"], profile_id)
                    self.assertEqual(profile_readback.json()["version"], profile_version)
                    self.assertIs(
                        profile_readback.json()["preferences"]["company_discovery"][
                            "company_discovery_enabled"], True,
                        "First-run default must persist Discovery ON before source opt-in",
                    )
                    self.assertIs(profile_readback.json()["preferences"]["form_preparation_enabled"], True)

                    expand_job_setup(page)
                    wizard.get_by_role("button", name="Choose sources", exact=True).click()
                    page.get_by_label("Board token", exact=True).fill("fixture")
                    page.get_by_role("button", name="Add board", exact=True).click()
                    expect(page.get_by_role("status").filter(has_text="Source saved")).to_be_visible()
                    navigate_to_tab(page, "Sources")
                    source = next(item for item in page.request.get(origin + "/sources").json()["sources"]
                                  if item["tenant"] == "fixture")
                    self.assertTrue(source["enabled"], source)
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and
                            urlsplit(response.url).path == f"/sources/{source['id']}/collect") as collected:
                        page.get_by_role("button", name="Collect now", exact=True).click()
                    self.assertEqual(collected.value.status, 202, collected.value.text())
                    self.assertEqual(len(collection_operations), 1)
                    operation = page.request.get(
                        origin + f"/operations/{collection_operations[0]}").json()
                    self.assertEqual(operation["state"], "COMPLETED", operation)
                    scored_job = next(item for item in store.jobs(profile_id)
                                      if item["title"] == synthetic_job["title"])
                    # store.jobs() rows carry the active-version score as match_score; there is no
                    # nested "match" key on the listing row. The bounded message avoids raw values.
                    self.assertIsNotNone(scored_job.get("match_score"), "DURABLE_MATCH_SCORE_MISSING")
                    self.assertTrue(scored_job["id"], "DURABLE_JOB_ID_MISSING")
                    self.assertEqual(scored_job["attributes"]["source_id"], source["id"], "JOB_SOURCE_MISMATCH")
                    score = scored_job["match_score"]
                    self.assertIn(type(score), (int, float), "DURABLE_MATCH_SCORE_TYPE")
                    self.assertTrue(0 <= score <= 100, "DURABLE_MATCH_SCORE_RANGE")
                    persisted_scored_job = store.job(scored_job["id"], profile_id)
                    self.assertEqual(len(persisted_scored_job["routes"]), 1, "DURABLE_ROUTE_COUNT")
                    persisted_route = persisted_scored_job["routes"][0]
                    self.assertEqual(persisted_route["job_id"], scored_job["id"], "ROUTE_JOB_MISMATCH")
                    self.assertEqual(persisted_route["provider"], "greenhouse", "ROUTE_PROVIDER_MISMATCH")
                    self.assertEqual(persisted_route["tenant"], "fixture", "ROUTE_TENANT_MISMATCH")
                    self.assertEqual(persisted_route["url"], "https://job-boards.greenhouse.io/fixture/jobs/920124", "ROUTE_URL_MISMATCH")
                    self.assertEqual(persisted_scored_job["application_url"], "https://job-boards.greenhouse.io/fixture/jobs/920124", "APPLICATION_URL_MISMATCH")
                    persisted_match = persisted_scored_job["match"]
                    self.assertIsNotNone(persisted_match, "DURABLE_MATCH_MISSING")
                    self.assertEqual(persisted_match["job_id"], scored_job["id"], "MATCH_JOB_MISMATCH")
                    self.assertEqual(persisted_match["profile_id"], profile_id, "MATCH_PROFILE_MISMATCH")
                    self.assertEqual(persisted_match["profile_version"], profile_version, "MATCH_VERSION_MISMATCH")
                    self.assertEqual(persisted_match["score"], score, "MATCH_SCORE_MISMATCH")
                    self.assertTrue(source_requests, "Controlled source transport must be exercised")
                    confirm_company_name(
                        store, scored_job["company_id"], scored_job["company"],
                        profile_id=profile_id, job_id=scored_job["id"],
                    )

                    navigate_to_tab(page, "Jobs")
                    card = page.locator(".job-grid .job-list .job-card").filter(
                        has_text="Synthetic Python Engineer")
                    expect(card).to_be_visible()
                    expected_score = format_match_score(score)
                    expect(card.locator(".job-ledger-grade .score")).to_contain_text(expected_score)
                    self.assertNotIn("Unscored", card.inner_text())
                    card.click()
                    tailoring = page.get_by_label("Order approved skills for this job", exact=True)
                    expect(tailoring).to_be_checked()
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and
                            urlsplit(response.url).path == "/applications") as prepared:
                        page.get_by_role("button", name="Prepare Application", exact=True).click()
                    self.assertEqual(prepared.value.status, 202, prepared.value.text())
                    self.assertIs(prepared.value.request.post_data_json["tailor_resume"], True)
                    self.assertEqual(len(prepare_operations), 1)
                    application_id = prepared.value.json()["application_id"]
                    application = store.application(application_id)
                    self.assertEqual(application["profile_id"], profile_id)
                    self.assertEqual(application["job_id"], scored_job["id"], "APPLICATION_JOB_MISMATCH")
                    self.assertEqual(application["route_id"], persisted_route["id"], "APPLICATION_ROUTE_MISMATCH")
                    self.assertEqual(application["state"], "PREPARED")
                    self.assertEqual(application["target"], "REAL")
                    documents = application_documents(store, application_id, output)
                    resume = next(row for row in documents if row["kind"] == "resume")
                    letter = next(row for row in documents if row["kind"] == "cover-letter")
                    self.assertNotEqual(resume["template"], BASE_TEMPLATE)
                    resume_path = output / application_id / resume["files"]["txt"]
                    letter_path = output / application_id / letter["files"]["txt"]
                    self.assertIn("Python", resume_path.read_text(encoding="utf-8"))
                    self.assertIn("Python", letter_path.read_text(encoding="utf-8"))
                    self.assertEqual(store.application(application_id)["state"], "PREPARED")

                    page.reload(wait_until="domcontentloaded")
                    persisted_documents = application_documents(store, application_id, output)
                    self.assertEqual({row["kind"] for row in persisted_documents},
                                     {"resume", "cover-letter"})
                    self.assertTrue(resume_path.is_file())
                    self.assertTrue(letter_path.is_file())
                    persisted_applications = page.request.get(
                        origin + f"/applications?profile_id={profile_id}")
                    self.assertEqual(persisted_applications.status, 200,
                                     persisted_applications.text())
                    persisted_application = next(
                        item for item in persisted_applications.json()["applications"]
                        if item["id"] == application_id)
                    self.assertEqual(persisted_application["state"], "PREPARED")
                    self.assertEqual(persisted_application["profile_id"], profile_id)
                    self.assertEqual(persisted_application["job_id"], scored_job["id"], "LISTED_APPLICATION_JOB_MISMATCH")
                    self.assertEqual(persisted_application["route_id"], persisted_route["id"], "LISTED_APPLICATION_ROUTE_MISMATCH")
                    self.assertEqual(persisted_application["application_url"], "https://job-boards.greenhouse.io/fixture/jobs/920124", "LISTED_APPLICATION_URL_MISMATCH")
                    settings = page.request.get(origin + "/settings")
                    self.assertEqual(settings.status, 200, settings.text())
                    self.assertFalse(settings.json()["external_submission_enabled"])
                    navigate_to_tab(page, "Applications")
                    pipeline = page.get_by_role("region", name="Pipeline workbench", exact=True)
                    open_application = pipeline.get_by_role(
                        "button", name="Open existing application", exact=True)
                    expect(open_application).to_be_visible()
                    rehearsal_path = (
                        f"/profiles/{profile_id}/applications/{application_id}/rehearsal"
                    )
                    rehearsal_route_reads = []

                    def run_rehearsal_read(route):
                        request = route.request
                        parsed = urlsplit(request.url)
                        self.assertEqual((request.method, parsed.scheme, parsed.hostname, parsed.netloc, parsed.path),
                                         ("GET", "http", "127.0.0.1", urlsplit(origin).netloc, rehearsal_path))
                        response = route.fetch(max_redirects=0, max_retries=0)
                        rehearsal_route_reads.append((response.status, _rehearsal_code(response)))
                        route.fulfill(response=response)

                    context.route(origin + rehearsal_path, run_rehearsal_read)
                    rehearsal_gets = []
                    page.on("request", lambda request: rehearsal_gets.append(request.url)
                            if request.method == "GET" and
                            urlsplit(request.url).path ==
                            rehearsal_path else None)
                    with page.expect_response(lambda response:
                            response.request.method == "GET" and
                            urlsplit(response.url).path ==
                            rehearsal_path) as rehearsal:
                        open_application.click()
                    # The bounded UI client throws on 409 without reading the unread body, so
                    # Chromium releases that browser body. Read the same intercepted server
                    # response's allowlisted tuple before fulfilling it, and keep the exact
                    # browser status and single-browser-GET accounting explicit.
                    self.assertEqual(len(rehearsal_route_reads), 1, "REHEARSAL_ROUTE_READ_COUNT")
                    self.assertEqual(rehearsal_route_reads[0],
                                     (409, "APPLICATION_REHEARSAL_FORM_REVIEW_REQUIRED"),
                                     "REHEARSAL_GET_STATUS_CODE_DIAGNOSTIC")
                    self.assertEqual(rehearsal.value.status, 409,
                                     "REHEARSAL_BROWSER_GET_STATUS_DIAGNOSTIC")
                    rehearsal_panel = page.get_by_role(
                        "region", name="Local application rehearsal", exact=True)
                    expect(rehearsal_panel.get_by_role("alert")).to_be_visible()
                    expect(rehearsal_panel.get_by_role("alert")).to_have_text(
                        "The local rehearsal could not be loaded or recorded. Try again.")
                    self.assertEqual(len(rehearsal_gets), 1, rehearsal_gets)
                    self.assertEqual(forbidden_requests, [])
                    self.assertEqual(external_requests, [])
                    self.assertTrue(source_requests)
                    self.assertIs(store.profile(profile_id)["preferences"][
                        "form_preparation_enabled"], True)
                    self.assertEqual(store.application(application_id)["state"], "PREPARED",
                                     "Saved preparation preference and local consent state must not dispatch")


if __name__ == "__main__":
    unittest.main()
