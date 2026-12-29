"""MJ-REQ-109 mounted cover-letter routing witness.

Drives the existing application cover-letter review panel against the saved
``cover_letters`` AI task setting. Only a synthetic in-process stand-in provider
and a temporary SQLite store are used; no real provider, user document,
external submission or product change is involved.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_job_company


ROOT = Path(__file__).resolve().parents[2]
SELECTION = {"provider": "ollama", "model": "synthetic-cover-letter:v109"}
SELECTED_FACT_IDS = ["sql"]
UNAPPROVED_FACT = {
    "id": "unapproved-claim",
    "text": "Unapproved synthetic claim",
    "kind": "skill",
    "source": "fictional-test-profile",
    "verified": True,
    "user_approved": False,
    "confidence": 100,
}


class SyntheticCoverLetterProvider:
    """In-process structured-output stand-in recording task/model routing."""

    name = "ollama"
    capabilities = ProviderCapabilities(
        text_generation=True, structured_output=True,
    )

    def __init__(self, state):
        self.state = state

    def generate(self, **request):
        call = dict(request)
        self.state["provider_calls"].append(call)
        if (call.get("task") != "cover_letters"
                or call.get("model") != SELECTION["model"]):
            self.state["unexpected_provider_calls"].append(call)
            raise AssertionError(
                "Synthetic cover-letter provider received an unexpected call"
            )
        return json.dumps({"fact_ids": list(SELECTED_FACT_IDS)})


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CoverLetterSettingsConnectedTests(unittest.TestCase):
    def test_saved_cover_letter_model_is_selected_for_explicit_review_and_fact_only_generation(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="mjobs-cover-letter-settings-",
        )))
        store = Store(
            f"sqlite:///{(root / 'cover-letter-settings.db').as_posix()}",
        )
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile = deepcopy(PROFILE)
        profile["facts"].append(dict(UNAPPROVED_FACT))
        store.save_profile(profile)
        with fixture_server() as fixture:
            discover(store, fixture, "fixture")
        job = next(row for row in store.jobs("fixture")
                   if row["requisition"] == "B")
        verify_job_company(store, job)
        application_id = prepare(store, job["id"], "fixture", root)

        base_application = store.application(application_id)
        base_documents = self._documents(store, application_id)
        base_count = store.count("documents")
        self.assertNotIn("cover_letters", store.ai_task_settings("fixture"))

        state = {
            "provider_calls": [],
            "unexpected_provider_calls": [],
        }
        provider = SyntheticCoverLetterProvider(state)
        router_configurations, provider_factories = [], []
        provider_failures, transport_requests = [], []

        def provider_factory(name):
            provider_factories.append(name)
            if name != SELECTION["provider"]:
                provider_failures.append(name)
                raise AssertionError("Unexpected provider factory selection")
            return provider

        class StandInRouter(AITaskRouter):
            def __init__(self, configuration):
                router_configurations.append(configuration.to_dict())
                super().__init__(configuration, provider_factory=provider_factory)

        def forbidden_transport(request):
            transport_requests.append(f"{request.method} {request.url}")
            raise AssertionError("Unexpected HTTP transport")

        for target in (
            "services.ai.providers.ollama.OllamaProvider.generate",
            "services.ai.providers.openai.OpenAIProvider.generate",
            "services.ai.providers.openai_compatible.OpenAICompatibleProvider.generate",
            "services.ai.providers.local_endpoint.LocalEndpointProvider.generate",
            "services.ai.providers.azure_openai.AzureOpenAIProvider.generate",
        ):
            def forbidden_provider_generate(*args, _target=target, **kwargs):
                provider_failures.append((_target, kwargs.get("task")))
                raise AssertionError("Real provider must not be called")
            self.enterContext(patch(
                target, side_effect=forbidden_provider_generate,
            ))
        self.enterContext(patch(
            "httpx.HTTPTransport.handle_request",
            side_effect=forbidden_transport,
        ))
        self.enterContext(patch(
            "httpx.AsyncHTTPTransport.handle_async_request",
            side_effect=forbidden_transport,
        ))
        # Bind the stand-in router before create_app mounts the preview router.
        self.enterContext(patch(
            "apps.api.cover_letter_preview.AITaskRouter", StandInRouter,
        ))

        origin = self._mount(store, root)
        preview_path = (
            f"/profiles/fixture/jobs/{job['id']}/cover-letter-preview"
        )
        review_path = (
            f"/profiles/fixture/applications/{application_id}/cover-letter-reviews"
        )
        settings_path = "/profiles/fixture/ai-task-settings"

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            service_workers="block",
        )
        self.addCleanup(context.close)
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', 'fixture')")
        external, page_errors, writes, unexpected = [], [], [], []

        def local_only(route):
            parsed = urlsplit(route.request.url)
            if parsed.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            if route.request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((
                    route.request.method, parsed.path,
                    route.request.post_data,
                ))
                if ((route.request.method != "PUT"
                     or parsed.path != settings_path)
                        and (route.request.method != "POST"
                             or parsed.path not in {preview_path, review_path})):
                    unexpected.append(
                        f"{route.request.method} {parsed.path}")
                    route.abort()
                    return
            route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        def open_settings():
            page.goto(origin, wait_until="domcontentloaded")
            expect(page.get_by_label(
                "Active profile", exact=True)).to_have_value("fixture")
            navigate_to_tab(page, "AI Settings")
            settings = page.get_by_role("region", name="AI task settings")
            expect(settings).to_be_visible()
            return (
                settings,
                settings.get_by_label("Cover letters provider", exact=True),
                settings.get_by_label("Cover letters model", exact=True),
            )

        def select_application():
            page.goto(origin, wait_until="domcontentloaded")
            expect(page.get_by_label(
                "Active profile", exact=True)).to_have_value("fixture")
            page.get_by_role(
                "navigation", name="Main navigation").get_by_role(
                "button", name=re.compile(r"^Applications\s+\d+$")).click()
            pipeline = page.get_by_role(
                "region", name="Application pipeline", exact=True)
            card = pipeline.get_by_role(
                "button", name=f"{job['company']} {job['title']}", exact=True)
            expect(card).to_be_visible()
            detail_path = f"/profiles/fixture/applications/{application_id}"
            with page.expect_response(
                lambda response: response.request.method == "GET"
                and urlsplit(response.url).path == detail_path,
            ) as detail_response:
                card.click()
            self.assertEqual(
                detail_response.value.status, 200, detail_response.value.text())
            expect(page.get_by_role(
                "heading", name="Application details", exact=True)).to_be_visible()
            panel = page.get_by_role(
                "region", name="Review cover letter for existing application",
                exact=True,
            )
            expect(panel).to_be_visible()
            return panel

        # 1. Save the enabled cover_letters choice through the mounted AI
        # Settings editor and read the exact saved value back after reload.
        settings, provider_field, model_field = open_settings()
        expect(provider_field).to_have_value("disabled")
        expect(model_field).to_be_disabled()
        provider_field.select_option(SELECTION["provider"])
        model_field.fill(SELECTION["model"])
        with page.expect_response(
            lambda response: urlsplit(response.url).path == settings_path
            and response.request.method == "PUT",
        ) as saved:
            settings.get_by_role(
                "button", name="Save AI task settings", exact=True).click()
        self.assertEqual(saved.value.status, 200, saved.value.text())
        saved_tasks = saved.value.json()["tasks"]
        self.assertEqual(saved_tasks["cover_letters"], SELECTION)
        self.assertEqual(
            {task: value for task, value in saved_tasks.items()
             if value["provider"] != "disabled"},
            {"cover_letters": SELECTION},
        )
        stored_settings = store.ai_task_settings("fixture")
        self.assertEqual(stored_settings["cover_letters"], SELECTION)
        self.assertEqual(
            {task: value for task, value in stored_settings.items()
             if value["provider"] != "disabled"},
            {"cover_letters": SELECTION},
        )
        expect(page.get_by_role("status").filter(
            has_text="AI task settings saved for this profile.")).to_be_visible()
        self.assertEqual(state["provider_calls"], [])
        self.assertEqual(router_configurations, [])
        self.assertEqual(provider_factories, [])

        page.reload(wait_until="domcontentloaded")
        expect(page.get_by_label(
            "Active profile", exact=True)).to_have_value("fixture")
        navigate_to_tab(page, "AI Settings")
        settings = page.get_by_role("region", name="AI task settings")
        expect(settings.get_by_label(
            "Cover letters provider", exact=True)).to_have_value(
            SELECTION["provider"])
        expect(settings.get_by_label(
            "Cover letters model", exact=True)).to_have_value(
            SELECTION["model"])
        self.assertEqual(state["provider_calls"], [])

        # 2. Loading the existing application review panel must not route AI.
        panel = select_application()
        load = panel.get_by_role(
            "button", name="Load cover letter review", exact=True)
        if load.count():
            load.click()
        preview_button = panel.get_by_role(
            "button", name="Preview letter for this application", exact=True)
        expect(preview_button).to_be_enabled()
        self.assertEqual(state["provider_calls"], [])
        self.assertEqual(router_configurations, [])
        self.assertEqual(provider_factories, [])

        # 3. The mounted preview action uses the saved model and selects only
        # supplied approved fact IDs; output stays deterministic and read-only.
        with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == preview_path,
        ) as preview_response:
            preview_button.click()
        self.assertEqual(
            preview_response.value.status, 200,
            preview_response.value.text())
        preview = preview_response.value.json()
        self.assertIs(preview["read_only"], True)
        self.assertIs(preview["document_created"], False)
        self.assertEqual(preview["ai_task"], {
            "task": "cover_letters",
            "status": "READY",
            "provider": SELECTION["provider"],
            "model": SELECTION["model"],
            "selected_fact_ids": SELECTED_FACT_IDS,
        })
        self.assertEqual(preview["fact_ids"], SELECTED_FACT_IDS)
        self.assertEqual(preview["source_fact_ids"], SELECTED_FACT_IDS)
        self.assertEqual(
            [fact["fact_id"] for fact in preview["source_facts"]],
            SELECTED_FACT_IDS,
        )
        self.assertIn(
            "Approved career facts relevant to these details: SQL.",
            preview["preview_text"],
        )
        self.assertNotIn(
            "Approved career facts relevant to these details: Python",
            preview["preview_text"],
        )
        self.assertNotIn(UNAPPROVED_FACT["text"], preview["preview_text"])

        self.assertEqual(len(state["provider_calls"]), 1)
        call = state["provider_calls"][0]
        self.assertEqual(call["task"], "cover_letters")
        self.assertEqual(call["model"], SELECTION["model"])
        self.assertEqual(provider_factories, [SELECTION["provider"]])
        self.assertEqual(len(router_configurations), 1)
        self.assertEqual(
            router_configurations[0]["cover_letters"], SELECTION)
        self.assertEqual(
            {task: value
             for task, value in router_configurations[0].items()
             if value["provider"] != "disabled"},
            {"cover_letters": SELECTION},
        )
        self.assertIn(
            "fact_ids", call["response_schema"]["properties"])
        prompt = call["prompt"]
        self.assertIn("Data Engineer", prompt)
        self.assertIn("Example Systems Inc.", prompt)
        self.assertIn('"fact_id":"sql"', prompt)
        self.assertNotIn(UNAPPROVED_FACT["text"], prompt)
        self.assertNotIn(PROFILE["email"], prompt)

        preview_region = panel.get_by_role(
            "region", name="Cover letter preview and evidence review", exact=True)
        expect(preview_region).to_be_visible()
        sources = preview_region.get_by_role(
            "region", name="Approved fact sources", exact=True)
        expect(sources).to_contain_text("sql: SQL")
        expect(sources).not_to_contain_text("python")
        expect(sources).not_to_contain_text(UNAPPROVED_FACT["text"])
        approve = panel.get_by_role(
            "button", name="Approve this letter for a future revision",
            exact=True)
        expect(approve).to_be_disabled()
        review_checkbox = panel.get_by_label(
            "I reviewed this exact cover letter and its sources", exact=True)
        expect(review_checkbox).not_to_be_checked()
        self.assertEqual(
            [path for _method, path, _body in writes if path == review_path],
            [],
        )
        self.assertEqual(self._documents(store, application_id), base_documents)
        self.assertEqual(store.application(application_id), base_application)
        self.assertEqual(store.count("documents"), base_count)

        # 4. Explicit review is required before the future revision is saved,
        # and approval re-selects with the same saved model without promotion.
        review_checkbox.check()
        expect(approve).to_be_enabled()
        self.assertEqual(len(state["provider_calls"]), 1)
        self.assertEqual(
            [path for _method, path, _body in writes if path == review_path],
            [],
        )
        with page.expect_response(
            lambda response: response.request.method == "POST"
            and urlsplit(response.url).path == review_path,
        ) as approval_response:
            approve.click()
        self.assertEqual(
            approval_response.value.status, 201,
            approval_response.value.text())
        approval = approval_response.value.json()
        expected_sha = hashlib.sha256(
            preview["preview_text"].encode("utf-8")).hexdigest()
        self.assertEqual(approval["preview_sha256"], expected_sha)
        self.assertIs(approval["replayed"], False)
        self.assertEqual(
            approval["base_document_version"],
            base_application["document_version"])
        self.assertEqual(
            approval["version"],
            base_application["document_version"] + 1)
        approval_bodies = [
            json.loads(body) for method, path, body in writes
            if method == "POST" and path == review_path
        ]
        self.assertEqual(len(approval_bodies), 1)
        self.assertEqual(approval_bodies[0]["preview_sha256"], expected_sha)
        self.assertEqual(
            approval_bodies[0]["expected_base_document_version"],
            base_application["document_version"])
        self.assertEqual(approval_bodies[0]["style"], "professional")
        self.assertEqual(approval_bodies[0]["length"], "normal")

        self.assertEqual(len(state["provider_calls"]), 2)
        for call in state["provider_calls"]:
            self.assertEqual(call["task"], "cover_letters")
            self.assertEqual(call["model"], SELECTION["model"])
        self.assertEqual(
            provider_factories, [SELECTION["provider"], SELECTION["provider"]])
        self.assertEqual(len(router_configurations), 2)
        for configuration in router_configurations:
            self.assertEqual(configuration["cover_letters"], SELECTION)
            self.assertEqual(
                {task: value for task, value in configuration.items()
                 if value["provider"] != "disabled"},
                {"cover_letters": SELECTION},
            )

        documents = self._documents(store, application_id)
        future = next(
            row for row in documents
            if row["kind"] == "cover-letter"
            and row["version"] == base_application["document_version"] + 1
        )
        self.assertEqual(future["fact_ids"], SELECTED_FACT_IDS)
        generation_context = future["generation_context"]
        self.assertEqual(generation_context["fact_ids"], SELECTED_FACT_IDS)
        self.assertEqual(
            generation_context["ai_selected_fact_ids"], SELECTED_FACT_IDS)
        self.assertEqual(generation_context["review_status"], "APPROVED")
        self.assertEqual(
            generation_context["reviewed_preview_sha256"], expected_sha)
        self.assertEqual(
            future["generation_model"],
            "deterministic-reviewed-preview-v1")
        for original in base_documents:
            self.assertEqual(
                next(row for row in documents if row["id"] == original["id"]),
                original,
            )
        self.assertEqual(store.application(application_id), base_application)
        self.assertEqual(
            [path for _method, path, _body in writes
             if path.endswith("/reprepare")],
            [],
        )

        approved_region = panel.get_by_role(
            "region", name="Approved cover letter revision", exact=True)
        expect(approved_region).to_be_visible()
        expect(approved_region).to_contain_text(
            "The saved letter was verified from document history. "
            "It is not the current prepared revision yet.")
        expect(approved_region.locator("pre")).to_contain_text(
            "Approved career facts relevant to these details: SQL.")
        expect(approved_region.locator("pre")).not_to_contain_text(
            UNAPPROVED_FACT["text"])

        self.assertEqual(page_errors, [])
        self.assertEqual(external, [])
        self.assertEqual(unexpected, [])
        self.assertEqual(transport_requests, [])
        self.assertEqual(provider_failures, [])
        self.assertEqual(state["unexpected_provider_calls"], [])
        self.assertEqual(store.count("applications"), 1)
        self.assertEqual(store.count("application_attempts"), 0)
        self.assertIsNone(
            store.application(application_id).get("confirmation"))

    def _mount(self, store, root):
        app = create_app(
            store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
            operation_mode="PERSONAL",
        )
        sock = self.enterContext(bound_browser_socket())
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=run_owned_browser_server, args=(server,),
            kwargs={"sockets": [sock]}, daemon=True,
        )
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(timeout=10)
            self.assertFalse(
                thread.is_alive(),
                "Synthetic cover-letter consumer API must stop",
            )

        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Synthetic cover-letter consumer API did not start")
            time.sleep(0.02)
        return origin

    def _documents(self, store, application_id):
        with store.engine.connect() as connection:
            return [
                dict(row) for row in connection.execute(
                    select(m.documents).where(
                        m.documents.c.application_id == application_id,
                    ).order_by(m.documents.c.version, m.documents.c.id)
                ).mappings()
            ]


if __name__ == "__main__":
    unittest.main()
