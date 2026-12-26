"""Connected browser acceptance for durable, profile-isolated AI task settings."""
import copy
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

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.ai.consumer import AIJobEvaluation
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from tests.ai_processing_fixture import with_ai_processing
from tests.integration.test_spine import PROFILE
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]


def populated_telemetry_summary(model):
    return {
        "status": "AVAILABLE", "profile_id": "fixture", "total_calls": 1,
        "successful_calls": 0, "failed_calls": 1, "total_prompt_tokens": 12,
        "total_completion_tokens": 8, "total_tokens": 20, "total_cost_usd": 0.0123,
        "unknown_usage_calls": 0, "unknown_cost_calls": 0,
        "by_provider": {"ollama": {
            "provider": "ollama", "active_concurrency": 1, "concurrency_limit": 2,
            "total_calls": 1, "total_tokens": 20, "total_cost_usd": 0.0123, "error_rate": 1,
        }},
        "by_task": {"job_scoring": {
            "total_calls": 1, "successful_calls": 0, "failed_calls": 1,
            "total_prompt_tokens": 12, "total_completion_tokens": 8,
            "total_tokens": 20, "total_cost_usd": 0.0123, "avg_latency_ms": 42,
        }},
        "recent_attempts": [{
            "attempt_id": "synthetic-attempt", "task": "job_scoring", "provider": "ollama",
            "model": model, "latency_ms": 42, "status": "FALLBACK", "request_sent": True,
            "prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20,
            "estimated_cost": 0.0123, "fallback_reason": "PROVIDER_TEMPORARILY_UNAVAILABLE",
            "timestamp_utc": "2026-12-25T00:00:00Z",
        }],
    }


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AITaskSettingsBrowserTests(unittest.TestCase):
    @patch("apps.api.main.AITaskRouter.generate_structured",
           return_value=AIJobEvaluation(
               category="REVIEW", rationale="Check the listed infrastructure duties."))
    def test_settings_save_reload_and_remain_isolated_between_profiles(self,
                                                                      mock_generate_structured):
        with tempfile.TemporaryDirectory(prefix="mjobs-ai-task-settings-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'settings.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            first = with_ai_processing(PROFILE)
            second = with_ai_processing(PROFILE)
            second.update(id="other-profile", name="Other Profile", email="other@example.test")
            store.save_profile(first)
            store.save_profile(second)
            for index, description in enumerate(("Python SQL", "Terraform")):
                capture_manual_job(store, {
                    "request_id": f"browser-cost-plan-{index}",
                    "title": f"Synthetic role {index}",
                    "company": "Synthetic Company",
                    "description": description,
                    "reference_url": f"https://jobs.example.test/role-{index}",
                    "application_url": f"https://apply.example.test/role-{index}",
                    "source_details": {},
                })
            recalculate(store, "fixture")

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="PERSONAL"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            try:
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated task-settings API did not start")
                    time.sleep(0.02)

                external, errors, prepared_requests = [], [], []
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1280, "height": 900})

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    def unavailable_other_profile_policy(route):
                        route.fulfill(status=503, json={"detail": "synthetic settings outage"})

                    def synthetic_application_preparation(route):
                        if route.request.method == "POST" and urlsplit(route.request.url).path == "/applications":
                            route.fulfill(status=202, json={
                                "operation_id": "synthetic-reviewed-preparation"})
                        else:
                            route.continue_()

                    context.route("**/profiles/other-profile/ai-cost-policy",
                                  unavailable_other_profile_policy)
                    context.route("**/applications", synthetic_application_preparation)
                    context.route("**/operations/synthetic-reviewed-preparation",
                                  lambda route: route.fulfill(status=200, json={
                                      "id": "synthetic-reviewed-preparation", "kind": "PREPARE",
                                      "state": "COMPLETED", "error": None, "attempt_count": 1,
                                      "cancel_requested": False, "updated_at": "synthetic",
                                  }))
                    page = context.new_page()
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("request", lambda request: prepared_requests.append(json.loads(request.post_data))
                            if request.method == "POST" and urlsplit(request.url).path == "/applications"
                            else None)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.locator("#active-profile").select_option("fixture")
                    navigate_to_tab(page, "AI Settings")
                    panel = page.get_by_role("region", name="AI task settings")
                    expect(panel).to_be_visible()
                    self.assertEqual(panel.locator(".ai-task-settings fieldset").count(), 7)
                    fallback_panel = panel.get_by_role("region", name="No-AI fallback modes")
                    expect(fallback_panel.locator("li")).to_have_count(7)
                    expect(fallback_panel.locator('[aria-label="Job scoring no-AI behavior"]')).to_contain_text(
                        "DETERMINISTIC")
                    expect(fallback_panel.locator('[aria-label="Resume tailoring no-AI behavior"]')).to_contain_text(
                        "do not add or rephrase claims")
                    expect(fallback_panel.locator('[aria-label="Free-form answers no-AI behavior"]')).to_contain_text(
                        "UNAVAILABLE")
                    provider = panel.get_by_label("Job scoring provider", exact=True)
                    model = panel.get_by_label("Job scoring model", exact=True)
                    expect(provider).to_have_value("disabled")
                    expect(model).to_be_disabled()
                    provider.select_option("ollama")
                    model.fill("llama3.2:3b")
                    panel.get_by_label("Resume tailoring provider", exact=True).select_option("ollama")
                    panel.get_by_label("Resume tailoring model", exact=True).fill("qwen2.5:3b")
                    panel.get_by_role("button", name="Save AI task settings", exact=True).click()
                    expect(page.get_by_role("status").filter(
                        has_text="AI task settings saved for this profile.")).to_be_visible()

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "AI Settings")
                    panel = page.get_by_role("region", name="AI task settings")
                    expect(panel.get_by_label("Job scoring provider", exact=True)).to_have_value("ollama")
                    expect(panel.get_by_label("Job scoring model", exact=True)).to_have_value("llama3.2:3b")
                    expect(panel.get_by_label("Resume tailoring provider", exact=True)).to_have_value("ollama")
                    expect(panel.get_by_label("Resume tailoring model", exact=True)).to_have_value("qwen2.5:3b")

                    cost_panel = page.get_by_role("region", name="AI cost controls")
                    expect(cost_panel).to_be_visible()
                    expect(cost_panel.get_by_label("Minimum deterministic score", exact=True)).to_have_value("75")
                    cost_panel.get_by_label("Minimum deterministic score", exact=True).fill("50")
                    cost_panel.get_by_label("Maximum jobs scanned", exact=True).fill("100")
                    cost_panel.get_by_label("Maximum AI candidates", exact=True).fill("1")
                    expect(cost_panel.get_by_label("Maximum document candidates", exact=True)).to_have_value("1")
                    cost_panel.get_by_role("button", name="Save AI cost policy", exact=True).click()
                    expect(page.get_by_role("status").filter(
                        has_text="AI cost policy saved for this profile.")).to_be_visible()
                    cost_panel.get_by_role("button", name="Preview AI work plan", exact=True).click()
                    expect(cost_panel.get_by_text(
                        "2 jobs scanned · 1 eligible · 1 AI candidate · 0 reviewed-document candidates",
                        exact=True)).to_be_visible()
                    expect(cost_panel.get_by_text(
                        "Evaluation runs only after you request it", exact=False)).to_be_visible()

                    cost_panel.get_by_role("button", name="Evaluate planned AI candidates", exact=True).click()
                    durable_panel = page.get_by_role('region', name='Durable AI evaluations')
                    expect(durable_panel).to_contain_text('QUEUED')
                    self.assertEqual(mock_generate_structured.call_count, 0)
                    page.reload(wait_until='domcontentloaded')
                    navigate_to_tab(page, "AI Settings")
                    expect(durable_panel).to_contain_text('QUEUED')
                    from sqlalchemy import select
                    from packages.persistence import models as m
                    from workers.tasks import execute_operation
                    with store.engine.connect() as connection:
                        operation_id = connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == 'AI_EVALUATE_QUEUED')).scalar_one()
                    with patch.dict(os.environ, {'MJOBS_DATABASE_URL': str(store.engine.url),
                                                 'MJOBS_OPERATION_MODE': 'PERSONAL'}):
                        self.assertEqual(execute_operation(operation_id)['status'], 'COMPLETED')
                    evaluations = page.get_by_role("region", name="AI evaluation results")
                    expect(evaluations).to_be_visible()
                    expect(evaluations.get_by_role("status")).to_have_text(
                        "1 candidates evaluated. These advisory results do not change deterministic matches. 0 documents created.")
                    expect(evaluations.locator("article")).to_have_count(1)
                    expect(evaluations.locator("article h4")).to_contain_text("Synthetic role")
                    expect(evaluations.locator("article h4")).to_contain_text("Synthetic Company")
                    expect(evaluations.locator("article").get_by_text("REVIEW", exact=True)).to_be_visible()
                    expect(evaluations.locator("article").get_by_text(
                        "Check the listed infrastructure duties.", exact=False)).to_be_visible()

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "AI Settings")
                    cost_panel = page.get_by_role("region", name="AI cost controls")
                    expect(cost_panel.get_by_label("Minimum deterministic score", exact=True)).to_have_value("50")
                    expect(cost_panel.get_by_label("Maximum AI candidates", exact=True)).to_have_value("1")
                    evaluations = page.get_by_role("region", name="AI evaluation history")
                    expect(evaluations).to_be_visible()
                    expect(evaluations.get_by_role("article")).to_have_count(1)
                    expect(evaluations.get_by_text("Check the listed infrastructure duties.", exact=False)).to_be_visible()
                    evaluation = evaluations.get_by_role("article")
                    evaluation.get_by_label("I reviewed this AI result and approve document preparation").check()
                    evaluation.get_by_role("button", name="Confirm review and open job", exact=True).click()
                    navigate_to_tab(page, "AI Settings")
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "AI Settings")
                    evaluations = page.get_by_role("region", name="AI evaluation history")
                    evaluations.get_by_role("button", name="Prepare reviewed documents", exact=True).click()
                    page.get_by_role("button", name="Prepare Application", exact=True).click()
                    expect(page.get_by_role("button", name="AI Settings", exact=True)).to_be_visible()
                    self.assertTrue(prepared_requests)
                    self.assertIn("ai_evaluation_run_id", prepared_requests[-1])
                    navigate_to_tab(page, "AI Settings")

                    page.locator("#active-profile").select_option("other-profile")
                    expect(panel.get_by_label("Job scoring provider", exact=True)).to_have_value("disabled")
                    expect(page.get_by_role("region", name="AI evaluation history").get_by_text(
                        "No saved AI evaluations for this profile.", exact=True)).to_be_visible()
                    expect(panel.get_by_label("Job scoring model", exact=True)).to_be_disabled()
                    expect(panel.get_by_label("Resume tailoring provider", exact=True)).to_have_value("disabled")
                    expect(panel.get_by_label("Resume tailoring model", exact=True)).to_be_disabled()
                    expect(cost_panel.get_by_label("Minimum deterministic score", exact=True)).to_have_value("75")
                    expect(cost_panel.get_by_label("Minimum deterministic score", exact=True)).to_be_disabled()
                    expect(cost_panel.get_by_label("Maximum AI candidates", exact=True)).to_have_value("75")
                    context.unroute("**/profiles/other-profile/ai-cost-policy",
                                    unavailable_other_profile_policy)
                    page.locator("#active-profile").select_option("fixture")
                    expect(panel.get_by_label("Job scoring provider", exact=True)).to_have_value("ollama")
                    expect(panel.get_by_label("Job scoring model", exact=True)).to_have_value("llama3.2:3b")
                    expect(panel.get_by_label("Resume tailoring provider", exact=True)).to_have_value("ollama")
                    expect(panel.get_by_label("Resume tailoring model", exact=True)).to_have_value("qwen2.5:3b")
                    expect(cost_panel.get_by_label("Minimum deterministic score", exact=True)).to_have_value("50")

                    page.set_viewport_size({"width": 390, "height": 844})
                    expect(panel).to_be_visible()
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

                    # Exercise every telemetry column with data, including a long unbroken model ID.
                    long_model = "synthetic-model-" + "x" * 72
                    page.route("**/profiles/fixture/ai-telemetry/summary", lambda route: route.fulfill(
                        json=populated_telemetry_summary(long_model)))
                    page.locator("#active-profile").select_option("other-profile")
                    page.locator("#active-profile").select_option("fixture")
                    telemetry = page.get_by_role("region", name="LLM Telemetry and Cost Dashboard")
                    expect(telemetry.get_by_text(f"ollama ({long_model})", exact=True)).to_be_visible()
                    tables = telemetry.get_by_role("table")
                    expect(tables).to_have_count(3)
                    for table, values in zip(tables.all(), (
                        ["ollama", "1 / 2", "1", "20", "$0.0123", "100.0%"],
                        ["job_scoring", "0/1 ok", "20", "$0.0123", "42 ms"],
                        ["job_scoring", f"ollama ({long_model})", "42 ms", "FALLBACK",
                         "20", "$0.0123", "PROVIDER_TEMPORARILY_UNAVAILABLE"],
                    ), strict=True):
                        cells = table.get_by_role("cell")
                        columns = table.get_by_role("columnheader")
                        expect(cells).to_have_count(len(values))
                        expect(columns).to_have_count(len(values))
                        for cell, label, value in zip(cells.all(), columns.all_text_contents(), values, strict=True):
                            expect(cell.get_by_text(label, exact=True)).to_be_visible()
                            expect(cell.get_by_text(value, exact=True)).to_be_visible()
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
                    self.assertEqual(telemetry.evaluate("""panel =>
                        [panel, ...panel.querySelectorAll('*')].filter(element =>
                            element.clientWidth > 0 && element.scrollWidth > element.clientWidth
                        ).map(element => element.tagName + '.' + element.className)
                    """), [], "Telemetry must fit without any nested horizontal scrolling")
                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated task-settings API must stop")

    def test_user_can_cancel_ai_evaluation_without_persisting_partial_batch(self):
        from sqlalchemy import update
        from packages.persistence import models as m
        from services.ai.tasks import AI_TASKS

        with tempfile.TemporaryDirectory(prefix="mjobs-ai-evaluation-cancel-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'cancel.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(with_ai_processing(PROFILE))
            for index, title in enumerate(("Infrastructure Administrator", "Systems Administrator")):
                capture_manual_job(store, {
                    "request_id": f"browser-ai-cancel-{index}",
                    "title": title,
                    "company": "Synthetic Company",
                    "description": "Python and SQL infrastructure administration.",
                    "reference_url": f"https://jobs.example.test/cancel-{index}",
                    "application_url": f"https://apply.example.test/cancel-{index}",
                    "source_details": {},
                })
            recalculate(store, "fixture")
            with store.engine.begin() as connection:
                connection.execute(update(m.matches).where(
                    m.matches.c.profile_id == "fixture",
                ).values(score=95.0))
            store.save_ai_task_settings("fixture", {
                task: {"provider": "ollama", "model": "synthetic-test"}
                if task == "job_scoring" else {"provider": "disabled", "model": None}
                for task in AI_TASKS
            })

            provider_started = threading.Event()
            release_provider = threading.Event()
            provider_returned = threading.Event()
            batch_finished = threading.Event()
            provider_calls = []

            class WaitingRouter:
                def __init__(self, _configuration):
                    pass

                def generate_structured(self, **_kwargs):
                    provider_calls.append(len(provider_calls) + 1)
                    if len(provider_calls) == 1:
                        return AIJobEvaluation(category="STRONG", rationale="Synthetic completed result.")
                    provider_started.set()
                    if not release_provider.wait(60):
                        raise AssertionError("browser test did not release the bounded provider call")
                    provider_returned.set()
                    return AIJobEvaluation(category="REVIEW", rationale="Synthetic interrupted result.")

            def execute_and_signal(operation_id):
                from workers.tasks import execute_operation
                try:
                    execute_operation(operation_id)
                finally:
                    batch_finished.set()

            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="PERSONAL"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            try:
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("AI-evaluation cancellation API did not start")
                    time.sleep(0.02)

                external, errors = [], []
                with patch('services.ai.durable_evaluation.AITaskRouter', WaitingRouter), \
                        patch.dict(os.environ, {'MJOBS_DATABASE_URL': str(store.engine.url),
                                               'MJOBS_OPERATION_MODE': 'PERSONAL'}), \
                        sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1280, "height": 900})

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    page = context.new_page()
                    page.set_default_timeout(2000)
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until="domcontentloaded")
                    page.locator("#active-profile").select_option("fixture")
                    navigate_to_tab(page, "AI Settings")
                    panel = page.get_by_role("region", name="AI cost controls")
                    panel.get_by_role("button", name="Preview AI work plan", exact=True).click()
                    panel.get_by_role("button", name="Evaluate planned AI candidates", exact=True).click()
                    expect(page.get_by_role('region', name='Durable AI evaluations')).to_contain_text('QUEUED')
                    from sqlalchemy import select
                    with store.engine.connect() as connection:
                        operation_id = connection.execute(select(m.operations.c.id).where(
                            m.operations.c.kind == 'AI_EVALUATE_QUEUED')).scalar_one()
                    worker = threading.Thread(target=execute_and_signal, args=(operation_id,), daemon=True)
                    worker.start()
                    self.assertTrue(provider_started.wait(5), "second synthetic provider call did not start")
                    page.get_by_role("button", name="Cancel AI evaluation", exact=True).click()
                    expect(page.get_by_role("status").filter(
                        has_text="Cancellation requested. Waiting for the bounded provider call; partial results will not be published.")).to_be_visible()
                    self.assertFalse(batch_finished.is_set(), "cancel acknowledgement must wait for the provider call")
                    release_provider.set()
                    self.assertTrue(provider_returned.wait(5), "bounded provider call was not released")
                    self.assertTrue(batch_finished.wait(5), "AI batch did not finish cancellation handling")
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive(), 'Isolated durable AI worker must stop')
                    expect(page.get_by_role("status").filter(
                        has_text='CANCELLED')).to_be_visible()
                    self.assertEqual(provider_calls, [1, 2])

                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "AI Settings")
                    evaluations = page.get_by_role("region", name="AI evaluation history")
                    expect(evaluations.get_by_text(
                        "No saved AI evaluations for this profile.", exact=True)).to_be_visible()
                    self.assertEqual(errors, [])
                    self.assertEqual(external, [])
                    browser.close()
            finally:
                release_provider.set()
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "AI-evaluation cancellation API must stop")


if __name__ == "__main__":
    unittest.main()
