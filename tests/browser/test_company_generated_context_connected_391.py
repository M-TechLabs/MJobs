"""Connected browser witness for generated company context in Company Sources (#391).

Uses the normal create_app wiring with the supported company_context client and
router factory injection points. Only loopback browser traffic is allowed, and
first-party fetches and provider generation are synthetic in-process fakes.
"""
from copy import deepcopy
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.ai.providers import ProviderCapabilities
from services.ai.tasks import AITaskRouter
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.sources import upsert_company_job_source
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
COMPANY_NAME = "Synthetic Context Employer"
COMPANY_DOMAIN = "synthetic-context.example"
CAREER_URL = "https://careers.synthetic-context.example/jobs"
PAGE_TEXT = "Synthetic Context Employer builds fictional regional infrastructure."
SUMMARY = {
    "company_name": COMPANY_NAME,
    "industry": "Regional infrastructure",
    "summary": PAGE_TEXT,
    "key_signals": ["Regional infrastructure"],
}
FETCH_FAILED_TEXT = "The first-party source fetch failed. Existing approved generated context remains visible and unchanged."


class SyntheticFirstPartyClient:
    """In-process stand-in for the first-party public page fetch."""

    def __init__(self, state):
        self.state = state

    def get(self, url):
        self.state["fetches"].append(url)
        if self.state["fail_fetch"]:
            raise PublicFetchError("HTTP_STATUS_ERROR")
        request = httpx.Request("GET", url)
        return httpx.Response(
            200, text=PAGE_TEXT,
            headers={"content-type": "text/html; charset=utf-8"},
            request=request,
        )


