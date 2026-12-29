"""Connected browser proof for requirement, cover-letter, and answer AI consumers.

Only a local in-process stand-in provider is used. No real model or network
provider is contacted, and no claim is made about real model behavior.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


ROOT = Path(__file__).resolve().parents[2]


class _StandInProvider:
    """Local deterministic model stand-in; records task and model routing."""

    name = "openai"
    capabilities = ProviderCapabilities(
        text_generation=True, structured_output=True,
    )

    def __init__(self, calls):
        self.calls = calls

    def generate(self, *, task: str, model: str | None, prompt: str,
                 timeout_seconds: float, response_schema=None,
                 cancellation_event=None):
        self.calls.append({
            "task": task, "model": model, "prompt": prompt,
            "timeout_seconds": timeout_seconds,
            "response_schema": response_schema,
        })
        if task == "requirement_extraction":
            return json.dumps({"items": [
                {"skill": "Windows Server", "strength": "PREFERRED"},
                {"skill": "Active Directory", "strength": "REQUIRED"},
                {"skill": "Docker", "strength": "REQUIRED"},
            ]})
        if task == "cover_letters":
            return json.dumps({"fact_ids": ["sql"]})
        if task == "free_form_answers":
            return json.dumps({
                "answer": "Synthetic AI draft grounded only in approved facts.",
                "cited_fact_ids": ["python", "sql"],
            })
        raise AssertionError(f"Unexpected synthetic task: {task}")


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AITaskConsumerBrowserTests(unittest.TestCase):
    def test_three_consumers_use_configured_task_model_with_local_stand_in(self):
        calls = []
        provider = _StandInProvider(calls)

        class StandInRouter(AITaskRouter):
            def __init__(self, configuration):
                super().__init__(
                    configuration,
                    provider_factory=lambda _name: provider,
                )

        with tempfile.TemporaryDirectory(prefix="mjobs-ai-task-consumers-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'consumers.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            store.save_profile(dict(
                PROFILE, id="other", name="Other Profile",
                email="other@example.test", answers=[],
            ))
            store.save_ai_task_settings("fixture", {
                "requirement_extraction": {
                    "provider": "openai", "model": "synthetic-requirement",
                },
                "cover_letters": {
                    "provider": "openai", "model": "synthetic-cover",
                },
                "free_form_answers": {
                    "provider": "openai", "model": "synthetic-answer",
                },
            })
            with fixture_server() as origin:
                discover(store, origin, "fixture")
                discover(store, origin, "other")
            job = next(row for row in store.jobs("fixture")
                       if row["requisition"] == "B")
            verify_job_company(store, job)
            application_id = prepare(store, job["id"], "fixture", root)
            prepare(store, job["id"], "other", root)

            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="error", timeout_graceful_shutdown=5,
            ))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external, page_errors = [], []
            browser = context = None
            try:
                with patch(
                    "services.discovery.manual_capture.AITaskRouter", StandInRouter,
                ), patch(
                    "apps.api.cover_letter_preview.AITaskRouter", StandInRouter,
                ), patch(
                    "apps.api.application_answer_matching.AITaskRouter", StandInRouter,
                ):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Synthetic AI consumer API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context(
                            viewport={"width": 1280, "height": 900},
                        )
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture')")

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        def execute_rescore(route):
                            response = route.fetch()
                            operation_id = response.json()["operation_id"]
                            with patch.dict(
                                "os.environ",
                                MJOBS_DATABASE_URL=store.url,
                                MJOBS_OPERATION_MODE="FIXTURE",
                                MJOBS_OUTPUT_DIR=str(root),
                            ):
                                from workers.tasks import execute_operation
                                result = execute_operation(operation_id)
                            self.assertEqual(result["status"], "COMPLETED", result)
                            route.fulfill(response=response)

                        context.route("**/*", local_only)
                        context.route("**/matches", execute_rescore)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value(
                            "fixture")

                        # 1. Requirement extraction runs during manual capture.
                        navigate_to_tab(page, "Jobs")
                        page.get_by_role("button", name="Capture a job", exact=True).first.click()
                        page.get_by_role("textbox", name="Job title", exact=True).fill(
                            "Systems Administrator")
                        page.get_by_role("textbox", name="Company", exact=True).fill(
                            "Synthetic Requirement Company")
                        page.get_by_label("Job description", exact=True).fill(
                            "Required: Windows Server. Preferred: Active Directory. "
                            "Docker is used by the team.")
                        page.get_by_label("Job reference URL", exact=True).fill(
                            "https://jobs.example.test/ai-task-consumers/requirement")
                        with page.expect_response(
                            lambda response: response.url == origin + "/jobs/manual"
                            and response.request.method == "POST"
                        ) as captured:
                            page.get_by_role(
                                "button", name="Save captured job", exact=True).click()
                        self.assertEqual(captured.value.status, 201)
                        page.locator(".job-card").filter(
                            has_text="Systems Administrator").click()
                        strengths = page.locator(".job-detail").get_by_role(
                            "list", name="Skill match explanation")
                        expect(strengths).to_contain_text("Windows Server — REQUIRED")
                        expect(strengths).to_contain_text("Active Directory — PREFERRED")
                        expect(strengths).to_contain_text("Docker — UNKNOWN")
                        requirement_calls = [
                            call for call in calls
                            if call["task"] == "requirement_extraction"
                        ]
                        self.assertEqual(len(requirement_calls), 1)
                        self.assertEqual(
                            requirement_calls[0]["model"], "synthetic-requirement")

                        # 2. Cover-letter preview uses the configured task to
                        # select among already-approved relevant facts.
                        page.locator(".job-card").filter(has_text="Data Engineer").click()
                        preview_region = page.get_by_role(
                            "region", name="Cover letter review preview", exact=True)
                        expect(preview_region).to_be_visible()
                        with page.expect_response(
                            lambda response: response.request.method == "POST"
                            and response.url.endswith(
                                f"/profiles/fixture/jobs/{job['id']}/cover-letter-preview")
                        ) as preview_response:
                            preview_region.get_by_role(
                                "button", name="Preview cover letter", exact=True).click()
                        self.assertEqual(preview_response.value.status, 200)
                        preview_payload = preview_response.value.json()
                        self.assertEqual(preview_payload["ai_task"]["status"], "READY")
                        self.assertEqual(
                            preview_payload["ai_task"]["selected_fact_ids"], ["sql"])
                        sources = preview_region.get_by_role(
                            "region", name="Approved fact sources", exact=True)
                        expect(sources).to_contain_text("sql: SQL")
                        expect(sources).not_to_contain_text("python")
                        cover_calls = [
                            call for call in calls if call["task"] == "cover_letters"
                        ]
                        self.assertEqual(len(cover_calls), 1)
                        self.assertEqual(cover_calls[0]["model"], "synthetic-cover")

                        # 3. Free-form answer drafting is explicit, review-gated,
                        # and never saves or approves the generated draft.
                        navigate_to_tab(page, "Applications")
                        page.locator(".job-card").filter(
                            has_text="Data Engineer").first.click()
                        answers_region = page.get_by_role(
                            "region", name="Application answers", exact=True)
                        expect(answers_region).to_be_visible()
                        profile_before = store.profile("fixture")
                        answers_region.get_by_role(
                            "button", name="Add question", exact=True).click()
                        question = answers_region.get_by_role(
                            "group", name="Question 1")
                        question.get_by_label("Employer question", exact=True).fill(
                            "Have you used Python and SQL?")
                        with page.expect_response(
                            lambda response: response.request.method == "POST"
                            and response.url.endswith(
                                f"/profiles/fixture/applications/{application_id}/answers/match")
                        ) as draft_response:
                            question.get_by_role(
                                "button", name="Draft answer with AI",
                                exact=True).click()
                        self.assertEqual(draft_response.value.status, 200)
                        draft_payload = draft_response.value.json()
                        self.assertEqual(draft_payload["ai_draft_status"], "READY")
                        draft = draft_payload["ai_draft"]
                        self.assertEqual(draft["task"], "free_form_answers")
                        self.assertEqual(draft["model"], "synthetic-answer")
                        self.assertEqual(draft["cited_fact_ids"], ["python", "sql"])
                        self.assertIs(draft["review_required"], True)
                        self.assertIs(draft["saved"], False)
                        self.assertIs(draft["approved"], False)
                        ai_region = question.get_by_role(
                            "region", name="AI answer draft", exact=True)
                        expect(ai_region).to_contain_text(
                            "Synthetic AI draft grounded only in approved facts.")
                        expect(ai_region).to_contain_text("python, sql")
                        answer_box = question.get_by_role(
                            "textbox", name="Answer", exact=True)
                        review_box = question.get_by_label(
                            "I reviewed this exact answer for this job", exact=True)
                        export_button = answers_region.get_by_role(
                            "button", name="Save reviewed answers and export TXT",
                            exact=True)
                        expect(answer_box).to_have_value("")
                        expect(review_box).not_to_be_checked()
                        expect(export_button).to_be_disabled()
                        self.assertEqual(store.profile("fixture"), profile_before)

                        ai_region.get_by_role(
                            "button", name="Use AI draft (review required)",
                            exact=True).click()
                        expect(answer_box).to_have_value(
                            "Synthetic AI draft grounded only in approved facts.")
                        expect(review_box).not_to_be_checked()
                        expect(export_button).to_be_disabled()
                        self.assertEqual(store.profile("fixture"), profile_before)
                        answer_calls = [
                            call for call in calls
                            if call["task"] == "free_form_answers"
                        ]
                        self.assertEqual(len(answer_calls), 1)
                        self.assertEqual(answer_calls[0]["model"], "synthetic-answer")
                        self.assertEqual(external, [])
                        self.assertEqual(page_errors, [])
            finally:
                for resource in (context, browser):
                    if resource is not None:
                        try:
                            resource.close()
                        except Exception:
                            pass
                server.should_exit = True
                if thread.is_alive():
                    thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(),
                                 "Synthetic AI consumer API must stop")


if __name__ == "__main__":
    unittest.main()
