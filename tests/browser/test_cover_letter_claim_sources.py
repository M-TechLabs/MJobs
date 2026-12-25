"""Connected witness: the letter review shows each company claim's source sentence.

The generated claims are word-for-word quotes whose surrounding words negate
them, so the reviewer must be able to read the whole sentence. Loopback only.
"""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.company_context_refresh import (
    refresh_company_context, review_generated_company_context,
)
from services.company_discovery.domains import confirm_company_name, record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
DOMAIN = "fixture-company.example"
NEGATED = "The company no longer builds regional infrastructure for banks."
PAGE = (f"<p>{NEGATED}</p><p>We do not:</p>"
        "<ul><li>operate private data centres</li></ul>")


class SyntheticClient:
    def get(self, url):
        return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"},
                              request=httpx.Request("GET", url))


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before connected browser validation")
class CoverLetterClaimSourcesBrowserTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-claim-sources-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'claims.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        version = self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as fixture:
            discover(self.store, fixture, "fixture")
        self.job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        career = f"https://careers.{DOMAIN}/jobs"
        source = upsert_company_job_source(
            self.store, company_id=self.job["company_id"], provider="rss",
            tenant_identifier="claim-sources", career_url=career,
            feed_url=career + ".xml", collection_strategy="RSS", confidence=0.90)
        record_company_domain(self.store, self.job["company_id"], DOMAIN,
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic local fixture"])
        confirm_company_name(self.store, self.job["company_id"], self.job["company"],
                             profile_id="fixture", job_id=self.job["id"])
        with self.store.engine.begin() as connection:
            posting = connection.execute(select(m.postings).where(
                m.postings.c.job_id == self.job["id"])).mappings().one()
            connection.execute(update(m.postings).where(m.postings.c.id == posting["id"]).values(
                source="company-feed:" + source["id"], source_url=career + ".xml"))
        revision = refresh_company_context(
            self.store, source["id"], profile_id="fixture",
            expected_profile_version=version, expected_revision=0,
            request_id="claim-sources", source_url=f"https://careers.{DOMAIN}/about",
            summarize=lambda _evidence: {
                "company_name": self.job["company"], "industry": "regional infrastructure",
                "summary": "builds regional infrastructure",
                "key_signals": ["operate private data centres"]},
            client=SyntheticClient())
        # Direct Prepare before approval gives an earlier letter without company text.
        self.application_id = prepare(self.store, self.job["id"], "fixture", self.root)
        review_generated_company_context(
            self.store, revision["id"], profile_id="fixture",
            company_source_id=source["id"], approved=True,
            content_sha256=revision["content_sha256"])
        prepare(self.store, self.job["id"], "fixture", self.root)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_review_screen_shows_the_whole_source_sentence_for_each_claim(self):
        with self._page() as page:
            page.get_by_role("navigation", name="Main navigation").get_by_role(
                "button", name=re.compile(r"^Jobs\s+\d+$")).click()
            page.locator(".job-list .job-card").filter(has_text=self.job["title"]).click()
            page.get_by_role("button", name="Preview cover letter", exact=True).click()
            self._assert_sources(page.get_by_role(
                "region", name="Company claim source sentences"))

    def test_directly_prepared_letter_shows_sources_wherever_it_is_read(self):
        with self._page() as page:
            page.get_by_role("navigation", name="Main navigation").get_by_role(
                "button", name=re.compile(r"^Applications\s+\d+$")).click()
            page.get_by_role("region", name="Application pipeline", exact=True).get_by_role(
                "button", name=f"{self.job['company']} {self.job['title']}", exact=True).click()
            ledger = page.get_by_role("region", name="Application review", exact=True)
            self._assert_sources(ledger.get_by_role(
                "region", name="Company claim source sentences"))

            history = page.get_by_role("region", name="cover-letter version 2", exact=True)
            history.get_by_text("Preview validated cover letter", exact=True).click()
            self._assert_sources(history.get_by_role(
                "region", name="Company claim source sentences"))

            page.get_by_role("button", name="Compare selected cover letters", exact=True).click()
            comparison = page.get_by_role(
                "region", name="Cover-letter comparison result", exact=True)
            self._assert_sources(comparison.get_by_role(
                "region", name="Company claim source sentences"))

    def test_approved_saved_revision_keeps_its_source_sentences_after_reload(self):
        with self._page() as page:
            def open_panel():
                page.get_by_role("navigation", name="Main navigation").get_by_role(
                    "button", name=re.compile(r"^Applications\s+\d+$")).click()
                page.get_by_role("region", name="Application pipeline", exact=True).get_by_role(
                    "button", name=f"{self.job['company']} {self.job['title']}", exact=True).click()
                panel = page.get_by_role(
                    "region", name="Review cover letter for existing application", exact=True)
                panel.get_by_role("button", name="Load cover letter review", exact=True).click()
                return panel

            panel = open_panel()
            panel.get_by_role("button", name="Preview letter for this application", exact=True).click()
            panel.get_by_label("I reviewed this exact cover letter and its sources", exact=True).check()
            panel.get_by_role(
                "button", name="Approve this letter for a future revision", exact=True).click()
            expect(panel.get_by_role(
                "region", name="Approved cover letter revision", exact=True)).to_be_visible()
            page.reload(wait_until="domcontentloaded")
            saved = open_panel().get_by_role(
                "region", name="Approved cover letter revision", exact=True)
            self._assert_sources(saved.get_by_role(
                "region", name="Company claim source sentences"))

    def _assert_sources(self, claims):
        expect(claims).to_be_visible()
        items = claims.get_by_role("listitem")
        expect(items).to_have_count(3)
        for index in (0, 1):
            expect(items.nth(index).locator("blockquote")).to_have_text(NEGATED)
        expect(items.nth(2).locator("blockquote")).to_have_text("operate private data centres")
        expect(items.nth(2)).to_contain_text("Text just before: We do not:")

    @contextmanager
    def _page(self):
        app = create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        outside, page_errors = [], []
        try:
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated claim-source API did not start")
                time.sleep(0.02)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()
                context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")

                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        outside.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", local_only)
                page = context.new_page()
                page.set_default_timeout(8000)
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.goto(origin, wait_until="domcontentloaded")
                yield page
                browser.close()
        finally:
            server.should_exit = True
            thread.join(10)
            sock.close()
        self.assertEqual(outside, [])
        self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
