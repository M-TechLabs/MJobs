"""Connected headless browser proof for MJ-REQ-147 destination explanations."""
import copy
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class RouteDestinationExplanationBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-route-explanation-147-browser-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'route-explanation-147.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.company_id = "company-route-explanation-147"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": self.company_id,
                "name": "Synthetic Apply All Employer",
                "domain": "apply-all.example.invalid",
            })
            upsert(connection, m.company_ats_tenants, {
                "id": "tenant-route-explanation-147",
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant_identifier": "acmetwo",
                "organization_identifier": "acmetwo",
                "board_identifier": "acmetwo",
                "confidence": 0.96,
                "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-12-01T00:00:00Z",
                "last_seen_at": "2026-12-01T00:00:00Z",
            })
        self.env = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _start_server(self):
        app = create_app(
            self.store,
            "http://127.0.0.1:1",
            ROOT,
            "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE",
        )
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [sock]},
            daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                sock.close()
                self.fail("Isolated route-explanation API did not start")
            time.sleep(0.02)

        def shutdown():
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()

        self.addCleanup(shutdown)
        return origin

    def _seed_four_to_one_job(self):
        job_id = identity("route-explanation-147", "four-to-one")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "123",
                "title": "Platform Engineer 147",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            routes = [
                ("route-dice", "dice-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice"),
                ("route-hiring", "hiring-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiring"),
                ("route-remote", "remote-opaque-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("route-company", "company-opaque-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ]
            for route_id, requisition, url in routes:
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_id,
                    "company_id": self.company_id,
                    "provider": "greenhouse",
                    "tenant": "acmetwo",
                    "requisition": requisition,
                    "url": url,
                })
            postings = [
                ("listing-dice", "dice", "dice-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("listing-hiring", "hiringcafe", "hiring-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123?utm_source=hiring"),
                ("listing-remote", "remoterocket", "remote-123",
                 "https://boards.greenhouse.io/acmetwo/jobs/123"),
                ("listing-company", "company-page", "company-123",
                 "https://job-boards.greenhouse.io/acmetwo/jobs/123"),
            ]
            for posting_id, source, source_job_id, url in postings:
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": job_id,
                    "source": source,
                    "source_job_id": source_job_id,
                    "source_url": f"https://{source}.example.invalid/{source_job_id}",
                    "application_url": url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-20T12:00:00Z",
                })
        return job_id

    def _seed_unmatched_posting_job(self):
        job_id = identity("route-explanation-147", "unmatched")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": job_id,
                "company_id": self.company_id,
                "requisition": "555",
                "title": "Unmatched Posting Engineer 147",
                "description": "Build synthetic Python services.",
                "skills": ["Python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-single",
                "job_id": job_id,
                "company_id": self.company_id,
                "provider": "greenhouse",
                "tenant": "acmetwo",
                "requisition": "opaque-single",
                "url": "https://boards.greenhouse.io/acmetwo/jobs/555",
            })
            upsert(connection, m.postings, {
                "id": "posting-unrelated",
                "job_id": job_id,
                "source": "unrelated-board",
                "source_job_id": "unrelated-555",
                "source_url": "https://unrelated.example.invalid/555",
                "application_url": "https://unrelated.example.invalid/apply/999",
                "raw": {"source": "unrelated-board", "synthetic": True},
                "fetched_at": "2026-12-20T12:00:00Z",
            })
        return job_id

    def _prepare_all_distinct_application(self, job_id):
        client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(client.close)
        admitted = client.post("/applications", json={
            "profile_id": str(PROFILE["id"]),
            "job_id": job_id,
            "request_id": "apply-all-sources-147-browser",
            "expected_profile_version": (
                self.store.profile(str(PROFILE["id"]))["version"]
            ),
            "route_mode": "ALL_DISTINCT",
        })
        self.assertEqual(admitted.status_code, 202, admitted.text)
        data = admitted.json()
        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("All Sources preparation must not submit"),
        ):
            result = execute_operation(data["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        return data

    def test_job_and_application_explanations_render_four_listings_to_one_destination(self):
        job_id = self._seed_four_to_one_job()
        prepared = self._prepare_all_distinct_application(job_id)
        selected_route_id = prepared["route_ids"][0]
        origin = self._start_server()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            external, errors = [], []

            def local_only(route):
                parsed = urlsplit(route.request.url)
                if parsed.netloc != urlsplit(origin).netloc:
                    external.append(route.request.url)
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", local_only)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin, wait_until="domcontentloaded")
            page.get_by_label("Active profile", exact=True).select_option(str(PROFILE["id"]))

            # 1. Job-detail destination explanation
            page.get_by_role("button", name=re.compile(r"^Jobs(?:\s|$)")).click()
            page.get_by_role("button", name=re.compile("Platform Engineer 147")).click()
            job_explanation = page.get_by_role(
                "region", name="Destination resolution explanation", exact=True,
            )
            expect(job_explanation).to_be_visible()
            expect(job_explanation.get_by_role("heading", level=4)).to_have_text(
                "Why these sources resolve to these destinations",
            )
            expect(job_explanation).to_contain_text(
                "4 source listing(s) resolved to 1 application destination",
            )
            expect(job_explanation).to_contain_text(
                "preparation records one application bound to that destination",
            )
            expect(job_explanation).to_contain_text("greenhouse · acmetwo · 123")
            for listing in (
                "dice · dice-123",
                "hiringcafe · hiring-123",
                "remoterocket · remote-123",
                "company-page · company-123",
            ):
                expect(job_explanation).to_contain_text(listing)
            expect(job_explanation).to_contain_text(
                "does not submit it to an employer",
            )

            # 2. Saved application destination explanation
            navigate_to_tab(page, "Applications")
            page.get_by_role("button", name=re.compile("Platform Engineer 147")).click()
            review = page.get_by_role("region", name="Application review", exact=True)
            expect(review).to_be_visible()
            app_explanation = review.get_by_role(
                "region", name="Saved application destination explanation", exact=True,
            )
            expect(app_explanation).to_be_visible()
            expect(app_explanation.get_by_role("heading", level=4)).to_have_text(
                "Why these sources resulted in this application",
            )
            expect(app_explanation).to_contain_text(
                f"Persisted application route: {selected_route_id} · ALL_DISTINCT · 1 persisted route choice(s).",
            )
            expect(app_explanation).to_contain_text("selected application route")
            expect(app_explanation).to_contain_text("greenhouse · acmetwo · 123")
            expect(app_explanation).to_contain_text(
                "does not submit it to an employer",
            )

            browser.close()
            self.assertEqual(external, [])
            self.assertEqual(errors, [])

        with self.store.engine.connect() as connection:
            applications = connection.execute(select(m.applications)).mappings().all()
            attempts = connection.execute(select(m.attempts)).mappings().all()
        self.assertEqual(len(applications), 1)
        self.assertEqual(len(attempts), 0)

    def test_unmatched_source_listing_renders_separately(self):
        self._seed_unmatched_posting_job()
        origin = self._start_server()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context()
            external, errors = [], []

            def local_only(route):
                parsed = urlsplit(route.request.url)
                if parsed.netloc != urlsplit(origin).netloc:
                    external.append(route.request.url)
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", local_only)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin, wait_until="domcontentloaded")
            page.get_by_label("Active profile", exact=True).select_option(str(PROFILE["id"]))
            page.get_by_role("button", name=re.compile(r"^Jobs(?:\s|$)")).click()
            page.get_by_role("button", name=re.compile("Unmatched Posting Engineer 147")).click()
            job_explanation = page.get_by_role(
                "region", name="Destination resolution explanation", exact=True,
            )
            expect(job_explanation).to_be_visible()
            expect(job_explanation).to_contain_text("greenhouse · acmetwo · 555")
            expect(job_explanation).to_contain_text(
                "No source listings matched this saved route.",
            )
            expect(job_explanation).to_contain_text(
                "Unmatched source listings are not counted toward any destination:",
            )
            unmatched_list = job_explanation.get_by_role(
                "list", name="Unmatched source listings", exact=True,
            )
            expect(unmatched_list).to_contain_text(
                "unrelated-board · unrelated-555 — could not be matched to a saved route",
            )
            browser.close()
            self.assertEqual(external, [])
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
