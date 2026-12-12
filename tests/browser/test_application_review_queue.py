"""Connected browser acceptance for actionable unresolved application questions."""
import asyncio
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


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
                "question": "Describe your experience managing Azure subscriptions at work.",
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
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True)).to_be_visible()
                    answer_review.get_by_label("Answer bank confidence (%)", exact=True).fill("88")
                    answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True).check()
                    answer_review.get_by_role("textbox", name="Answer", exact=True).fill(
                        "A revised synthetic answer requires a fresh review and reuse confirmation.")
                    expect(answer_review.get_by_label("I reviewed this exact answer for this job")).not_to_be_checked()
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True)).not_to_be_checked()
                    expect(answer_review.get_by_role("button", name="Confirm and save to Answer Bank")).to_be_disabled()
                    answer_review.get_by_role("textbox", name="Answer", exact=True).fill(
                        "In a synthetic lab, I managed Azure subscriptions and reviewed access scopes.")
                    answer_review.get_by_label("I reviewed this exact answer for this job").check()
                    answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True).check()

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
                    expect(answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True)).not_to_be_checked()
                    expect(answer_review.get_by_role("button", name="Confirm and save to Answer Bank")).to_be_disabled()
                    answer_review.get_by_label("Answer bank confidence (%)", exact=True).fill("88")
                    answer_review.get_by_label("I confirm this answer is accurate and may be reused", exact=True).check()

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
                    page.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                        "button", name=job["title"], exact=False).click()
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
