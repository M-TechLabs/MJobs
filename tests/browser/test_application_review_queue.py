"""Connected browser acceptance for actionable unresolved application questions."""
import asyncio
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
)
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401
from tests.answer_approval_fixtures import approved_preflight

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


ROOT = Path(__file__).resolve().parents[2]
QUESTION = "Describe your experience managing Azure subscriptions."
SENSITIVE_QUESTION = "Are you legally authorized to work in the United States?"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationReviewQueueBrowserTests(unittest.TestCase):
    def test_saved_blocker_guidance_matches_target_and_workspace_mode(self):
        cases = (
            ("Mock login", "MOCK", "AUTH_REQUIRED", "AUTH_REQUIRED"),
            ("Mock CAPTCHA", "MOCK", "USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED"),
            ("Real login", "REAL", "AUTH_REQUIRED", "AUTH_REQUIRED"),
            ("Real CAPTCHA", "REAL", "USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED"),
        )
        for mode in ("FIXTURE", "PERSONAL"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="mjobs-blocker-guidance-") as directory:
                root = Path(directory)
                store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
                store.migrate()
                store.bind_workspace_mode(mode)
                store.save_profile(dict(PROFILE))
                profile_version = store.profile("fixture")["version"]
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {"id": "synthetic", "name": "Synthetic Company", "domain": "example.invalid"})
                    for title, target, state, marker in cases:
                        key = title.lower().replace(" ", "-")
                        upsert(connection, m.jobs, {
                            "id": key, "company_id": "synthetic", "requisition": key, "title": title,
                            "description": "Synthetic role", "skills": [], "location": "Remote", "remote_type": "REMOTE",
                        })
                        upsert(connection, m.routes, {
                            "id": key, "job_id": key, "company_id": "synthetic",
                            "provider": "mock-ats" if target == "MOCK" else "rss", "tenant": "synthetic",
                            "requisition": key, "url": f"http://127.0.0.1:1/{key}",
                        })
                        connection.execute(m.applications.insert().values(
                            id=key, job_id=key, route_id=key, profile_id="fixture", profile_version=profile_version,
                            state=state, target=target, fact_ids=[], trace=[marker], created_at="2026-10-11T12:00:00Z",
                        ))
                before = store.applications("fixture")
                app = create_app(store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0", operation_mode=mode)
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                thread = threading.Thread(target=run_owned_browser_server, args=(server,), kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Saved blocker fixture API did not start")
                        time.sleep(0.02)
                    unexpected, errors = [], []
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context(service_workers="block")

                        def reads_only(route):
                            request = route.request
                            if urlsplit(request.url).netloc != urlsplit(origin).netloc or request.method not in {"GET", "HEAD", "OPTIONS"}:
                                unexpected.append((request.method, request.url))
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", reads_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.locator(".layout")).to_have_attribute("data-operation-mode", mode)
                        page.get_by_label("Active profile").select_option("fixture")
                        queue_tab = page.get_by_role("button", name="Review Queue", exact=False)
                        queue_tab.click()
                        queue = page.get_by_role("region", name="Application review queue")
                        expect(queue).to_contain_text("4 known blockers")
                        expect(page.locator(".layout")).to_contain_text("External submission OFF")
                        mock_captcha = queue.get_by_role("listitem").filter(has_text="Synthetic Company — Mock CAPTCHA")
                        expect(mock_captcha).to_contain_text("Simulated CAPTCHA stopped the run")
                        expect(mock_captcha).to_contain_text("Open the saved application review")
                        expect(mock_captcha).not_to_contain_text("Complete the CAPTCHA yourself")
                        real_login = queue.get_by_role("listitem").filter(has_text="Synthetic Company — Real login")
                        expect(real_login).to_contain_text("Sign in yourself through the provider")
                        real_captcha = queue.get_by_role("listitem").filter(has_text="Synthetic Company — Real CAPTCHA")
                        expect(real_captcha).to_contain_text("Complete the CAPTCHA yourself on the provider")
                        mock_login = queue.get_by_role("listitem").filter(has_text="Synthetic Company — Mock login")
                        if mode == "FIXTURE":
                            expect(mock_login).to_contain_text("then choose Open MOCK sign-in")
                        else:
                            expect(mock_login).to_contain_text("MOCK sign-in is unavailable in personal mode")
                            expect(mock_login).not_to_contain_text("Open MOCK sign-in")
                        mock_captcha.get_by_role("button", name="Review application", exact=False).click()
                        expect(page.get_by_role("region", name="Application review", exact=True)).to_contain_text("Mock CAPTCHA")
                        queue_tab.click()
                        mock_login.get_by_role("button", name="Review application", exact=False).click()
                        expect(page.get_by_role("region", name="Application review", exact=True)).to_contain_text("Mock login")
                        sign_in = page.get_by_role("button", name="Open MOCK sign-in", exact=True)
                        if mode == "FIXTURE":
                            expect(sign_in).to_be_enabled()
                        else:
                            expect(sign_in).to_have_count(0)
                        queue_tab.click()
                        real_login.get_by_role("button", name="Review application", exact=False).click()
                        expect(page.get_by_role("region", name="Application review", exact=True)).to_contain_text("Real login")
                        expect(sign_in).to_have_count(0)
                        self.assertEqual(unexpected, [])
                        self.assertEqual(errors, [])
                        self.assertEqual(store.applications("fixture"), before)
                        self.assertEqual(store.count("application_attempts"), 0)
                        context.close()
                        browser.close()
                finally:
                    server.should_exit = True
                    thread.join(timeout=10)
                    sock.close()
                    store.engine.dispose()
                    self.assertFalse(thread.is_alive())

    def test_unresolved_question_routes_to_review_and_saves_only_with_explicit_consent(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-queue-") as directory:
            root = Path(directory)
            database = root / "browser.db"
            store = Store(f"sqlite:///{database.as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE, answers=[{
                "id": "azure-answer", "question": QUESTION,
                "text": "I managed Azure subscriptions in a fictional lab.",
                "source": "Synthetic profile", "confidence": 92,
                "verified": True, "user_approved": True,
            }, {
                "id": "azure-alternate-answer",
                "question": QUESTION,
                "text": "An alternate synthetic answer from the profile bank.",
                "source": "Synthetic alternate profile", "confidence": 91,
                "verified": True, "user_approved": True,
            }]))
            store.save_profile(dict(PROFILE, id="other-profile", name="Other synthetic applicant",
                                    email="other@example.invalid", answers=[]))
            with fixture_server() as fixture:
                discover(store, fixture, "fixture")
            job = store.jobs("fixture")[0]
            application_id = prepare(store, job["id"], "fixture", root)
            from services.applications.preflight import persist_preflight
            persist_preflight(store, application_id, {
                "result": "FAIL", "reason": "UNRESOLVED_REQUIRED_QUESTIONS",
                "observed_at": "2026-10-08T00:00:00Z",
                "profile_version": store.application(application_id)["profile_version"],
                "document_version": store.application(application_id)["document_version"],
                "route_id": store.application(application_id)["route_id"],
                "provider": "mock-ats", "tenant": "example", "requisition": "B",
                "metadata_fingerprint": "a" * 64, "mappings": [],
                "missing": [
                    {"question_id": "azure-experience", "question": QUESTION,
                     "fact_ids": [], "answer_ids": ["azure-proof"],
                     "profile_paths": [], "document_kinds": []},
                    {"question_id": "authorization", "question": SENSITIVE_QUESTION,
                     "fact_ids": [], "answer_ids": ["work_authorization"],
                     "profile_paths": [], "document_kinds": []},
                ],
            })
            from services.applications.preflight import latest_preflight
            self.assertEqual(latest_preflight(store, application_id)["result"], "FAIL")
            application_before = store.application(application_id)
            app = create_app(store, "http://127.0.0.1:1", root,
                             "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            def serve_isolated_api():
                # Use the owned browser fixture's selector loop so aborted HTTP
                # error bodies cannot strand Windows Proactor transports.
                with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                    runner.run(server.serve(sockets=[sock]))

            thread = threading.Thread(target=serve_isolated_api, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated application review API did not start")
                    time.sleep(0.02)
                outside, errors, writes = [], [], []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(accept_downloads=True)

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            outside.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("request", lambda request: writes.append(request.method)
                            if request.method not in {"GET", "HEAD", "OPTIONS"} else None)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile")).to_have_value("fixture")
                    page.get_by_role("button", name="Review Queue", exact=False).click()
                    queue = page.get_by_role("region", name="Application review queue")
                    expect(queue).to_contain_text(job["company"])
                    expect(queue).to_contain_text("UNRESOLVED_REQUIRED_QUESTIONS")
                    expect(queue).to_contain_text(QUESTION)
                    expect(queue).to_contain_text("answers: azure-proof")
                    expect(queue).not_to_contain_text("CAPTCHA —")
                    queue.get_by_role("button", name=f"Review application: {job['title']} at {job['company']}").click()
                    self.assertFalse(writes, "Opening or refreshing the review queue must not mutate application state")

                    preflight = page.get_by_role("region", name="ATS question preflight")
                    unresolved = preflight.get_by_role("list", name="Unresolved required questions")
                    expect(unresolved).to_contain_text(QUESTION)
                    expect(unresolved).to_contain_text("answers: azure-proof")
                    expect(preflight).to_contain_text("UNRESOLVED_REQUIRED_QUESTIONS")
                    expect(unresolved).to_contain_text("Persisted preflight is missing answers: azure-proof")
                    route = unresolved.get_by_role("button", name="Review this question")
                    route.first.click()
                    route.first.click()
                    expect(page.get_by_label("Employer question")).to_have_count(1)
                    expect(page.get_by_label("Employer question").first).to_have_value(QUESTION)

                    # Existing suggestion provenance remains visible and the review stays per-job.
                    answer_review = page.get_by_role("region", name="Application answers", exact=True).get_by_role("group", name="Question 1", exact=True)
                    # Lookup is deliberately explicit and advisory, never a save.
                    expect(answer_review.get_by_role("textbox", name="Answer", exact=True)).to_have_value("")
                    expect(answer_review.get_by_role("button", name="Save to Answer Bank")).to_be_disabled()
                    bank_before = store.profile("fixture")
                    app_before_lookup = store.application(application_id)
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path == f"/profiles/fixture/applications/{application_id}/answers/match") as lookup:
                        answer_review.get_by_role("button", name="Find saved answer matches", exact=True).click()
                    self.assertEqual(lookup.value.status, 200)
                    match_response = lookup.value.json()
                    self.assertEqual(match_response["profile_id"], "fixture")
                    self.assertEqual(match_response["application_id"], application_id)
                    self.assertEqual(match_response["question"], QUESTION)
                    self.assertEqual(store.profile("fixture"), bank_before)
                    self.assertEqual(store.application(application_id), app_before_lookup)
                    expect(answer_review.get_by_role("textbox", name="Answer", exact=True)).to_have_value("")
                    expect(answer_review.get_by_label("I reviewed this exact answer for this job")).not_to_be_checked()
                    self.assertEqual(match_response["candidates"], [])
                    self.assertTrue(match_response["review_gate"]["review_required"])
                    self.assertEqual(match_response["review_gate"]["reason"], "CONFLICTING_ANSWERS")
                    expect(answer_review).to_contain_text("No eligible saved answer matches")
                    expect(answer_review.get_by_role("button", name="Select answer as draft", exact=False)).to_have_count(0)
                    # Simulate an independent explicit resolution of the conflicting
                    # bank entries; the old application preflight remains historical.
                    bank = store.profile("fixture")
                    store.save_profile({**bank, "answers": [
                        {**item, "verified": False, "user_approved": False}
                        if item["id"] == "azure-alternate-answer" else item
                        for item in bank["answers"]
                    ]})
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and response.url.endswith("/answers/match")) as resolved_lookup:
                        answer_review.get_by_role("button", name="Find saved answer matches", exact=True).click()
                    self.assertEqual(resolved_lookup.value.status, 200)
                    self.assertEqual([item["answer_id"] for item in resolved_lookup.value.json()["candidates"]], ["azure-answer"])
                    expect(answer_review).to_contain_text("Exact normalized match")
                    expect(answer_review).to_contain_text("match score 100%")
                    expect(answer_review).to_contain_text("Synthetic profile")
                    answer_review.get_by_role("button", name="Select answer as draft: I managed Azure subscriptions in a fictional lab.", exact=True).click()
                    answer_review.get_by_role("textbox", name="Answer", exact=True).fill(
                        "In a synthetic lab, I managed Azure subscriptions and reviewed access scopes.")
                    page.get_by_label("I reviewed this exact answer for this job", exact=True).check()
                    answer_review.get_by_role("button", name="Save to Answer Bank").click()
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True)).to_be_visible()
                    answer_review.get_by_label("Answer bank confidence (%)", exact=True).fill("88")
                    answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True).check()
                    answer_review.get_by_role("textbox", name="Answer", exact=True).fill(
                        "A revised synthetic answer requires a fresh review and reuse confirmation.")
                    expect(answer_review.get_by_label("I reviewed this exact answer for this job")).not_to_be_checked()
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True)).not_to_be_checked()
                    expect(answer_review.get_by_role("button", name="Confirm and save to Answer Bank")).to_be_disabled()
                    answer_review.get_by_role("textbox", name="Answer", exact=True).fill(
                        "In a synthetic lab, I managed Azure subscriptions and reviewed access scopes.")
                    answer_review.get_by_label("I reviewed this exact answer for this job").check()
                    answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True).check()

                    # Switch the independently reviewed bank choice before selecting
                    # the alternate. Never select two conflicting approved values.
                    bank = store.profile("fixture")
                    store.save_profile({**bank, "answers": [
                        {**item, "verified": item["id"] == "azure-alternate-answer",
                         "user_approved": item["id"] == "azure-alternate-answer"}
                        for item in bank["answers"]
                    ]})
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and response.url.endswith("/answers/match")) as alternate_lookup:
                        answer_review.get_by_role("button", name="Find saved answer matches", exact=True).click()
                    self.assertEqual(alternate_lookup.value.status, 200)
                    self.assertEqual([item["answer_id"] for item in alternate_lookup.value.json()["candidates"]],
                                     ["azure-alternate-answer"])
                    # Switching to another saved answer must discard prior text-specific reuse consent.
                    answer_review.get_by_role("button", name="Select answer as draft: An alternate synthetic answer from the profile bank.", exact=True).click()
                    expect(answer_review.get_by_label("I reviewed this exact answer for this job")).not_to_be_checked()
                    expect(answer_review.get_by_role("button", name="Confirm and save to Answer Bank", exact=True)).to_have_count(0)
                    expect(answer_review.get_by_role("button", name="Save to Answer Bank", exact=True)).to_be_disabled()
                    answer_review.get_by_label("I reviewed this exact answer for this job").check()
                    answer_review.get_by_role("button", name="Save to Answer Bank", exact=True).click()
                    expect(answer_review.get_by_label("Answer bank confidence (%)", exact=True)).to_have_value("80")
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True)).not_to_be_checked()
                    expect(answer_review.get_by_role("button", name="Confirm and save to Answer Bank")).to_be_disabled()
                    answer_review.get_by_label("Answer bank confidence (%)", exact=True).fill("88")
                    answer_review.get_by_label("I confirm this answer is accurate and may be suggested for review", exact=True).check()

                    # Simulate a concurrent profile edit after the UI's expected version is read.
                    conflict = {"armed": True}

                    def concurrent_edit(route):
                        if conflict["armed"] and route.request.method == "PUT":
                            conflict["armed"] = False
                            current = store.profile("fixture")
                            store.save_profile({**current, "answers": [*current["answers"], {
                                "id": "concurrent-answer", "question": "A separate synthetic question?",
                                "text": "Concurrent edit", "source": "Other local edit",
                                "confidence": 90, "verified": True, "user_approved": True,
                            }]})
                        route.continue_()

                    context.route("**/profiles", concurrent_edit)
                    answer_review.get_by_role("button", name="Confirm and save to Answer Bank").click()
                    expect(page.locator('main > .alert[role="alert"]')).to_contain_text(
                        "Profile changed while this answer was being saved")
                    self.assertTrue(any(item["id"] == "concurrent-answer"
                                        for item in store.profile("fixture")["answers"]))
                    self.assertFalse(any(item["id"] == "azure-answer" and item["confidence"] == 88
                                         for item in store.profile("fixture")["answers"]))
                    context.unroute("**/profiles", concurrent_edit)

                    # Retry from the current version, then verify durable profile and per-job export.
                    answer_review.get_by_role("button", name="Confirm and save to Answer Bank").click()
                    expect(page.get_by_role("status").filter(has_text="saved to this profile's Answer Bank")).to_be_visible()
                    saved = store.profile("fixture")
                    azure = next(item for item in saved["answers"] if item.get("question") == QUESTION)
                    self.assertEqual(azure["confidence"], 88)
                    self.assertTrue(azure["verified"] and azure["user_approved"])
                    self.assertEqual(azure["text"], "An alternate synthetic answer from the profile bank.")
                    self.assertTrue(any(item["id"] == "concurrent-answer" for item in saved["answers"]))

                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role("button", name="Applications", exact=False).click()
                    page.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                        "button", name=job["title"], exact=False).click()
                    historical = latest_preflight(store, application_id)
                    self.assertEqual(historical["reason"], "UNRESOLVED_REQUIRED_QUESTIONS")
                    self.assertIn(QUESTION, [item["question"] for item in historical["missing"]])
                    self.assertFalse(historical["is_current"])
                    expect(page.get_by_role("region", name="ATS question preflight")).to_contain_text(
                        "older profile or document revision")
                    page.get_by_role("button", name="Review Queue", exact=False).click()
                    persisted_queue = page.get_by_role("region", name="Application review queue")
                    expect(persisted_queue).not_to_contain_text(QUESTION)
                    page.get_by_role("navigation", name="Main navigation").get_by_role("button", name="Applications", exact=False).click()
                    # Lookups are ignored until the reselected application's readback lands.
                    with page.expect_response(lambda response:
                            urlsplit(response.url).path
                            == f"/profiles/fixture/applications/{application_id}/tracking"):
                        page.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                            "button", name=job["title"], exact=False).click()
                    page.wait_for_load_state("networkidle")
                    expect(page.get_by_role("status", name="Application loading")).to_have_count(0)
                    # Historical preflight cannot authorize new reviews. Manual
                    # application-only drafts remain available for local export.
                    answers_panel = page.get_by_role("region", name="Application answers", exact=True)
                    answers_panel.get_by_role("button", name="Add question", exact=True).click()
                    azure_review = answers_panel.get_by_role("group", name="Question 1", exact=True)
                    azure_review.get_by_label("Employer question").fill(QUESTION)
                    with page.expect_response(lambda response:
                            response.request.method == "POST" and response.url.endswith("/answers/match")) as saved_lookup:
                        azure_review.get_by_role("button", name="Find saved answer matches", exact=True).click()
                    self.assertEqual(saved_lookup.value.status, 200)
                    current_candidate = next(item for item in saved_lookup.value.json()["candidates"]
                                             if item["answer_id"] == azure["id"])
                    self.assertEqual(current_candidate["confidence"], 88)
                    self.assertEqual(current_candidate["source"], f"Reviewed for {job['company']} \u2014 {job['title']}")
                    self.assertEqual(current_candidate["source"], azure["source"])
                    saved_candidate = azure_review.get_by_role("list", name="Saved answer match candidates").get_by_role(
                        "listitem").filter(has_text=current_candidate["source"])
                    expect(saved_candidate).to_have_count(1)
                    expect(saved_candidate).to_contain_text("Confidence: 88%")
                    saved_candidate.get_by_role("button", name="Select answer as draft: An alternate synthetic answer from the profile bank.", exact=True).click()
                    expect(azure_review.get_by_label("I reviewed this exact answer for this job")).not_to_be_checked()
                    azure_review.get_by_label("I reviewed this exact answer for this job").check()
                    # Sensitive/legal answers stay application-only and cannot be reused.
                    answers_panel.get_by_role("button", name="Add question", exact=True).click()
                    sensitive = answers_panel.get_by_role("group", name="Question 2", exact=True)
                    sensitive.get_by_label("Employer question").fill(SENSITIVE_QUESTION)
                    expect(sensitive).to_contain_text("Sensitive or legal question")
                    expect(sensitive.get_by_role("button", name="Save to Answer Bank", exact=True)).to_have_count(0)
                    expect(sensitive.get_by_role("button", name="Find saved answer matches", exact=True)).to_have_count(0)
                    sensitive.get_by_role("textbox", name="Answer", exact=True).fill(
                        "Synthetic application-only response, provided explicitly by the user.")
                    sensitive.get_by_label("I reviewed this exact answer for this job").check()

                    # Review and export are explicitly per-application; there is no submit action here.
                    with page.expect_response(lambda response: response.url.endswith("/answers/export")) as exported:
                        page.get_by_role("button", name="Save reviewed answers and export TXT").click()
                    self.assertEqual(exported.value.status, 201)
                    self.assertEqual(exported.value.json()["external_submission"], "OFF")
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role("button", name="Applications", exact=False).click()
                    page.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                        "button", name=job["title"], exact=False).click()
                    export_document = page.get_by_role("region", name="application-answer-export version 1")
                    expect(export_document.get_by_text("Manually reviewed application answers", exact=False)).to_be_visible()
                    self.assertEqual(store.count("documents"), 3)
                    self.assertEqual(store.application(application_id)["state"], application_before["state"])
                    self.assertEqual(store.application(application_id)["confirmation"], application_before["confirmation"])
                    self.assertEqual(store.count("application_attempts"), 0)
                    page.get_by_label("Active profile").select_option("other-profile")
                    page.get_by_role("button", name="Review Queue", exact=False).click()
                    isolated_queue = page.get_by_role("region", name="Application review queue")
                    expect(isolated_queue).to_contain_text("No saved applications currently need review.")
                    expect(isolated_queue).not_to_contain_text(job["company"])
                    self.assertFalse(outside)
                    self.assertFalse(errors, errors)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())

    def test_persisted_preflight_categories_isolate_stale_and_profile_scopes_without_side_effects(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-review-categories-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile(dict(
                PROFILE,
                id="other-profile",
                name="Other synthetic applicant",
                email="other@example.invalid",
            ))

            with fixture_server() as fixture:
                discover(store, fixture, "fixture")

            jobs = store.jobs("fixture")
            job_a = next(row for row in jobs if row["requisition"] == "A")
            job_b = next(row for row in jobs if row["requisition"] == "B")

            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "acme-unsupported",
                    "name": "Acme Systems",
                    "domain": "acme.example",
                })
                upsert(connection, m.jobs, {
                    "id": "unsupported-job",
                    "company_id": "acme-unsupported",
                    "requisition": "role-unsupported",
                    "title": "Platform Engineer",
                    "description": "Responsibilities: Build Python and SQL services.",
                    "skills": ["Python", "SQL"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                })
                upsert(connection, m.routes, {
                    "id": "unsupported-route",
                    "job_id": "unsupported-job",
                    "company_id": "acme-unsupported",
                    "provider": "workday",
                    "tenant": "acme",
                    "requisition": "role-unsupported",
                    "url": "https://jobs.acme.example/role-unsupported",
                })
                upsert(connection, m.jobs, {
                    "id": "stale-sensitive-job",
                    "company_id": "acme-unsupported",
                    "requisition": "role-stale-sensitive",
                    "title": "Stale Sensitive Role",
                    "description": "Responsibilities: Maintain Python services.",
                    "skills": ["Python"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                })
                upsert(connection, m.routes, {
                    "id": "stale-sensitive-route",
                    "job_id": "stale-sensitive-job",
                    "company_id": "acme-unsupported",
                    "provider": "mock-ats",
                    "tenant": "example",
                    "requisition": "role-stale-sensitive",
                    "url": "http://127.0.0.1:1/ats/apply/role-stale-sensitive",
                })
                upsert(connection, m.jobs, {
                    "id": "stale-auth-job",
                    "company_id": "acme-unsupported",
                    "requisition": "role-stale-auth",
                    "title": "Stale Auth Role",
                    "description": "Responsibilities: Operate SQL pipelines.",
                    "skills": ["SQL"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                })
                upsert(connection, m.routes, {
                    "id": "stale-auth-route",
                    "job_id": "stale-auth-job",
                    "company_id": "acme-unsupported",
                    "provider": "workday",
                    "tenant": "acme",
                    "requisition": "role-stale-auth",
                    "url": "https://jobs.acme.example/role-stale-auth",
                })
                upsert(connection, m.companies, {
                    "id": "other-corp",
                    "name": "Other Corp",
                    "domain": "other.example",
                })
                upsert(connection, m.jobs, {
                    "id": "other-profile-job",
                    "company_id": "other-corp",
                    "requisition": "role-other",
                    "title": "Other Profile Role",
                    "description": "Responsibilities: Support Python systems.",
                    "skills": ["Python"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                })
                upsert(connection, m.routes, {
                    "id": "other-profile-route",
                    "job_id": "other-profile-job",
                    "company_id": "other-corp",
                    "provider": "workday",
                    "tenant": "other",
                    "requisition": "role-other",
                    "url": "https://jobs.other.example/role-other",
                })

            sensitive_app_id = prepare(store, job_b["id"], "fixture", root)
            metadata_app_id = prepare(store, job_a["id"], "fixture", root)
            unsupported_app_id = prepare(store, "unsupported-job", "fixture", root)
            stale_sensitive_app_id = prepare(store, "stale-sensitive-job", "fixture", root)
            stale_auth_app_id = prepare(store, "stale-auth-job", "fixture", root)
            other_app_id = prepare(store, "other-profile-job", "other-profile", root)

            def route_row(route_id: str) -> dict:
                with store.engine.connect() as connection:
                    return dict(
                        connection.execute(
                            select(m.routes).where(m.routes.c.id == route_id)
                        ).mappings().one()
                    )

            fixture_profile = store.profile("fixture")
            other_profile = store.profile("other-profile")
            document_kinds = {"resume", "cover-letter"}

            sensitive_app = store.application(sensitive_app_id)
            sensitive_questionnaire = {
                "provider": "mock-ats",
                "tenant": "example",
                "requisition": "B",
                "revision": 1,
                "questions": [
                    {
                        "id": "country",
                        "label": "Country",
                        "required": True,
                        "requirements": {"answer_ids": ["country"]},
                    },
                    {
                        "id": "gender",
                        "label": "What is your gender?",
                        "required": True,
                        "requirements": {"answer_ids": ["gender-answer"]},
                    },
                ],
            }
            sensitive_preflight = approved_preflight(
                fixture_profile,
                route_row(sensitive_app["route_id"]),
                sensitive_questionnaire,
                document_kinds,
                application_id=sensitive_app_id,
            )
            sensitive_preflight["document_version"] = sensitive_app["document_version"]
            persist_preflight(store, sensitive_app_id, sensitive_preflight)
            store.transition(
                sensitive_app_id, ["PREPARED"], "REVIEW_REQUIRED", "QUESTION_PREFLIGHT_UNKNOWN"
            )
            self.assertEqual(
                latest_preflight(store, sensitive_app_id)["reason"],
                "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            )
            self.assertTrue(latest_preflight(store, sensitive_app_id)["is_current"])

            unsupported_app = store.application(unsupported_app_id)
            unsupported_preflight = approved_preflight(
                fixture_profile,
                route_row(unsupported_app["route_id"]),
                None,
                document_kinds,
                application_id=unsupported_app_id,
            )
            unsupported_preflight["document_version"] = unsupported_app["document_version"]
            persist_preflight(store, unsupported_app_id, unsupported_preflight)
            store.transition(
                unsupported_app_id, ["PREPARED"], "REVIEW_REQUIRED", "QUESTION_PREFLIGHT_UNKNOWN"
            )
            self.assertEqual(
                latest_preflight(store, unsupported_app_id)["reason"], "UNSUPPORTED_ATS"
            )
            self.assertTrue(latest_preflight(store, unsupported_app_id)["is_current"])

            metadata_app = store.application(metadata_app_id)
            metadata_preflight = approved_preflight(
                fixture_profile,
                route_row(metadata_app["route_id"]),
                None,
                document_kinds,
                application_id=metadata_app_id,
            )
            metadata_preflight["document_version"] = metadata_app["document_version"]
            persist_preflight(store, metadata_app_id, metadata_preflight)
            store.transition(
                metadata_app_id, ["PREPARED"], "REVIEW_REQUIRED", "QUESTION_PREFLIGHT_UNKNOWN"
            )
            self.assertEqual(
                latest_preflight(store, metadata_app_id)["reason"],
                "QUESTION_METADATA_UNAVAILABLE",
            )
            self.assertTrue(latest_preflight(store, metadata_app_id)["is_current"])

            stale_sensitive_app = store.application(stale_sensitive_app_id)
            stale_sensitive_questionnaire = {
                "provider": "mock-ats",
                "tenant": "example",
                "requisition": "role-stale-sensitive",
                "revision": 1,
                "questions": [
                    {
                        "id": "veteran",
                        "label": "Are you a protected veteran?",
                        "required": True,
                        "requirements": {},
                    }
                ],
            }
            stale_sensitive_preflight = approved_preflight(
                fixture_profile,
                route_row(stale_sensitive_app["route_id"]),
                stale_sensitive_questionnaire,
                document_kinds,
                application_id=stale_sensitive_app_id,
            )
            stale_sensitive_preflight["document_version"] = stale_sensitive_app["document_version"]
            persist_preflight(store, stale_sensitive_app_id, stale_sensitive_preflight)
            prepare(store, "stale-sensitive-job", "fixture", root, cover_letter_style="direct")
            self.assertEqual(
                latest_preflight(store, stale_sensitive_app_id)["reason"],
                "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
            )
            self.assertFalse(latest_preflight(store, stale_sensitive_app_id)["is_current"])

            stale_auth_app = store.application(stale_auth_app_id)
            stale_auth_preflight = approved_preflight(
                fixture_profile,
                route_row(stale_auth_app["route_id"]),
                None,
                document_kinds,
                application_id=stale_auth_app_id,
            )
            stale_auth_preflight["document_version"] = stale_auth_app["document_version"]
            persist_preflight(store, stale_auth_app_id, stale_auth_preflight)
            prepare(store, "stale-auth-job", "fixture", root, cover_letter_style="direct")
            store.transition(stale_auth_app_id, ["PREPARED"], "AUTH_REQUIRED", "AUTH_REQUIRED")
            self.assertEqual(
                latest_preflight(store, stale_auth_app_id)["reason"], "UNSUPPORTED_ATS"
            )
            self.assertFalse(latest_preflight(store, stale_auth_app_id)["is_current"])

            other_app = store.application(other_app_id)
            other_preflight = approved_preflight(
                other_profile,
                route_row(other_app["route_id"]),
                None,
                document_kinds,
                application_id=other_app_id,
            )
            other_preflight["document_version"] = other_app["document_version"]
            persist_preflight(store, other_app_id, other_preflight)
            store.transition(
                other_app_id, ["PREPARED"], "REVIEW_REQUIRED", "QUESTION_PREFLIGHT_UNKNOWN"
            )
            self.assertEqual(latest_preflight(store, other_app_id)["reason"], "UNSUPPORTED_ATS")
            self.assertTrue(latest_preflight(store, other_app_id)["is_current"])

            before_fixture = store.applications("fixture")
            before_other = store.applications("other-profile")
            app = create_app(
                store,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(
                target=run_owned_browser_server,
                args=(server,),
                kwargs={"sockets": [sock]},
                daemon=True,
            )
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Review category fixture API did not start")
                    time.sleep(0.02)

                unexpected, errors = [], []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(service_workers="block")

                    def reads_only(route):
                        request = route.request
                        if (
                            urlsplit(request.url).netloc != urlsplit(origin).netloc
                            or request.method not in {"GET", "HEAD", "OPTIONS"}
                        ):
                            unexpected.append((request.method, request.url))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", reads_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    expect(page.locator(".layout")).to_have_attribute(
                        "data-operation-mode", "FIXTURE"
                    )
                    page.get_by_label("Active profile").select_option("fixture")
                    nav = page.get_by_role("navigation", name="Main navigation")
                    expect(
                        nav.get_by_role("button", name="Applications", exact=False)
                    ).to_contain_text("5")

                    queue_tab = nav.get_by_role("button", name="Review Queue", exact=False)
                    with (
                        page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == f"/profiles/fixture/applications/{sensitive_app_id}"
                        ) as sensitive_response,
                        page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == f"/profiles/fixture/applications/{unsupported_app_id}"
                        ) as unsupported_response,
                        page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == f"/profiles/fixture/applications/{stale_auth_app_id}"
                        ) as stale_auth_response,
                    ):
                        queue_tab.click()

                    self.assertEqual(sensitive_response.value.status, 200)
                    sensitive_api = sensitive_response.value.json()["question_preflight"]
                    self.assertEqual(sensitive_api["result"], "UNKNOWN")
                    self.assertEqual(
                        sensitive_api["reason"], "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"
                    )
                    self.assertIs(sensitive_api["is_current"], True)

                    self.assertEqual(unsupported_response.value.status, 200)
                    unsupported_api = unsupported_response.value.json()["question_preflight"]
                    self.assertEqual(unsupported_api["result"], "UNKNOWN")
                    self.assertEqual(unsupported_api["reason"], "UNSUPPORTED_ATS")
                    self.assertIs(unsupported_api["is_current"], True)

                    self.assertEqual(stale_auth_response.value.status, 200)
                    stale_auth_api = stale_auth_response.value.json()["question_preflight"]
                    self.assertEqual(stale_auth_api["reason"], "UNSUPPORTED_ATS")
                    self.assertIs(stale_auth_api["is_current"], False)

                    queue = page.get_by_role("region", name="Application review queue")
                    expect(queue).to_contain_text("4 known blockers")
                    expect(page.locator(".layout")).to_contain_text("External submission OFF")

                    sensitive_item = queue.get_by_role("listitem").filter(
                        has_text=f"{job_b['company']} \u2014 {job_b['title']}"
                    )
                    expect(sensitive_item).to_contain_text(
                        "Reason: UNEXPECTED_SENSITIVE_REQUIRED_QUESTION"
                    )
                    expect(sensitive_item).to_contain_text("Question preflight: UNKNOWN")
                    expect(sensitive_item).to_contain_text("Review category: Sensitive question")
                    expect(sensitive_item).to_contain_text(
                        "Review the flagged required question manually against your profile and the application policy."
                    )
                    expect(sensitive_item).to_contain_text("What is your gender?")
                    expect(sensitive_item).to_contain_text("Question ID: gender")
                    expect(sensitive_item).not_to_contain_text("Unsupported ATS")

                    unsupported_item = queue.get_by_role("listitem").filter(
                        has_text="Acme Systems \u2014 Platform Engineer"
                    )
                    expect(unsupported_item).to_contain_text("Reason: UNSUPPORTED_ATS")
                    expect(unsupported_item).to_contain_text("Question preflight: UNKNOWN")
                    expect(unsupported_item).to_contain_text("Review category: Unsupported ATS")
                    expect(unsupported_item).to_contain_text(
                        "this employer ATS has no supported question preflight for this route."
                    )
                    expect(unsupported_item).to_contain_text(
                        "Open the saved application review to inspect its route and available manual options. "
                        "Do not proceed with automated answers or submission."
                    )
                    expect(unsupported_item).not_to_contain_text("Sensitive question")

                    metadata_item = queue.get_by_role("listitem").filter(
                        has_text=f"{job_a['company']} \u2014 {job_a['title']}"
                    )
                    expect(metadata_item).to_contain_text("Reason: QUESTION_METADATA_UNAVAILABLE")
                    expect(metadata_item).to_contain_text("Question preflight: UNKNOWN")
                    expect(metadata_item).not_to_contain_text("Review category:")
                    expect(metadata_item).not_to_contain_text("Sensitive question")
                    expect(metadata_item).not_to_contain_text("Unsupported ATS")

                    expect(queue).not_to_contain_text("Stale Sensitive Role")
                    stale_auth_item = queue.get_by_role("listitem").filter(
                        has_text="Acme Systems \u2014 Stale Auth Role"
                    )
                    expect(stale_auth_item).to_contain_text("Login required")
                    expect(stale_auth_item).not_to_contain_text("Review category:")
                    expect(stale_auth_item).not_to_contain_text("Unsupported ATS")
                    expect(stale_auth_item).not_to_contain_text("UNSUPPORTED_ATS")
                    expect(stale_auth_item).not_to_contain_text("Sensitive question")

                    expect(queue).not_to_contain_text("Other Corp")
                    expect(queue).not_to_contain_text("Other Profile Role")
                    expect(queue.get_by_role("button", name="Submit", exact=False)).to_have_count(0)
                    expect(queue.get_by_role("button", name="Continue", exact=False)).to_have_count(0)
                    expect(queue.get_by_role("button", name="Save answer", exact=False)).to_have_count(0)

                    sensitive_item.get_by_role(
                        "button",
                        name=f"Review application: {job_b['title']} at {job_b['company']}",
                        exact=True,
                    ).click()
                    review = page.get_by_role("region", name="Application review", exact=True)
                    expect(review).to_contain_text(job_b["title"])
                    expect(review).to_contain_text(job_b["company"])
                    preflight_panel = page.get_by_role("region", name="ATS question preflight")
                    expect(preflight_panel).to_contain_text("UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
                    expect(preflight_panel).to_contain_text("What is your gender?")
                    self.assertEqual(
                        page.evaluate("localStorage.getItem('mjobs-selected-application:fixture')"),
                        sensitive_app_id,
                    )

                    queue_tab.click()
                    unsupported_item.get_by_role(
                        "button",
                        name="Review application: Platform Engineer at Acme Systems",
                        exact=True,
                    ).click()
                    expect(review).to_contain_text("Platform Engineer")
                    expect(review).to_contain_text("Acme Systems")
                    expect(preflight_panel).to_contain_text("UNSUPPORTED_ATS")
                    self.assertEqual(
                        page.evaluate("localStorage.getItem('mjobs-selected-application:fixture')"),
                        unsupported_app_id,
                    )

                    queue_tab.click()
                    with page.expect_response(
                        lambda response: urlsplit(response.url).path
                        == f"/profiles/other-profile/applications/{other_app_id}"
                    ) as other_response:
                        page.get_by_label("Active profile").select_option("other-profile")
                    self.assertEqual(other_response.value.status, 200)
                    self.assertEqual(
                        other_response.value.json()["question_preflight"]["reason"],
                        "UNSUPPORTED_ATS",
                    )
                    self.assertIs(
                        other_response.value.json()["question_preflight"]["is_current"], True
                    )

                    isolated_queue = page.get_by_role("region", name="Application review queue")
                    expect(isolated_queue).to_contain_text("1 known blocker")
                    other_item = isolated_queue.get_by_role("listitem").filter(
                        has_text="Other Corp \u2014 Other Profile Role"
                    )
                    expect(other_item).to_contain_text("Reason: UNSUPPORTED_ATS")
                    expect(other_item).to_contain_text("Review category: Unsupported ATS")
                    expect(isolated_queue).not_to_contain_text(job_b["company"])
                    expect(isolated_queue).not_to_contain_text("Acme Systems")
                    expect(isolated_queue).not_to_contain_text("Sensitive question")

                    self.assertEqual(unexpected, [])
                    self.assertEqual(errors, [])
                    self.assertEqual(store.applications("fixture"), before_fixture)
                    self.assertEqual(store.applications("other-profile"), before_other)
                    self.assertEqual(store.count("application_attempts"), 0)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())

    def test_all_typed_review_categories_persist_across_reload_and_profile_switch(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-typed-review-queue-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile(dict(
                PROFILE, id="other-profile", name="Other synthetic applicant",
                email="other@example.invalid",
            ))
            fixture_profile_version = store.profile("fixture")["version"]
            other_profile_version = store.profile("other-profile")["version"]

            def add_application(application_id, title, *, state="PREPARED",
                                trace=None, target="REAL", profile_id="fixture",
                                profile_version=None):
                with store.engine.begin() as connection:
                    upsert(connection, m.companies, {
                        "id": f"company-{application_id}",
                        "name": "Synthetic Company",
                        "domain": "example.invalid",
                    })
                    upsert(connection, m.jobs, {
                        "id": f"job-{application_id}",
                        "company_id": f"company-{application_id}",
                        "requisition": application_id,
                        "title": title,
                        "description": "Synthetic role",
                        "skills": [],
                        "location": "Remote",
                        "remote_type": "REMOTE",
                    })
                    upsert(connection, m.routes, {
                        "id": f"route-{application_id}",
                        "job_id": f"job-{application_id}",
                        "company_id": f"company-{application_id}",
                        "provider": "workday",
                        "tenant": "synthetic",
                        "requisition": application_id,
                        "url": f"https://jobs.example.invalid/{application_id}",
                    })
                    connection.execute(m.applications.insert().values(
                        id=application_id,
                        job_id=f"job-{application_id}",
                        route_id=f"route-{application_id}",
                        profile_id=profile_id,
                        profile_version=profile_version or fixture_profile_version,
                        state=state,
                        target=target,
                        fact_ids=[],
                        trace=trace or [],
                        created_at="2026-12-14T00:00:00Z",
                    ))
                return store.application(application_id)

            def persist_typed_preflight(application, *, result, reason,
                                        dynamic_fields=None, missing=None):
                payload = {
                    "result": result,
                    "reason": reason,
                    "observed_at": "2026-12-14T00:00:00Z",
                    "profile_version": application["profile_version"],
                    "document_version": application["document_version"],
                    "route_id": application["route_id"],
                    "provider": "workday",
                    "tenant": "synthetic",
                    "requisition": application["id"],
                    "metadata_fingerprint": "a" * 64,
                    "mappings": [],
                    "missing": missing or [],
                }
                if dynamic_fields is not None:
                    payload["dynamic_fields"] = dynamic_fields
                with store.engine.begin() as connection:
                    store._audit(
                        connection,
                        application["id"],
                        "APPLICATION_QUESTION_PREFLIGHT",
                        payload,
                    )

            login = add_application(
                "typed-login", "Typed login role", state="AUTH_REQUIRED")
            captcha = add_application(
                "typed-captcha", "Typed CAPTCHA role",
                state="USER_INTERVENTION_REQUIRED",
                trace=["CHALLENGE_DETECTED", "CAPTCHA_REQUIRED"],
            )
            unknown = add_application("typed-unknown", "Typed unknown question role")
            sensitive = add_application("typed-sensitive", "Typed sensitive role")
            low = add_application("typed-low", "Typed low-confidence role")
            unsupported = add_application(
                "typed-unsupported", "Typed unsupported ATS role")
            ambiguous = add_application(
                "typed-ambiguous", "Typed ambiguous submission role",
                state="SUBMISSION_UNCONFIRMED",
            )
            document = add_application(
                "typed-document", "Typed document validation role")
            add_application(
                "other-typed", "Other profile typed role",
                state="AUTH_REQUIRED", profile_id="other-profile",
                profile_version=other_profile_version,
            )
            persist_typed_preflight(
                unknown, result="UNKNOWN", reason="QUESTION_METADATA_UNAVAILABLE")
            persist_typed_preflight(
                sensitive, result="UNKNOWN",
                reason="UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                missing=[{
                    "question_id": "authorization",
                    "question": "Are you legally authorized to work?",
                }],
            )
            persist_typed_preflight(
                low, result="PASS", reason=None,
                dynamic_fields=[{
                    "field_id": "gender",
                    "label": "Synthetic ambiguous field",
                    "supported": False,
                    "manual_review_required": True,
                    "ambiguous": True,
                    "sensitivity": "SENSITIVE",
                }],
            )
            persist_typed_preflight(
                unsupported, result="UNKNOWN", reason="UNSUPPORTED_ATS")
            with store.engine.begin() as connection:
                upsert(connection, m.documents, {
                    "id": "typed-document-resume-1",
                    "application_id": document["id"],
                    "kind": "resume",
                    "version": document["document_version"],
                    "profile_version": document["profile_version"],
                    "files": {},
                    "fact_ids": [],
                    "sha256": {},
                    "template": "verified-facts-v1",
                    "created_at": "2026-12-14T00:00:00Z",
                    "generation_model": None,
                    "generation_context": {},
                })

            before_fixture = store.applications("fixture")
            before_other = store.applications("other-profile")
            before_attempts = store.count("application_attempts")
            app = create_app(
                store,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(
                target=run_owned_browser_server,
                args=(server,),
                kwargs={"sockets": [sock]},
                daemon=True,
            )
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Typed review queue fixture API did not start")
                    time.sleep(0.02)

                unexpected, errors = [], []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(service_workers="block")

                    def reads_only(route):
                        request = route.request
                        if (
                            urlsplit(request.url).netloc != urlsplit(origin).netloc
                            or request.method not in {"GET", "HEAD", "OPTIONS"}
                        ):
                            unexpected.append((request.method, request.url))
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", reads_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.get_by_label("Active profile").select_option("fixture")
                    page.get_by_role("button", name="Review Queue", exact=False).click()
                    queue = page.get_by_role(
                        "region", name="Application review queue")
                    expect(queue).to_contain_text("8 known blockers")
                    expectations = {
                        "Typed login role": ("Login required", "AUTH_REQUIRED"),
                        "Typed CAPTCHA role": (
                            "CAPTCHA needs your attention", "CAPTCHA_REQUIRED"),
                        "Typed unknown question role": (
                            "Unknown question", "QUESTION_METADATA_UNAVAILABLE"),
                        "Typed sensitive role": (
                            "Sensitive question",
                            "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION",
                        ),
                        "Typed low-confidence role": (
                            "Low-confidence field", "Synthetic ambiguous field"),
                        "Typed unsupported ATS role": (
                            "Unsupported ATS", "UNSUPPORTED_ATS"),
                        "Typed ambiguous submission role": (
                            "Submission result is unconfirmed",
                            "SUBMISSION_UNCONFIRMED",
                        ),
                        "Typed document validation role": (
                            "Document validation", "no validated claim record"),
                    }
                    for title, (category, explanation) in expectations.items():
                        item = queue.get_by_role("listitem").filter(
                            has_text=f"Synthetic Company — {title}")
                        prefix = (
                            "Typed review"
                            if category in {"Login required", "Unknown question"}
                            else "Review category"
                        )
                        expect(item).to_contain_text(f"{prefix}: {category}")
                        expect(item).to_contain_text(explanation)
                        expect(item.get_by_role(
                            "button", name="Review application", exact=False
                        )).to_have_count(1)
                    expect(queue.get_by_role(
                        "button", name="Submit", exact=False)).to_have_count(0)
                    expect(queue.get_by_role(
                        "button", name="Continue", exact=False)).to_have_count(0)
                    expect(queue).not_to_contain_text("Other profile typed role")

                    queue.get_by_role("listitem").filter(
                        has_text="Synthetic Company — Typed sensitive role"
                    ).get_by_role(
                        "button", name="Review application", exact=False
                    ).click()
                    expect(page.get_by_role(
                        "region", name="Application review", exact=True
                    )).to_contain_text("Typed sensitive role")

                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role(
                        "button", name="Review Queue", exact=False).click()
                    persisted = page.get_by_role(
                        "region", name="Application review queue")
                    expect(persisted).to_contain_text("8 known blockers")
                    expect(persisted).to_contain_text("Low-confidence field")
                    expect(persisted).to_contain_text("Document validation")

                    page.get_by_label("Active profile").select_option("other-profile")
                    isolated = page.get_by_role(
                        "region", name="Application review queue")
                    expect(isolated).to_contain_text("1 known blocker")
                    expect(isolated).to_contain_text("Other profile typed role")
                    expect(isolated).not_to_contain_text("Typed sensitive role")
                    expect(isolated).not_to_contain_text("Synthetic Company — Typed")

                    self.assertEqual(unexpected, [])
                    self.assertEqual(errors, [])
                    self.assertEqual(store.applications("fixture"), before_fixture)
                    self.assertEqual(store.applications("other-profile"), before_other)
                    self.assertEqual(store.count("application_attempts"), before_attempts)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())
