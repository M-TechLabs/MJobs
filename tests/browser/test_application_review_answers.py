"""Connected local-browser acceptance for manually reviewed application answers."""
from copy import deepcopy
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.preflight import latest_preflight, persist_preflight
from services.applications.mock_adapter import apply_mock
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


ROOT = Path(__file__).resolve().parents[2]
QUESTION_ID = "fixture_question"
QUESTION = "Approved fixture answer"
SENSITIVE_QUESTION_ID = "legal-authorization-review"
SENSITIVE_QUESTION = "Are you legally authorized to work in the United States?"
MANUAL_ANSWER = "Controlled fictional test application."
CONCURRENT_ANSWER_ID = "concurrent-version-change"


class ReprepareNoticeBrowserTests(unittest.TestCase):
    def test_reprepare_notice_requires_visible_unique_app_level_status(self):
        from cli.ui_e2e import assert_reprepare_notice

        instruction = "Run a local dry run to create a fresh ATS question preflight"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                context.route("**/*", lambda route: route.abort())
                page = context.new_page()
                global_notice = (
                    '<div class="notice" role="status">Current application documents are revision 6. '
                    + instruction + ' for this revision. Nothing was submitted.</div>'
                )
                question_hint = '<section><p role="status">' + instruction + ' before resuming.</p></section>'
                page.set_content("<main>" + global_notice + question_hint + "</main>")
                expect(page.get_by_role("status").filter(has_text=instruction)).to_have_count(2)
                assert_reprepare_notice(page)

                # A per-question hint alone must not satisfy the application-level gate.
                page.set_content("<main>" + question_hint + "</main>")
                with self.assertRaises(AssertionError):
                    assert_reprepare_notice(page)

                # Neither a hidden global notice nor an ambiguous duplicate may pass.
                page.set_content("<main><div hidden>" + global_notice + "</div>" + question_hint + "</main>")
                with self.assertRaises(AssertionError):
                    assert_reprepare_notice(page)
                page.set_content("<main>" + global_notice + global_notice + question_hint + "</main>")
                with self.assertRaises(AssertionError):
                    assert_reprepare_notice(page)
            finally:
                browser.close()


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationReviewAnswersBrowserTests(unittest.TestCase):
    def test_reviewed_answer_requires_persisted_save_and_isolated_readback(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-reviewed-answer-browser-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            profile = deepcopy(PROFILE)
            profile["answers"] = [
                {"id": "synthetic-country", "question": "Country",
                 "text": "United States", "source": "User-reviewed fixture",
                 "verified": True, "user_approved": True, "confidence": 95},
                {"id": "synthetic-remote", "question": "Remote role",
                 "text": "yes", "source": "User-reviewed fixture",
                 "verified": True, "user_approved": True, "confidence": 95},
                {"id": "synthetic-fixture-answer", "question": "Approved fixture answer",
                 "text": "Controlled fictional test application.",
                 "source": "User-reviewed fixture", "verified": True,
                 "user_approved": True, "confidence": 95},
            ]
            store.save_profile(profile)
            other_profile = deepcopy(PROFILE)
            other_profile.update(id="other-profile", name="Other synthetic applicant",
                                 email="other@example.invalid", answers=[])
            store.save_profile(other_profile)

            fixture_context = fixture_server()
            fixture = fixture_context.__enter__()
            self.addCleanup(fixture_context.__exit__, None, None, None)
            discover(store, fixture, "fixture")
            discover(store, fixture, "other-profile")
            job = next(row for row in store.jobs("fixture") if row["requisition"] == "B")
            other_job = next(row for row in store.jobs("other-profile")
                             if row["requisition"] == "B")
            self.assertEqual(job["id"], other_job["id"])
            application_ids = {
                "fixture": prepare(store, job["id"], "fixture", root,
                                    tailor_resume=True, include_resume_contact=True,
                                    cover_letter_style="warm", cover_letter_length="detailed"),
                "other-profile": prepare(store, other_job["id"], "other-profile", root),
            }
            for profile_id, application_id in application_ids.items():
                application = store.application(application_id)
                persist_preflight(store, application_id, {
                    "result": "FAIL", "reason": "UNRESOLVED_REQUIRED_QUESTIONS",
                    "observed_at": "2026-10-09T00:00:00Z",
                    "profile_version": application["profile_version"],
                    "document_version": application["document_version"],
                    "route_id": application["route_id"],
                    "provider": "mock-ats", "tenant": "example", "requisition": "B",
                    "metadata_fingerprint": "b" * 64, "mappings": [],
                    "missing": [
                        {"question_id": QUESTION_ID, "question": QUESTION,
                         "fact_ids": [], "answer_ids": [], "profile_paths": [],
                         "document_kinds": []},
                        {"question_id": SENSITIVE_QUESTION_ID,
                         "question": SENSITIVE_QUESTION,
                         "fact_ids": [], "answer_ids": [], "profile_paths": [],
                         "document_kinds": []},
                    ],
                })
            applications_before = [store.application(identifier)
                                   for identifier in application_ids.values()]
            documents_before = store.count("documents")
            app = create_app(store, fixture, root, operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", access_log=False))
            def serve_isolated_api():
                with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                    runner.run(server.serve(sockets=[sock]))
            thread = threading.Thread(target=serve_isolated_api, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            external, errors, writes = [], [], []
            try:
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated application review API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1365, "height": 950})
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    def record_write(request):
                        if request.method in {"PUT", "POST"}:
                            writes.append((request.method, urlsplit(request.url).path))
                    page.on("request", record_write)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Review Queue", exact=False).click()
                    queue = page.get_by_role("region", name="Application review queue")
                    queue.get_by_role("button", name=(
                        f"Review application: {job['title']} at {job['company']}"
                    )).click()
                    preflight = page.get_by_role("region", name="ATS question preflight")
                    unresolved = preflight.get_by_role(
                        "list", name="Unresolved required questions")
                    question_row = unresolved.locator("li").filter(has_text=QUESTION)
                    question_row.get_by_role(
                        "button", name="Review this question", exact=True).click()
                    editor = page.get_by_role(
                        "region", name="Application answers", exact=True).get_by_role(
                            "group", name="Question 1")
                    expect(editor.get_by_role(
                        "textbox", name="Employer question", exact=True)).to_have_value(QUESTION)
                    answer = editor.get_by_role("textbox", name="Answer", exact=True)
                    expect(answer).to_have_value("")
                    bank_button = editor.get_by_role(
                        "button", name="Save to Answer Bank", exact=True)
                    expect(bank_button).to_be_disabled()
                    profile_before = deepcopy(store.profile("fixture"))
                    answer.fill(MANUAL_ANSWER)
                    editor.get_by_label(
                        "I reviewed this exact answer for this job", exact=True).check()
                    self.assertEqual(writes, [])
                    self.assertEqual(store.profile("fixture"), profile_before)
                    expect(bank_button).to_be_enabled()
                    bank_button.click()
                    confirmation = editor.locator(
                        '[aria-label="Answer Bank confirmation for question 1"]')
                    confirm_save = confirmation.get_by_role(
                        "button", name="Confirm and save to Answer Bank", exact=True)
                    expect(confirm_save).to_be_disabled()
                    confirmation.get_by_label(
                        "I confirm this answer is accurate and may be suggested for review",
                        exact=True).check()
                    expect(confirm_save).to_be_enabled()
                    self.assertEqual(writes, [])
                    with page.expect_response(lambda response:
                            response.request.method == "PUT"
                            and urlsplit(response.url).path == "/profiles") as saved_response:
                        confirm_save.click()
                    self.assertEqual(saved_response.value.status, 200)
                    saved_profile = store.profile("fixture")
                    persisted = next(item for item in saved_profile["answers"]
                                     if item.get("question") == QUESTION)
                    self.assertEqual(persisted["text"], MANUAL_ANSWER)
                    self.assertTrue(persisted["verified"])
                    self.assertTrue(persisted["user_approved"])
                    expect(page.get_by_role("status").filter(
                        has_text="Reviewed answer saved")).to_contain_text(
                            "Reviewed answer saved to this profile's Answer Bank")
                    self.assertEqual(sum(method == "PUT" and path == "/profiles"
                                         for method, path in writes), 1)

                    # Profile-scoped read route and separate profile isolation.
                    readback = page.request.get(
                        f"{origin}/profiles/fixture/applications/"
                        f"{application_ids['fixture']}/answers")
                    self.assertEqual(readback.status, 200)
                    self.assertTrue(any(
                        item.get("question") == QUESTION
                        and item.get("text") == MANUAL_ANSWER
                        for item in readback.json()["answers"]))
                    self.assertFalse(any(item.get("text") == MANUAL_ANSWER
                                         for item in store.profile("other-profile")["answers"]))
                    settings = page.request.get(f"{origin}/settings")
                    self.assertFalse(settings.json()["external_submission_enabled"])

                    # Repreparing records a new revision but never auto-resumes
                    # or reuses the saved answer: the old preflight goes stale.
                    old_document_version = store.application(
                        application_ids["fixture"])["document_version"]
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and urlsplit(response.url).path.endswith("/reprepare")) as reprepare:
                        page.get_by_role("button", name="Resume and prepare current revision").click()
                    self.assertEqual(reprepare.value.status, 200, reprepare.value.text())
                    prepared = reprepare.value.json()
                    self.assertEqual(prepared["profile_version"], saved_profile["version"])
                    self.assertEqual(prepared["document_version"], old_document_version + 1)
                    self.assertFalse(prepared["question_preflight"]["is_current"])
                    expect(page.locator("main > .notice[role=status]").filter(
                        has_text="Current application documents are revision")).to_contain_text(
                            "Run a local dry run to create a fresh ATS question preflight")
                    with patch("services.applications.mock_adapter.sync_playwright") as mock_browser:
                        fresh_run = apply_mock(store, application_ids["fixture"], fixture, root,
                                               request_id="fresh-current-revision-before-answer-resume")
                    mock_browser.assert_not_called()
                    self.assertEqual(fresh_run["state"], "REVIEW_REQUIRED")
                    self.assertIsNone(fresh_run["confirmation"])
                    fresh_preflight = latest_preflight(store, application_ids["fixture"])
                    self.assertTrue(fresh_preflight["is_current"])
                    self.assertNotEqual(fresh_preflight["result"], "PASS")
                    self.assertTrue(all(row["review_required"] is True
                                        for row in fresh_preflight.get("answer_review", [])))
                    self.assertEqual(store.count("application_attempts"), 0)
                    self.assertFalse(any(path.endswith("/answer-review-resumes")
                                         for _, path in writes))
                    expect(page.get_by_role("region", name="Application answers", exact=True)
                           .get_by_role("group", name="Question 1")
                           .get_by_role("textbox", name="Answer", exact=True)).to_have_value(
                               MANUAL_ANSWER)
                    refused = page.request.post(
                        f"{origin}/profiles/fixture/applications/"
                        f"{application_ids['fixture']}/answer-review-resumes",
                        data={"request_id": "answer-review-refused", "question_id": QUESTION_ID,
                              "question_fingerprint": "a" * 64, "form_fingerprint": "b" * 64,
                              "answer_id": persisted["id"],
                              "expected_profile_version": saved_profile["version"]})
                    self.assertIn(refused.status, {404, 409, 422})
                    self.assertEqual(store.application(application_ids["fixture"])["state"],
                                     "REVIEW_REQUIRED")
                    self.assertEqual(store.count("application_attempts"), 0)

                    # A different profile sees no answer from the first profile,
                    # and sensitive prompts cannot be promoted to the bank.
                    page.get_by_label("Active profile", exact=True).select_option("other-profile")
                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                        "button", name="Review Queue", exact=False).click()
                    other_queue = page.get_by_role("region", name="Application review queue")
                    other_queue.get_by_role("button", name=(
                        f"Review application: {other_job['title']} at {other_job['company']}"
                    )).click()
                    other_preflight = page.get_by_role("region", name="ATS question preflight")
                    other_unresolved = other_preflight.get_by_role(
                        "list", name="Unresolved required questions")
                    sensitive_row = other_unresolved.locator("li").filter(
                        has_text=SENSITIVE_QUESTION)
                    sensitive_row.get_by_role(
                        "button", name="Review this question", exact=True).click()
                    sensitive_editor = page.get_by_role(
                        "region", name="Application answers", exact=True).get_by_role(
                            "group", name="Question 1", exact=True)
                    expect(sensitive_editor).to_contain_text(
                        "Sensitive or legal question: enter your answer for this application.")
                    sensitive_editor.get_by_role(
                        "textbox", name="Answer", exact=True).fill("Synthetic application-only answer")
                    sensitive_editor.get_by_label(
                        "I reviewed this exact answer for this job", exact=True).check()
                    expect(sensitive_editor.get_by_role(
                        "button", name="Save to Answer Bank", exact=True)).to_have_count(0)
                    self.assertFalse(any(item.get("text") == "Synthetic application-only answer"
                                         for item in store.profile("other-profile")["answers"]))
                    self.assertFalse(external, external)
                    self.assertFalse(errors, errors)
                    self.assertEqual(store.application(applications_before[0]["id"])["state"],
                                     "REVIEW_REQUIRED")
                    self.assertEqual(store.count("application_attempts"), 0)
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated application review server must stop")


if __name__ == "__main__":
    unittest.main()
