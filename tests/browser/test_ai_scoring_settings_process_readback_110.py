"""Mounted browser scoring-setting readback and fresh-process restart (Refs #110).

Exercises the existing fictional mock ATS fixture and loopback model stub only:
the saved ``job_scoring`` choice is read back in the mounted Chromium UI after
an API/store restart, and a queued evaluation executed by a fresh OS worker
process uses that persisted model. No real provider, network or external
submission is involved.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.matching import recalculate
from services.discovery.pipeline import discover
from tests.ai_processing_fixture import with_ai_processing
from tests.integration.test_scheduled_continuous_pipeline_156 import local_model
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
SELECTION = {"provider": "ollama", "model": "synthetic-scoring-110:v1"}
UNRELATED = {"provider": "ollama", "model": "synthetic-unrelated-110:v1"}
RATIONALE = "Loopback advisory for the scheduled pipeline."


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AIScoringSettingsProcessReadbackTests(unittest.TestCase):
    def _serve(self, store, mock_origin, root):
        app = create_app(
            store, mock_origin, root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        try:
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated scoring-settings API did not start")
                time.sleep(0.02)
        except BaseException:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()
            raise
        return server, thread, sock, origin

    def _stop(self, server, thread, sock):
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        self.assertFalse(thread.is_alive(), "Isolated scoring-settings API did not stop")

    def _open_context(self, browser, origin):
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            service_workers="block",
        )
        external, errors = [], []

        def local_only(route):
            if route.request.url.startswith(origin + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        context.route("**/*", local_only)
        context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
        page = context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        return context, page, external, errors

    def _run_worker_process(self, database_url, root, model_endpoint, mock_origin,
                            operation_id):
        env = {name: os.environ[name] for name in (
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "PYTHONPATH",
        ) if name in os.environ}
        env["MJOBS_DATABASE_URL"] = database_url
        env["MJOBS_OPERATION_MODE"] = "FIXTURE"
        env["MJOBS_OUTPUT_DIR"] = str(root)
        env["MJOBS_OLLAMA_BASE_URL"] = model_endpoint
        env["MJOBS_MOCK_ORIGIN"] = mock_origin
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONUTF8"] = "1"
        code = (
            "import json,sys;"
            "from workers.tasks import execute_operation;"
            "print(json.dumps(execute_operation(sys.argv[1]), default=str))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code, operation_id],
            cwd=ROOT, env=env, capture_output=True, text=True,
            timeout=60, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def test_saved_scoring_setting_reads_back_and_survives_process_restart(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-scoring-110-") as directory, \
                fixture_server() as mock_origin, \
                local_model() as (model_endpoint, model_requests):
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'scoring-110.db').as_posix()}"
            store = None
            fresh_store = None
            first_server = first_thread = first_sock = None
            second_server = second_thread = second_sock = None
            browser = None
            try:
                store = Store(database_url)
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(with_ai_processing(PROFILE))
                other = with_ai_processing(PROFILE)
                other.update(
                    id="other", name="Other Profile", email="other@example.test",
                )
                store.save_profile(other)
                discover(store, mock_origin, "fixture")
                recalculate(store, "fixture")
                job_titles = {row["title"] for row in store.jobs("fixture")}
                self.assertEqual(job_titles, {"Python Developer", "Data Engineer"})
                other_before = store.ai_task_settings("other")
                self.assertNotIn("job_scoring", store.ai_task_settings("fixture"))
                self.assertNotIn("job_scoring", other_before)

                env = {
                    "MJOBS_DATABASE_URL": database_url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_OUTPUT_DIR": str(root),
                    "MJOBS_OLLAMA_BASE_URL": model_endpoint,
                    "MJOBS_MOCK_ORIGIN": mock_origin,
                }
                with patch.dict(os.environ, env), sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        first_server, first_thread, first_sock, origin = self._serve(
                            store, mock_origin, root,
                        )
                        context, page, external, errors = self._open_context(
                            browser, origin,
                        )
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.locator("#active-profile")).to_have_value("fixture")
                        navigate_to_tab(page, "AI Settings")
                        settings = page.get_by_role("region", name="AI task settings")
                        expect(settings).to_be_visible()
                        expect(settings.get_by_label(
                            "Job scoring provider", exact=True,
                        )).to_have_value("disabled")
                        settings.get_by_label(
                            "Job scoring provider", exact=True,
                        ).select_option(SELECTION["provider"])
                        settings.get_by_label(
                            "Job scoring model", exact=True,
                        ).fill(SELECTION["model"])
                        settings.get_by_label(
                            "Cover letters provider", exact=True,
                        ).select_option(UNRELATED["provider"])
                        settings.get_by_label(
                            "Cover letters model", exact=True,
                        ).fill(UNRELATED["model"])
                        with page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == "/profiles/fixture/ai-task-settings"
                            and response.request.method == "PUT",
                        ) as saved:
                            settings.get_by_role(
                                "button", name="Save AI task settings", exact=True,
                            ).click()
                        self.assertEqual(saved.value.status, 200, saved.value.text())
                        saved_tasks = saved.value.json()["tasks"]
                        self.assertEqual(saved_tasks["job_scoring"], SELECTION)
                        self.assertEqual(saved_tasks["cover_letters"], UNRELATED)
                        expect(page.get_by_role("status").filter(
                            has_text="AI task settings saved for this profile.",
                        )).to_be_visible()
                        self.assertEqual(
                            store.ai_task_settings("fixture")["job_scoring"],
                            SELECTION,
                        )
                        self.assertEqual(
                            store.ai_task_settings("other"), other_before,
                        )
                        self.assertEqual(model_requests, [])

                        page.reload(wait_until="domcontentloaded")
                        expect(page.locator("#active-profile")).to_have_value("fixture")
                        navigate_to_tab(page, "AI Settings")
                        settings = page.get_by_role("region", name="AI task settings")
                        expect(settings.get_by_label(
                            "Job scoring provider", exact=True,
                        )).to_have_value(SELECTION["provider"])
                        expect(settings.get_by_label(
                            "Job scoring model", exact=True,
                        )).to_have_value(SELECTION["model"])
                        expect(settings.get_by_label(
                            "Cover letters provider", exact=True,
                        )).to_have_value(UNRELATED["provider"])
                        expect(settings.get_by_label(
                            "Cover letters model", exact=True,
                        )).to_have_value(UNRELATED["model"])

                        cost_panel = page.get_by_role(
                            "region", name="AI cost controls", exact=True,
                        )
                        expect(cost_panel).to_be_visible()
                        with page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == "/profiles/fixture/ai-cost-plan"
                            and response.request.method == "GET",
                        ) as preview_response:
                            cost_panel.get_by_role(
                                "button", name="Preview AI work plan", exact=True,
                            ).click()
                        self.assertEqual(preview_response.value.status, 200)
                        preview = preview_response.value.json()
                        self.assertIs(preview["no_model_calls"], True)
                        self.assertEqual(
                            preview["provider_access"]["provider"], "ollama",
                        )
                        candidate_count = preview["plan"]["ai_candidate_count"]
                        self.assertGreaterEqual(candidate_count, 1)
                        self.assertEqual(model_requests, [])

                        with page.expect_response(
                            lambda response: urlsplit(response.url).path
                            == "/profiles/fixture/ai-cost-plan/evaluate/queued"
                            and response.request.method == "POST",
                        ) as admitted:
                            cost_panel.get_by_role(
                                "button", name="Evaluate planned AI candidates",
                                exact=True,
                            ).click()
                        self.assertEqual(admitted.value.status, 202, admitted.value.text())
                        admission = admitted.value.json()
                        operation_id = admission["operation_id"]
                        self.assertEqual(admission["state"], "QUEUED")
                        body = admitted.value.request.post_data_json
                        self.assertEqual(body["preview_fingerprint"], preview["fingerprint"])
                        expect(page.get_by_role(
                            "region", name="Durable AI evaluations",
                        )).to_contain_text("QUEUED")
                        with store.engine.connect() as connection:
                            batch = connection.execute(
                                select(m.ai_evaluation_batches).where(
                                    m.ai_evaluation_batches.c.id == operation_id,
                                )
                            ).mappings().one()
                        self.assertEqual(
                            batch["snapshot"]["configuration"]["job_scoring"],
                            SELECTION,
                        )
                        self.assertEqual(model_requests, [])
                        self.assertEqual(errors, [])
                        self.assertEqual(external, [])
                        context.close()

                        # Stop the mounted API, dispose its engine, and run the
                        # admitted queued scoring work in a fresh OS worker process.
                        self._stop(first_server, first_thread, first_sock)
                        first_server = first_thread = first_sock = None
                        store.engine.dispose()
                        result = self._run_worker_process(
                            database_url, root, model_endpoint, mock_origin,
                            operation_id,
                        )
                        self.assertEqual(result["status"], "COMPLETED", result)
                        self.assertEqual(len(model_requests), candidate_count)
                        for path, payload in model_requests:
                            self.assertEqual(path, "/api/generate")
                            self.assertEqual(payload["model"], SELECTION["model"])
                            self.assertIs(payload["stream"], False)
                            self.assertIn("format", payload)
                            self.assertIn("Example Systems Inc.", payload["prompt"])
                            self.assertIn("Required: Python and SQL.", payload["prompt"])
                            self.assertTrue(any(
                                title in payload["prompt"] for title in job_titles
                            ))
                            self.assertNotIn(UNRELATED["model"], payload["prompt"])
                            self.assertNotIn(PROFILE["email"], payload["prompt"])

                        # Start a fresh API/store with a new browser context. The
                        # saved scoring setting and evaluation history read back.
                        fresh_store = Store(database_url)
                        self.assertEqual(
                            fresh_store.ai_task_settings("fixture")["job_scoring"],
                            SELECTION,
                        )
                        self.assertEqual(
                            fresh_store.ai_task_settings("other"), other_before,
                        )
                        second_server, second_thread, second_sock, second_origin = \
                            self._serve(fresh_store, mock_origin, root)
                        context, page, external, errors = self._open_context(
                            browser, second_origin,
                        )
                        page.goto(second_origin, wait_until="domcontentloaded")
                        expect(page.locator("#active-profile")).to_have_value("fixture")
                        navigate_to_tab(page, "AI Settings")
                        settings = page.get_by_role("region", name="AI task settings")
                        expect(settings).to_be_visible()
                        expect(settings.get_by_label(
                            "Job scoring provider", exact=True,
                        )).to_have_value(SELECTION["provider"])
                        expect(settings.get_by_label(
                            "Job scoring model", exact=True,
                        )).to_have_value(SELECTION["model"])
                        expect(settings.get_by_label(
                            "Cover letters provider", exact=True,
                        )).to_have_value(UNRELATED["provider"])
                        expect(settings.get_by_label(
                            "Cover letters model", exact=True,
                        )).to_have_value(UNRELATED["model"])

                        history = page.get_by_role(
                            "region", name="AI evaluation history", exact=True,
                        )
                        expect(history).to_be_visible()
                        run = history.get_by_role(
                            "region", name="AI evaluation results", exact=True,
                        )
                        expect(run).to_be_visible()
                        expect(run).to_contain_text("ollama/" + SELECTION["model"])
                        expect(run.get_by_role("status")).to_have_text(
                            f"{candidate_count} candidates evaluated. These advisory "
                            "results do not change deterministic matches. 0 documents "
                            "created."
                        )
                        expect(run.locator("article")).to_have_count(candidate_count)
                        article = run.locator("article").first
                        expect(article).to_contain_text("Example Systems Inc.")
                        expect(article).to_contain_text(RATIONALE)
                        expect(article).to_contain_text("STRONG")

                        page.locator("#active-profile").select_option("other")
                        settings = page.get_by_role("region", name="AI task settings")
                        expect(settings.get_by_label(
                            "Job scoring provider", exact=True,
                        )).to_have_value("disabled")
                        expect(settings.get_by_label(
                            "Job scoring model", exact=True,
                        )).to_be_disabled()
                        expect(page.get_by_role(
                            "region", name="AI evaluation history", exact=True,
                        ).get_by_text(
                            "No saved AI evaluations for this profile.", exact=True,
                        )).to_be_visible()
                        self.assertEqual(errors, [])
                        self.assertEqual(external, [])
                        context.close()
                    finally:
                        if second_server is not None:
                            self._stop(second_server, second_thread, second_sock)
                            second_server = None
                        if browser is not None:
                            browser.close()
                            browser = None
            finally:
                if first_server is not None:
                    first_server.should_exit = True
                    first_thread.join(timeout=10)
                    first_sock.close()
                if second_server is not None:
                    second_server.should_exit = True
                    second_thread.join(timeout=10)
                    second_sock.close()
                if fresh_store is not None:
                    fresh_store.engine.dispose()
                if store is not None:
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
