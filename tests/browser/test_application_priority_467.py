"""Connected loopback evidence ordering for MJ-REF-056."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import unittest

from playwright.sync_api import expect, sync_playwright
import uvicorn
from sqlalchemy import insert

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ApplicationPriority467BrowserTests(unittest.TestCase):
    def test_authoritative_closed_job_stays_below_open_job_despite_newer_aggregator(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-priority-467-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'priority.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            profile = {**PROFILE, "id": "priority-467-profile"}
            store.save_profile(profile)
            profile_version = store.profile(profile["id"])["version"]
            now = datetime.now(timezone.utc)
            old_observation = (now - timedelta(days=2)).isoformat()
            newer_observation = (now - timedelta(minutes=2)).isoformat()
            posted = (now - timedelta(days=12)).isoformat()
            updated = (now - timedelta(days=5)).isoformat()
            first_seen = (now - timedelta(days=10)).isoformat()
            jobs = [
                {"id": "priority-467-open", "company_id": "priority-467-open-co",
                 "title": "Open Synthetic Engineer", "source": "VERIFIED_EMPLOYER",
                 "attributes": {"status": "ACTIVE", "reported_posted_at": posted,
                                "updated_at": updated, "first_seen_at": first_seen,
                                "lifecycle": {
                     "authority": "VERIFIED_EMPLOYER", "source": "synthetic employer record",
                     "observed_at": old_observation}}},
                {"id": "priority-467-closed", "company_id": "priority-467-closed-co",
                 "title": "Closed Synthetic Engineer", "source": "VERIFIED_EMPLOYER",
                 "attributes": {"status": "CLOSED", "lifecycle": {
                     "authority": "VERIFIED_EMPLOYER", "source": "synthetic employer record",
                     "observed_at": old_observation}}},
            ]
            with store.engine.begin() as connection:
                for row in jobs:
                    connection.execute(insert(m.companies).values(
                        id=row["company_id"], name="Synthetic " + row["id"], domain="",
                    ))
                    connection.execute(insert(m.jobs).values(
                        id=row["id"], company_id=row["company_id"], requisition=row["id"],
                        title=row["title"], description="Synthetic private fixture",
                        skills=["systems"], location="Remote", remote_type="REMOTE",
                        attributes=row["attributes"],
                    ))
                    connection.execute(insert(m.matches).values(
                        id="match-" + row["id"], job_id=row["id"],
                        profile_id=profile["id"], profile_version=profile_version,
                        score=80.0, missing=[], components={},
                    ))
                    connection.execute(insert(m.routes).values(
                        id="route-" + row["id"], job_id=row["id"],
                        company_id=row["company_id"], provider="synthetic",
                        tenant="synthetic", requisition=row["id"],
                        url="https://employer.example.test/apply/" + row["id"],
                    ))
                    connection.execute(insert(m.postings).values(
                        id="posting-employer-" + row["id"], job_id=row["id"],
                        source="VERIFIED_EMPLOYER", source_job_id="employer-" + row["id"],
                        source_url="https://employer.example.test/jobs/" + row["id"],
                        application_url="https://employer.example.test/apply/" + row["id"],
                        raw={"fixture": "synthetic employer evidence"}, fetched_at=old_observation,
                    ))
                connection.execute(insert(m.postings).values(
                    id="posting-new-aggregator", job_id="priority-467-closed",
                    source="SYNTHETIC_AGGREGATOR", source_job_id="aggregator-closed",
                    source_url="https://aggregator.example.test/jobs/closed",
                    application_url="https://aggregator.example.test/apply/closed",
                    raw={"fixture": "newer aggregator observation"},
                    fetched_at=newer_observation,
                ))

            store.engine.dispose()
            store = Store(database_url)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="PERSONAL"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            browser = context = None
            unexpected_origins = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated priority API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    try:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context()

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                unexpected_origins.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.goto(origin, wait_until="domcontentloaded")
                        page.evaluate(f"localStorage.setItem('mjobs-profile', '{profile['id']}')")
                        page.reload(wait_until="domcontentloaded")
                        expect(page.get_by_label("Active profile", exact=True)).to_have_value(profile["id"])

                        with page.expect_response(lambda response:
                                response.url.startswith(origin + "/jobs?")
                                and "sort=application_priority" in response.url) as ranked_response:
                            page.get_by_label("Sort", exact=True).select_option("application_priority")
                        request_params = parse_qs(urlsplit(ranked_response.value.url).query)
                        self.assertEqual(request_params.get("profile_id"), [profile["id"]])
                        self.assertEqual(request_params.get("sort"), ["application_priority"])
                        self.assertNotIn("search_profile_id", request_params)
                        result = ranked_response.value.json()["jobs"]
                        self.assertEqual([item["id"] for item in result],
                                         ["priority-467-open", "priority-467-closed"])
                        closed = result[1]
                        self.assertTrue(closed["application_priority_closed"])
                        self.assertIn("CLOSED", closed["application_priority_lifecycle_evidence"])
                        self.assertEqual(closed["attributes"]["status"], "CLOSED")
                        self.assertEqual(closed["attributes"]["lifecycle"]["authority"],
                                         "VERIFIED_EMPLOYER")
                        self.assertEqual(set(closed["posting_sources"]),
                                         {"VERIFIED_EMPLOYER", "SYNTHETIC_AGGREGATOR"})
                        self.assertGreater(newer_observation, old_observation)
                        expect(page.locator(".job-list .job-card .job-card-title").first).to_have_text(
                            "Open Synthetic Engineer")
                        self.assertEqual(result[0]["posting_dates"], {
                            "posted_at": posted, "updated_at": updated, "first_seen_at": first_seen,
                        })
                        self.assertEqual(closed["posting_dates"], {
                            "posted_at": None, "updated_at": None, "first_seen_at": None,
                        })
                        page.locator(".job-list .job-card").filter(
                            has_text="Open Synthetic Engineer").click()
                        dates = page.get_by_role("region", name="Application priority explanation")
                        grouping = dates.locator('dl[aria-label="Posting dates"]')
                        expect(grouping.locator("dt")).to_have_text(["Posted", "Updated", "First seen"])
                        expect(grouping.locator("dd")).to_have_text([
                            posted[:10], updated[:10], first_seen[:10],
                        ])
                        factors = dates.get_by_role("list", name="Priority factors")
                        posting_age = factors.locator("li.fact").filter(
                            has=page.get_by_role("heading", name="Posting age", exact=True))
                        expect(posting_age).to_contain_text("The reported posting date is 12.0 days old.")
                        update_age = factors.locator("li.fact").filter(
                            has=page.get_by_role("heading", name="Source update age", exact=True))
                        expect(update_age).to_contain_text("The source-reported update date is 5.0 days old.")
                        collection_freshness = factors.locator("li.fact").filter(
                            has=page.get_by_role("heading", name="Source freshness", exact=True))
                        expect(collection_freshness).to_contain_text("The source was last observed 48.0 hours ago.")
                        route_state = factors.locator("li.fact").filter(
                            has=page.get_by_role("heading", name="Application route state", exact=True))
                        expect(route_state).to_contain_text("Application route state is unknown")
                        page.locator(".job-list .job-card").filter(
                            has_text="Closed Synthetic Engineer").click()
                        expect(grouping.locator("dd")).to_have_text(["Unknown", "Unknown", "Unknown"])
                        self.assertEqual(unexpected_origins, [])
                    finally:
                        if context is not None:
                            context.close()
                        if browser is not None:
                            browser.close()
            finally:
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated priority API did not stop")
