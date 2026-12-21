"""Mounted synthetic proof of source-candidate posting lineage readback."""
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.source_candidates.catalogue import record_capture
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class SourceCandidatePostingLineageBrowserTests(unittest.TestCase):
    def test_supported_feed_posting_link_survives_reload_and_legacy_profile_stays_unknown(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-posting-lineage-517-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'posting-lineage.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(copy.deepcopy(PROFILE))
            store.save_profile({
                **copy.deepcopy(PROFILE), "id": "legacy",
                "name": "Legacy Synthetic Applicant", "email": "legacy@example.invalid",
            })

            endpoint = "https://employer.example/jobs.json"
            application_url = "https://jobs.example-ats.invalid/apply/lineage-role-517"
            feed_items = [{
                "id": "lineage-role-517", "title": "Synthetic Posting Lineage Engineer",
                "content_text": "Maintain fictional posting identity records.",
                "url": application_url,
            }]
            pages = {
                "https://employer.example/": SimpleNamespace(
                    url="https://employer.example/",
                    text='Synthetic Lineage Employer <a href="/careers">Careers</a>',
                    history=(),
                ),
                "https://employer.example/careers": SimpleNamespace(
                    url="https://employer.example/careers",
                    text='<link rel="alternate" type="application/feed+json" href="/jobs.json">',
                    history=(),
                ),
                endpoint: SimpleNamespace(
                    url=endpoint,
                    text=json.dumps({
                        "version": "https://jsonfeed.org/version/1.1", "items": feed_items,
                    }),
                    history=(),
                ),
            }
            provider_requests = []

            class SyntheticSupportedTransport:
                fixture_only = True
                bounded_redirects = True

                def __init__(self, origin, check=None):
                    self.origin = origin
                    self.check = check or (lambda: None)

                def allowed(self, url):
                    return url in pages

                def get(self, url):
                    self.check()
                    provider_requests.append(url)
                    if url not in pages:
                        raise AssertionError("Unexpected synthetic provider request")
                    return pages[url]

                def close(self):
                    return None

            app = create_app(
                store, "http://127.0.0.1:1", root,
                "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread_started = False
            outside_requests = []
            unexpected_requests = []
            candidate_reads = {}
            try:
                with patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": store.url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_MOCK_ORIGIN": origin,
                    "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                    "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                }), patch("workers.tasks.MockClient", SyntheticSupportedTransport):
                    thread.start()
                    thread_started = True
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated posting-lineage API did not start")
                        time.sleep(0.02)

                    queued_response = httpx.post(
                        f"{origin}/companies/discovery",
                        json={
                            "company_name": "Synthetic Lineage Employer",
                            "company_website": "https://employer.example/",
                            "reason": "USER_ADDED_COMPANY", "profile_id": "fixture",
                            "request_id": "synthetic-posting-lineage-517",
                        },
                        timeout=10,
                    )
                    self.assertEqual(queued_response.status_code, 202, queued_response.text)
                    queued = queued_response.json()
                    self.assertEqual(queued["status"], "QUEUED", queued)
                    from workers.tasks import execute_operation
                    completed = execute_operation(queued["operation_id"])
                    self.assertEqual(completed["status"], "COMPLETED", completed)

                    with store.engine.connect() as connection:
                        source = connection.execute(select(m.company_sources).where(
                            m.company_sources.c.endpoint == endpoint,
                        )).mappings().one()
                        posting = connection.execute(select(m.postings).where(
                            m.postings.c.source == "company-feed:" + source["id"],
                            m.postings.c.source_job_id == identity(
                                "company-feed:" + source["id"], "lineage-role-517",
                            ),
                        )).mappings().one()
                    posting = dict(posting)
                    with store.engine.begin() as connection:
                        record_capture(
                            connection,
                            profile_id="legacy",
                            request_id="legacy-candidate-without-posting-517",
                            job_id=posting["job_id"],
                            application_id=None,
                            discovery_origin=None,
                            source_url=endpoint,
                            application_url=application_url,
                            capture_method="MANUAL_CAPTURE",
                            origin_attribution="UNKNOWN",
                            evidence_status="PARTIAL",
                        )

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = None
                        try:
                            context = browser.new_context(service_workers="block")

                            def local_reads_only(route):
                                request = route.request
                                parsed = urlsplit(request.url)
                                if parsed.scheme != "http" or parsed.netloc != urlsplit(origin).netloc:
                                    outside_requests.append(request.url)
                                    route.abort()
                                    return
                                if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                    unexpected_requests.append((request.method, parsed.path))
                                    route.abort()
                                    return
                                if request.method == "GET" and parsed.path == "/source-candidates":
                                    profile_id = parse_qs(parsed.query).get("profile_id", [None])[0]
                                    candidate_reads[profile_id] = route.fetch()
                                    try:
                                        route.fulfill(response=candidate_reads[profile_id])
                                    except Exception:
                                        # Browser shutdown can dispose an
                                        # in-flight read after all assertions
                                        # have completed; do not hide failures
                                        # while the context is still active.
                                        if context is None or not context.is_closed():
                                            raise
                                    return
                                route.continue_()

                            context.route("**/*", local_reads_only)
                            page = context.new_page()
                            page.set_default_timeout(8000)
                            page.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                            page.goto(origin, wait_until="domcontentloaded")
                            page.locator("#active-profile").select_option("fixture")
                            page.get_by_role("button", name="Sources", exact=True).click()

                            fixture_card = page.get_by_role(
                                "article", name="Source candidate jobs.example-ats.invalid", exact=True,
                            )
                            expect(fixture_card).to_be_visible()
                            expect(fixture_card).to_contain_text(
                                "Linked job: Synthetic Posting Lineage Engineer at Synthetic Lineage Employer"
                            )
                            expect(fixture_card).to_contain_text(f"Linked posting: {posting['id']}")
                            expect(fixture_card).to_contain_text("Collection is disabled")
                            expect(fixture_card.get_by_role(
                                "button", name="Enable collection", exact=True,
                            )).to_have_count(0)
                            fixture_payload = candidate_reads["fixture"].json()["candidates"]
                            fixture_candidate = fixture_payload[0]
                            fixture_observation = fixture_candidate["observations"][0]
                            self.assertEqual(fixture_candidate["profile_id"], "fixture")
                            self.assertFalse(fixture_candidate["collection_enabled"])
                            self.assertEqual(len(fixture_candidate["observations"]), 1)
                            self.assertEqual(fixture_observation["job_id"], posting["job_id"])
                            self.assertEqual(fixture_observation["posting_id"], posting["id"])

                            page.reload(wait_until="domcontentloaded")
                            page.locator("#active-profile").select_option("fixture")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            fixture_card = page.get_by_role(
                                "article", name="Source candidate jobs.example-ats.invalid", exact=True,
                            )
                            expect(fixture_card).to_contain_text(f"Linked posting: {posting['id']}")
                            self.assertEqual(
                                candidate_reads["fixture"].json()["candidates"][0]
                                ["observations"][0]["posting_id"], posting["id"],
                            )

                            page.locator("#active-profile").select_option("legacy")
                            page.get_by_role("button", name="Sources", exact=True).click()
                            legacy_card = page.get_by_role(
                                "article", name="Source candidate jobs.example-ats.invalid", exact=True,
                            )
                            expect(legacy_card).to_be_visible()
                            expect(legacy_card).to_contain_text(
                                "Linked job: Synthetic Posting Lineage Engineer at Synthetic Lineage Employer"
                            )
                            expect(legacy_card).to_contain_text("Linked posting: Unknown")
                            legacy_observation = candidate_reads["legacy"].json()["candidates"][0]["observations"][0]
                            self.assertEqual(candidate_reads["legacy"].json()["candidates"][0]["profile_id"], "legacy")
                            self.assertFalse(candidate_reads["legacy"].json()["candidates"][0]["collection_enabled"])
                            self.assertEqual(
                                len(candidate_reads["legacy"].json()["candidates"][0]["observations"]), 1,
                            )
                            self.assertEqual(legacy_observation["job_id"], posting["job_id"])
                            self.assertIsNone(legacy_observation.get("posting_id"))
                            self.assertFalse(any(
                                row["id"] == posting["id"]
                                for row in candidate_reads["legacy"].json()["candidates"][0]["observations"]
                            ))
                            self.assertEqual(outside_requests, [])
                            self.assertEqual(unexpected_requests, [])
                            self.assertEqual(provider_requests, [
                                "https://employer.example/",
                                "https://employer.example/careers",
                                endpoint,
                            ])
                        finally:
                            try:
                                if context is not None:
                                    context.close()
                            finally:
                                browser.close()
            finally:
                try:
                    server.should_exit = True
                    if thread_started:
                        thread.join(timeout=10)
                        self.assertFalse(thread.is_alive(), "Isolated posting-lineage API must stop")
                finally:
                    try:
                        sock.close()
                    finally:
                        store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