class SyntheticProvider:
    """Structured-output provider fake; never reaches a network endpoint."""

    name = "synthetic"
    capabilities = ProviderCapabilities(text_generation=True, structured_output=True)

    def __init__(self, state):
        self.state = state

    def generate(self, **request):
        self.state["provider_calls"].append(request.get("task"))
        return json.dumps(SUMMARY)


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class CompanyGeneratedContextConnectedTests(unittest.TestCase):
    def test_refresh_review_reopen_and_rejected_refresh_keep_approved_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-company-generated-context-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'generated-context.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            profile_version = store.save_profile(deepcopy(PROFILE))
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {
                    "id": "synthetic-context", "name": COMPANY_NAME, "domain": "",
                })
            record_company_domain(
                store, "synthetic-context", COMPANY_DOMAIN,
                "VERIFIED_EXISTING_DOMAIN", ["synthetic verified record"],
                confirmed_company_name=COMPANY_NAME,
            )
            source = upsert_company_job_source(
                store, company_id="synthetic-context", provider="rss",
                tenant_identifier="synthetic-context",
                career_url=CAREER_URL,
                feed_url="https://careers.synthetic-context.example/jobs.xml",
                collection_strategy="RSS", confidence=0.90,
                profile_id="fixture",
            )
            store.save_ai_task_settings("fixture", {
                "company_summarization": {"provider": "openai", "model": "synthetic-model"},
            })

            state = {"fetches": [], "provider_calls": [], "fail_fetch": False}
            provider = SyntheticProvider(state)
            app = create_app(
                store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                operation_mode="PERSONAL",
                company_context_client_factory=lambda _url: SyntheticFirstPartyClient(state),
                company_context_router_factory=lambda configuration: AITaskRouter(
                    configuration, provider_factory=lambda _name: provider),
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=10))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external_requests = []
            refresh_posts = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated generated-context API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1365, "height": 1000})
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                    def loopback_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external_requests.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", loopback_only)
                    page = context.new_page()
                    page.set_default_timeout(10000)
                    page.on("request", lambda request: refresh_posts.append(request.url)
                            if request.method == "POST" and request.url.endswith(
                                "/generated-contexts/refresh") else None)
                    page_errors = []
                    page.on("pageerror", lambda error: page_errors.append(str(error)))

                    def open_panel():
                        page.goto(origin, wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'[data-source-id="{source["id"]}"]')
                        expect(card).to_be_visible()
                        card.get_by_text("Company context and generated proposals", exact=True).click()
                        return page.get_by_role(
                            "region", name=f"Generated company context for {COMPANY_NAME}", exact=True)

                    # 1. Mounting the panel reads state only; nothing is generated.
                    panel = open_panel()
                    expect(panel).to_contain_text(
                        "No generated company context revisions for this profile and source.")
                    expect(panel).to_contain_text(f"Active profile version: {profile_version}")
                    self.assertEqual(refresh_posts, [])
                    self.assertEqual(state["fetches"], [])
                    self.assertEqual(state["provider_calls"], [])
                    self.assertEqual(self._revision_rows(store), [])

                    # 2. Explicit refresh creates one proposal; review approves it.
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and response.url.endswith("/generated-contexts/refresh")) as created:
                        panel.get_by_role(
                            "button", name="Refresh generated context", exact=True).click()
                    self.assertEqual(created.value.status, 201)
                    expect(panel).to_contain_text("Generated revision 1")
                    self.assertEqual(len(refresh_posts), 1)
                    self.assertEqual(len(state["fetches"]), 1)
                    self.assertEqual(len(state["provider_calls"]), 1)
                    expect(panel).to_contain_text(PAGE_TEXT)

                    panel.get_by_label(re.compile("I reviewed this GENERATED context")).check()
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and response.url.endswith("/review")) as reviewed:
                        panel.get_by_role(
                            "button", name="Approve generated context", exact=True).click()
                    self.assertEqual(reviewed.value.status, 200)
                    expect(panel).to_contain_text("Reviewed and approved.")
                    approved_rows = self._revision_rows(store)
                    self.assertEqual(len(approved_rows), 1)
                    self.assertEqual(approved_rows[0]["review_state"], "APPROVED")

                    # 3. Reopening the page shows the approved revision without regenerating.
                    page.reload(wait_until="domcontentloaded")
                    panel = open_panel()
                    expect(panel).to_contain_text("Generated revision 1")
                    expect(panel).to_contain_text("Reviewed and approved.")
                    self.assertEqual(len(refresh_posts), 1)
                    self.assertEqual(len(state["fetches"]), 1)
                    self.assertEqual(len(state["provider_calls"]), 1)

                    # 4. A rejected refresh reports failure and keeps the approved snapshot.
                    state["fail_fetch"] = True
                    with page.expect_response(lambda response:
                            response.request.method == "POST"
                            and response.url.endswith("/generated-contexts/refresh")) as rejected:
                        panel.get_by_role(
                            "button", name="Refresh generated context", exact=True).click()
                    self.assertEqual(rejected.value.status, 409)
                    self.assertEqual(rejected.value.json()["detail"]["code"],
                                     "COMPANY_CONTEXT_FETCH_FAILED")
                    expect(panel.get_by_role("alert")).to_contain_text(FETCH_FAILED_TEXT)
                    expect(panel).to_contain_text("Generated revision 1")
                    expect(panel).to_contain_text("Reviewed and approved.")
                    expect(panel).to_contain_text(f"Active profile version: {profile_version}")
                    self.assertEqual(len(refresh_posts), 2)
                    self.assertEqual(len(state["fetches"]), 2)
                    self.assertEqual(len(state["provider_calls"]), 1)
                    self.assertEqual(self._revision_rows(store), approved_rows)

            finally:
                server.should_exit = True
                thread.join(timeout=10)
                store.engine.dispose()

            self.assertEqual(external_requests, [])
            self.assertEqual(page_errors, [])

    def _revision_rows(self, store):
        with store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.company_intelligence_revisions).order_by(
                    m.company_intelligence_revisions.c.revision,
                    m.company_intelligence_revisions.c.id,
                )).mappings()]
