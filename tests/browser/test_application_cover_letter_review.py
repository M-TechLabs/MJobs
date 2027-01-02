"""Existing-application cover-letter approval and separate preparation on local fixtures."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.fixture_identity import confirm_fixture_company_identity
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser validation")
class ApplicationCoverLetterReviewBrowserTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-existing-letter-review-")
        self.root = Path(self.directory.name)
        self.output = self.root / "output"
        self.store = Store(f"sqlite:///{(self.root / 'review.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as fixture:
            discover(self.store, fixture, "fixture")
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        confirm_fixture_company_identity(
            self.store, "fixture", self.job["id"], self.job["company"])
        self.application_id = prepare(self.store, self.job["id"], "fixture", self.output)
        self.base = self.store.application(self.application_id)
        self.base_documents = self._documents()
        self.base_bytes = {str(Path(self.application_id) / relative):
                           (self.output / self.application_id / relative).read_bytes()
                           for row in self.base_documents for relative in row["files"].values()}
        self.requests, self.outside, self.unexpected, self.page_errors = [], [], [], []
        self.drop_review = self.drop_prepare = self.bad_history = False
        self.approval_seen = False

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _documents(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.application_id,
            )).mappings()]

    @contextmanager
    def _browser(self):
        app = create_app(self.store, "http://127.0.0.1:1", self.output, operation_mode="FIXTURE")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Isolated application cover-letter API did not start")
            time.sleep(0.02)
        review_path = f"/profiles/fixture/applications/{self.application_id}/cover-letter-reviews"
        prepare_path = f"/profiles/fixture/applications/{self.application_id}/reprepare"
        documents_path = f"/profiles/fixture/applications/{self.application_id}/documents"
        preview_path = f"/profiles/fixture/jobs/{self.job['id']}/cover-letter-preview"
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()
                page = context.new_page()
                page.set_default_timeout(8000)
                page.on("pageerror", lambda error: self.page_errors.append(str(error)))

                def route_request(route):
                    request = route.request
                    parsed = urlsplit(request.url)
                    if parsed.netloc != urlsplit(origin).netloc:
                        self.outside.append(request.url)
                        route.abort()
                        return
                    if request.method not in {"GET", "HEAD", "OPTIONS"}:
                        self.requests.append((request.method, parsed.path, request.post_data))
                        if request.method != "POST" or parsed.path not in {preview_path, review_path, prepare_path}:
                            self.unexpected.append(parsed.path)
                            route.abort()
                            return
                    if parsed.path == review_path and request.method == "POST":
                        self.approval_seen = True
                        if self.drop_review:
                            self.drop_review = False
                            response = route.fetch()
                            self.assertEqual(response.status, 201, response.text())
                            route.abort("failed")
                            return
                    if parsed.path == prepare_path and request.method == "POST" and self.drop_prepare:
                        self.drop_prepare = False
                        response = route.fetch()
                        self.assertEqual(response.status, 200, response.text())
                        route.abort("failed")
                        return
                    if parsed.path == documents_path and self.bad_history and self.approval_seen:
                        response = route.fetch()
                        data = response.json()
                        for row in data["documents"]:
                            if row["kind"] == "cover-letter" and row["version"] == self.base["document_version"] + 1:
                                row["application_id"] = "f" * 64
                        route.fulfill(status=response.status, content_type="application/json", body=json.dumps(data))
                        return
                    route.continue_()

                context.route("**/*", route_request)
                page.goto(origin, wait_until="domcontentloaded")
                page.get_by_label("Active profile", exact=True).select_option("fixture")
                self._select_existing_application(page)
                panel = page.get_by_role("region", name="Review cover letter for existing application", exact=True)
                expect(panel).to_be_visible()
                yield page, panel
                self.assertEqual(self.outside, [])
                self.assertEqual(self.unexpected, [])
                self.assertEqual(self.page_errors, [])
                self.assertEqual(self.store.count("applications"), 1)
                self.assertEqual(self.store.count("application_attempts"), 0)
                self.assertIsNone(self.store.application(self.application_id).get("confirmation"))
                browser.close()
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()

    def _select_existing_application(self, page):
        # Explicit navigation cancels pending localStorage restoration by design.
        # Select the existing canonical record through its current pipeline card,
        # then prove the detail is loaded before asserting any recovered surface.
        page.get_by_role("navigation", name="Main navigation").get_by_role(
            "button", name=re.compile(r"^Applications\s+\d+$")).click()
        pipeline = page.get_by_role("region", name="Application pipeline", exact=True)
        card = pipeline.get_by_role("button", name=f"{self.job['company']} {self.job['title']}", exact=True)
        expect(card).to_be_visible()
        detail_path = f"/profiles/fixture/applications/{self.application_id}"
        with page.expect_response(lambda response: response.request.method == "GET"
                                  and urlsplit(response.url).path == detail_path) as detail_response:
            card.click()
        response = detail_response.value
        self.assertEqual(response.status, 200, response.text())
        detail = response.json()
        self.assertEqual(detail["id"], self.application_id)
        self.assertEqual(detail["profile_id"], "fixture")
        self.assertEqual(detail["job_id"], self.job["id"])
        self.assertEqual(detail["document_version"], self.store.application(self.application_id)["document_version"])
        expect(page.get_by_role("heading", name="Application details", exact=True)).to_be_visible()
        review = page.get_by_role("region", name="Application review", exact=True)
        expect(review).to_contain_text(self.job["title"])
        expect(review).to_contain_text(self.job["company"])
        expect(page.get_by_role("status", name="Application state", exact=True)).to_have_attribute(
            "data-application-state", "PREPARED")

    def _preview(self, panel):
        load = panel.get_by_role("button", name="Load cover letter review", exact=True)
        if load.count():
            load.click()
        preview = panel.get_by_role("button", name="Preview letter for this application", exact=True)
        expect(preview).to_be_enabled()
        preview.click()
        expect(panel.get_by_role("region", name="Cover letter preview and evidence review")).to_be_visible()
        approve = panel.get_by_role("button", name="Approve this letter for a future revision", exact=True)
        expect(approve).to_be_disabled()
        panel.get_by_label("I reviewed this exact cover letter and its sources", exact=True).check()
        expect(approve).to_be_enabled()
        return approve

    def _assert_history_preserved(self):
        rows = self._documents()
        for original in self.base_documents:
            self.assertEqual(next(row for row in rows if row["id"] == original["id"]), original)
        for relative, data in self.base_bytes.items():
            self.assertEqual((self.output / relative).read_bytes(), data)

    def _writes(self, suffix):
        return [json.loads(body) for method, path, body in self.requests if method == "POST" and path.endswith(suffix)]

    def test_explicit_approval_then_separate_prepare_binds_exact_immutable_revision(self):
        with self._browser() as (page, panel):
            self.assertEqual(self._writes("cover-letter-reviews"), [])
            approve = self._preview(panel)
            self.assertEqual(self.store.application(self.application_id), self.base)
            self.assertEqual(self._documents(), self.base_documents)
            approve.click()
            saved = panel.get_by_role("region", name="Approved cover letter revision", exact=True)
            expect(saved).to_be_visible()
            self.assertEqual(self.store.application(self.application_id), self.base)
            self.assertEqual(self._writes("reprepare"), [])
            future = next(row for row in self._documents() if row["kind"] == "cover-letter"
                          and row["version"] == self.base["document_version"] + 1)
            self.assertEqual(future["generation_context"]["review_status"], "APPROVED")
            body = self._writes("cover-letter-reviews")[0]
            self.assertEqual(body["preview_sha256"], future["generation_context"]["reviewed_preview_sha256"])
            self.assertEqual(body["request_id"], future["generation_context"]["approval_request_id"])
            self.assertEqual(body["expected_base_document_version"], self.base["document_version"])
            self._assert_history_preserved()

            # Reopen through the real root application. Reading an already approved
            # future revision neither approves again nor promotes it automatically.
            page.reload(wait_until="domcontentloaded")
            self._select_existing_application(page)
            panel = page.get_by_role("region", name="Review cover letter for existing application", exact=True)
            panel.get_by_role("button", name="Load cover letter review", exact=True).click()
            expect(panel.get_by_role("region", name="Approved cover letter revision", exact=True)).to_be_visible()
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.assertEqual(self._writes("reprepare"), [])
            panel.get_by_role("button", name="Prepare application with this approved letter", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="The reviewed cover letter is in current document revision")).to_be_visible()
            promoted = self.store.application(self.application_id)
            self.assertEqual(promoted["document_version"], future["version"])
            self.assertEqual(promoted["state"], "PREPARED")
            selected = self._writes("reprepare")[0]
            self.assertEqual(selected["reviewed_cover_letter_document_id"], future["id"])
            self.assertEqual(selected["reviewed_cover_letter_sha256"], body["preview_sha256"])
            current = [row for row in self._documents() if row["version"] == future["version"]]
            self.assertEqual({row["kind"] for row in current}, {"resume", "cover-letter"})
            self.assertEqual(next(row for row in current if row["kind"] == "cover-letter"), future)
            self._assert_history_preserved()

    def test_stale_preview_requires_reload_and_new_explicit_review_before_saving(self):
        with self._browser() as (_page, panel):
            approve = self._preview(panel)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == self.job["id"]).values(
                    description=self.job["description"] + "\nResponsibilities: Maintain Python monitoring."))
            approve.click()
            expect(panel.get_by_role("alert")).to_contain_text("changed")
            self.assertEqual(self._writes("cover-letter-reviews"), [])
            self.assertEqual(self._documents(), self.base_documents)
            panel.get_by_role("button", name="Check saved cover letter status", exact=True).click()
            approve = self._preview(panel)
            approve.click()
            expect(panel.get_by_role("region", name="Approved cover letter revision", exact=True)).to_be_visible()
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.assertEqual(self._writes("reprepare"), [])
            self._assert_history_preserved()

    def test_lost_approval_and_prepare_responses_recover_by_readback_without_duplicate_writes(self):
        with self._browser() as (page, panel):
            approve = self._preview(panel)
            self.drop_review = True
            approve.click()
            expect(panel.get_by_role("alert")).to_contain_text("uncertain")
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.assertEqual(self.store.application(self.application_id), self.base)
            panel.get_by_role("button", name="Check saved cover letter status", exact=True).click()
            expect(panel.get_by_role("region", name="Approved cover letter revision", exact=True)).to_be_visible()
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.drop_prepare = True
            panel.get_by_role("button", name="Prepare application with this approved letter", exact=True).click()
            expect(panel.get_by_role("alert")).to_contain_text("may have completed")
            self.assertEqual(len(self._writes("reprepare")), 1)
            panel.get_by_role("button", name="Check saved cover letter status", exact=True).click()
            expect(page.get_by_role("status").filter(has_text="The reviewed cover letter is in current document revision")).to_be_visible()
            self.assertEqual(len(self._writes("reprepare")), 1)
            self.assertEqual(self.store.application(self.application_id)["document_version"], self.base["document_version"] + 1)
            self._assert_history_preserved()

    def test_mismatched_saved_document_readback_is_held_until_exact_history_is_reloaded(self):
        with self._browser() as (_page, panel):
            approve = self._preview(panel)
            self.bad_history = True
            approve.click()
            expect(panel.get_by_role("alert")).to_be_visible()
            expect(panel.get_by_role("button", name="Prepare application with this approved letter", exact=True)).to_have_count(0)
            self.assertEqual(self.store.application(self.application_id), self.base)
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.bad_history = False
            panel.get_by_role("button", name="Check saved cover letter status", exact=True).click()
            expect(panel.get_by_role("region", name="Approved cover letter revision", exact=True)).to_be_visible()
            self.assertEqual(len(self._writes("cover-letter-reviews")), 1)
            self.assertEqual(self._writes("reprepare"), [])
            self._assert_history_preserved()
