"""Profile preference gates only automatic local rehearsal loading."""
from copy import deepcopy
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select, update
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
GREENHOUSE_URL = "https://boards.greenhouse.io/example/jobs/1234567"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser acceptance")
class ApplicationFormPreparationPreferenceBrowserTests(unittest.TestCase):
    def test_on_loads_local_rehearsal_without_provider_or_submit(self):
        self._exercise_preference(True)

    def test_off_waits_for_explicit_local_rehearsal_and_keeps_manual_review(self):
        self._exercise_preference(False)

    def _exercise_preference(self, enabled):
        with tempfile.TemporaryDirectory(prefix="mjobs-form-preparation-off-browser-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'form-preparation.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(PROFILE)
            profile.setdefault("preferences", {})
            profile["preferences"]["form_preparation_enabled"] = True
            store.save_profile(profile)
            company_id = "synthetic-form-preparation-company"
            job_id = "synthetic-form-preparation-job"
            route_id = "synthetic-form-preparation-route"
            with store.engine.begin() as connection:
                connection.execute(m.companies.insert().values(
                    id=company_id, name="Synthetic Form Preparation Employer",
                    domain="example.invalid",
                ))
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id=company_id, requisition="synthetic-form-preparation",
                    title="Synthetic Platform Engineer", description="Build Python services.",
                    skills=["Python"], location="Remote", remote_type="REMOTE", attributes={},
                ))
                connection.execute(m.routes.insert().values(
                    id=route_id, job_id=job_id, company_id=company_id,
                    provider="mock-ats", tenant="synthetic", requisition="synthetic-form-preparation",
                    url="http://127.0.0.1:1/synthetic-apply",
                ))
            job = store.job(job_id, profile_id="fixture")
            application_id = prepare(store, job["id"], "fixture", root)
            application = store.application(application_id)
            with store.engine.begin() as connection:
                connection.execute(update(m.routes).where(
                    m.routes.c.id == application["route_id"],
                ).values(provider="greenhouse", tenant="example", requisition="1234567",
                         url=GREENHOUSE_URL))
                connection.execute(update(m.applications).where(
                    m.applications.c.id == application_id,
                ).values(target="REAL"))
                connection.execute(m.audit.insert().values(
                    id=identity("synthetic-preference-form-review", application_id),
                    entity_id=application_id,
                    action="APPLICATION_FORM_REVIEW",
                    payload={
                        "operation_id": "synthetic-preference-review-operation",
                        "request_id": "synthetic-preference-review-request",
                        "input_fingerprint": "b" * 64,
                        "profile_id": "fixture",
                        "route_id": application["route_id"],
                        "provider": "greenhouse",
                        "analysis": {
                            "status": "ANALYZED", "reason": None,
                            "fields": [{
                                "id": "email", "name": "email", "type": "email",
                                "required": True, "review_reason": None,
                            }],
                        },
                    },
                    timestamp=now(),
                ))

            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Application preparation preference API did not start")
                    time.sleep(0.02)

                external = []
                form_review_posts = []
                rehearsal_review_posts = []
                mock_run_submissions = []
                rehearsal_gets = []
                rehearsal_path = (
                    f"/profiles/fixture/applications/{application_id}/rehearsal"
                )
                capability_path = (
                    f"/profiles/fixture/applications/{application_id}/form-review-capabilities"
                )
                with sync_playwright() as playwright, ExitStack() as cleanup:
                    browser = playwright.chromium.launch(headless=True)
                    cleanup.callback(browser.close)
                    context = browser.new_context()
                    cleanup.callback(context.close)

                    def local_only(route):
                        parsed = urlsplit(route.request.url)
                        if parsed.netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                            return
                        if route.request.method == "POST" and parsed.path.endswith("/form-reviews"):
                            form_review_posts.append(parsed.path)
                        if route.request.method == "GET" and parsed.path == rehearsal_path:
                            rehearsal_gets.append(parsed.path)
                        if (route.request.method == "POST"
                                and parsed.path.endswith("/rehearsal/reviews")):
                            rehearsal_review_posts.append(parsed.path)
                        if (route.request.method == "POST"
                                and parsed.path ==
                                f"/profiles/fixture/applications/{application_id}/mock-run"):
                            mock_run_submissions.append(parsed.path)
                        route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Profile")
                    automatic_preparation = page.get_by_label(
                        "Prepare local rehearsal automatically", exact=True,
                    )
                    expect(automatic_preparation).to_be_checked()
                    if not enabled:
                        automatic_preparation.uncheck()
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and urlsplit(response.url).path == "/profiles") as saved_profile:
                            page.get_by_role("button", name="Save profile", exact=True).click()
                        self.assertEqual(saved_profile.value.status, 200)
                        page.reload(wait_until="domcontentloaded")
                        navigate_to_tab(page, "Profile")
                        expect(page.get_by_label(
                            "Prepare local rehearsal automatically", exact=True,
                        )).not_to_be_checked()
                    navigate_to_tab(page, "Applications")
                    board = page.get_by_role("region", name="Application pipeline")
                    card = board.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                        "button", name=job["title"], exact=False,
                    )
                    expect(card).to_be_visible()
                    with page.expect_response(lambda response:
                            response.request.method == "GET"
                            and urlsplit(response.url).path == capability_path) as capability_readback:
                        card.click()
                    self.assertEqual(capability_readback.value.status, 200)
                    self.assertEqual(capability_readback.value.json(), {
                        "schema_version": 1,
                        "profile_id": "fixture",
                        "application_id": application_id,
                        "provider": "greenhouse",
                        "review_supported": True,
                        "read_only": True,
                        "submission_supported": False,
                    })

                    rehearsal = page.get_by_role("region", name="Local application rehearsal", exact=True)
                    if enabled:
                        expect(rehearsal).to_contain_text("External submission is disabled")
                        expect(rehearsal.get_by_label(
                            "email rehearsal value", exact=True,
                        )).to_have_text(PROFILE["email"])
                        self.assertEqual(len(rehearsal_gets), 1)
                        self.assertEqual(rehearsal_review_posts, [])
                    else:
                        expect(rehearsal.get_by_role(
                            "button", name="Prepare local rehearsal", exact=True,
                        )).to_be_enabled()
                        self.assertEqual(rehearsal_gets, [])
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == rehearsal_path) as prepared_local:
                            rehearsal.get_by_role(
                                "button", name="Prepare local rehearsal", exact=True,
                            ).click()
                        self.assertEqual(prepared_local.value.status, 200)
                        self.assertEqual(len(rehearsal_gets), 1)
                        self.assertEqual(rehearsal_review_posts, [])
                        expect(rehearsal).to_contain_text("External submission is disabled")
                        expect(rehearsal.get_by_label(
                            "email rehearsal value", exact=True,
                        )).to_have_text(PROFILE["email"])

                        consent = rehearsal.get_by_label(
                            "I have reviewed these rehearsal values locally", exact=True,
                        )
                        record = rehearsal.get_by_role(
                            "button", name="Record local review receipt", exact=True,
                        )
                        expect(consent).to_be_enabled()
                        expect(record).to_be_disabled()
                        consent.check()
                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and response.url.endswith("/rehearsal/reviews")) as saved_review:
                            record.click()
                        self.assertEqual(saved_review.value.status, 200)
                        expect(rehearsal).to_contain_text("Review receipt recorded locally")
                        self.assertEqual(len(rehearsal_review_posts), 1)
                        self.assertEqual(len(rehearsal_gets), 2)
                        off_pre_reload_rehearsal_get_count = len(rehearsal_gets)

                    form_review = page.get_by_role("region", name="Application form review", exact=True)
                    inspect = form_review.get_by_role(
                        "button", name="Inspect form fields (read-only)", exact=True,
                    )
                    expect(inspect).to_be_visible()
                    expect(inspect).to_be_enabled()
                    self.assertEqual(form_review_posts, [])

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Applications")
                    board = page.get_by_role("region", name="Application pipeline")
                    board.get_by_role("button", name=job["title"], exact=False).click()
                    rehearsal = page.get_by_role("region", name="Local application rehearsal", exact=True)
                    if enabled:
                        expect(rehearsal.get_by_label(
                            "email rehearsal value", exact=True,
                        )).to_have_text(PROFILE["email"])
                        self.assertEqual(len(rehearsal_gets), 2)
                    else:
                        expect(rehearsal.get_by_role(
                            "button", name="Prepare local rehearsal", exact=True,
                        )).to_be_enabled()
                        self.assertEqual(
                            len(rehearsal_gets), off_pre_reload_rehearsal_get_count,
                        )
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and urlsplit(response.url).path == rehearsal_path) as reloaded_preview:
                            rehearsal.get_by_role(
                                "button", name="Prepare local rehearsal", exact=True,
                            ).click()
                        self.assertEqual(reloaded_preview.value.status, 200)
                        self.assertEqual(
                            len(rehearsal_gets), off_pre_reload_rehearsal_get_count + 1,
                        )
                        expect(rehearsal).to_contain_text("Review receipt recorded locally")
                        expect(rehearsal.get_by_label(
                            "I have reviewed these rehearsal values locally", exact=True,
                        )).not_to_be_checked()

                    navigate_to_tab(page, "Jobs")
                    page.locator(".job-grid .job-list .job-card").first.click()
                    page.get_by_label("Order approved skills for this job", exact=True).uncheck()
                    expect(page.get_by_role(
                        "button", name="Prepare Application", exact=True,
                    )).to_be_enabled()
                    self.assertEqual(form_review_posts, [])
                    self.assertEqual(mock_run_submissions, [])
                    self.assertEqual(external, [])
                    self.assertEqual(len(rehearsal_review_posts), 0 if enabled else 1)
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                self.assertFalse(thread.is_alive(), "Preference fixture server must stop")
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
