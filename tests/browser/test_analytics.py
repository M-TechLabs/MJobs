"""Mounted synthetic browser acceptance for profile-scoped analytics."""
from datetime import datetime, timedelta, timezone
import copy
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fixtures.browser_ports import bound_browser_socket
from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class AnalyticsBrowserTests(unittest.TestCase):
    def test_profile_analytics_is_mounted_scoped_and_keeps_unknowns_unknown(self):
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-analytics-browser-"))
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'analytics.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            alpha = {**copy.deepcopy(PROFILE), "id": "analytics-alpha", "name": "Analytics Alpha"}
            beta = {**copy.deepcopy(PROFILE), "id": "analytics-beta", "name": "Analytics Beta"}
            store.save_profile(alpha)
            store.save_profile(beta)
            occurred = _seed_alpha_analytics(store)
            occurred_day = datetime.fromisoformat(occurred).date().isoformat()

            original_report = __import__("apps.api.analytics", fromlist=["build_analytics_report"]).build_analytics_report
            delay_next_alpha = threading.Event()
            delayed_alpha_started = threading.Event()
            release_delayed_alpha = threading.Event()
            delayed_alpha_finished = threading.Event()

            def report_with_controlled_old_response(store_arg, profile_id, **kwargs):
                result = original_report(store_arg, profile_id, **kwargs)
                if profile_id == "analytics-alpha" and delay_next_alpha.is_set():
                    delay_next_alpha.clear()
                    delayed_alpha_started.set()
                    release_delayed_alpha.wait(timeout=10)
                    delayed_alpha_finished.set()
                return result

            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            unexpected_requests = []

            def local_get_only(route):
                request = route.request
                if urlsplit(request.url).netloc != urlsplit(origin).netloc or request.method != "GET":
                    unexpected_requests.append((request.method, request.url))
                    route.abort()
                else:
                    route.continue_()

            try:
                env = {
                    "MJOBS_DATABASE_URL": store.url,
                    "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
                    "MJOBS_OUTPUT_DIR": str(root / "outputs"),
                }
                with patch.dict(os.environ, env), patch(
                        "apps.api.analytics.build_analytics_report",
                        side_effect=report_with_controlled_old_response):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated analytics browser API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                        browser = playwright.chromium.launch(headless=True)
                        browser_cleanup.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        browser_cleanup.callback(context.close)
                        browser_cleanup.callback(release_delayed_alpha.set)
                        context.route("**/*", local_get_only)
                        page = context.new_page()
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("analytics-alpha")
                        page.get_by_role("button", name="Analytics", exact=True).click()

                        analytics = page.get_by_role("region", name="Analytics", exact=True)
                        expect(analytics.get_by_role("heading", name="Analytics", exact=True)).to_be_visible()
                        _expect_metric(analytics, "Jobs discovered", "3")
                        _expect_metric(analytics, "Applications created", "2")
                        _expect_metric(analytics, "Average match", "70.0 / 100")
                        _expect_metric(analytics, "Interview rate", "50.0%")
                        _expect_metric(analytics, "Rejection rate", "50.0%")
                        _expect_metric(analytics, "ATS success rate", "100.0%")
                        _expect_metric(analytics, "Manual-intervention rate", "50.0%")

                        jobs_over_time = analytics.get_by_role("region", name="Jobs over time")
                        applications_over_time = analytics.get_by_role("region", name="Applications over time")
                        expect(jobs_over_time.locator("li").filter(
                            has_text=f"{occurred_day} · 3")).to_be_visible()
                        expect(applications_over_time.locator("li").filter(
                            has_text=f"{occurred_day} · 2")).to_be_visible()

                        source_effectiveness = analytics.get_by_role("region", name="Source effectiveness", exact=True)
                        expect(source_effectiveness.get_by_role("row", name="greenhouse · Alpha Board 1 1 100.0%")).to_be_visible()
                        expect(source_effectiveness.get_by_role("row", name="greenhouse · Beta Board 1 1 100.0%")).to_be_visible()
                        company_effectiveness = analytics.get_by_role("region", name="Company-source effectiveness", exact=True)
                        expect(company_effectiveness.get_by_role("row", name="Example Employer · greenhouse 1 1 100.0%")).to_be_visible()
                        expect(company_effectiveness.get_by_role(
                            "row", name="Beta Fixture Employer · greenhouse 1 1 100.0%")).to_be_visible()
                        expect(source_effectiveness).to_contain_text(
                            "Source attribution is unavailable for 1 job; effectiveness for those jobs is unknown.")
                        expect(company_effectiveness).to_contain_text(
                            "Source attribution is unavailable for 1 job; effectiveness for those jobs is unknown.")
                        expect(analytics.get_by_role("region", name="Salary distribution")).to_contain_text("$90,000")
                        expect(analytics.get_by_role("region", name="Salary distribution")).to_contain_text("$120,000")
                        expect(analytics.get_by_text("those associations are not causal", exact=False)).to_be_visible()

                        profile_picker = page.locator("#active-profile")
                        profile_picker.select_option("analytics-beta")
                        _expect_metric(analytics, "Jobs discovered", "0")
                        _expect_metric(analytics, "Applications created", "0")
                        _expect_metric(analytics, "Average match", "Not enough recorded data")
                        _expect_metric(analytics, "Interview rate", "Not enough recorded data")
                        _expect_metric(analytics, "Rejection rate", "Not enough recorded data")
                        _expect_metric(analytics, "ATS success rate", "Not enough recorded data")
                        _expect_metric(analytics, "Manual-intervention rate", "Not enough recorded data")
                        expect(analytics.get_by_role("region", name="Jobs over time")).to_contain_text(
                            "No recorded activity in this window.")
                        expect(analytics.get_by_role("region", name="Applications over time")).to_contain_text(
                            "No recorded activity in this window.")
                        expect(analytics.get_by_role("region", name="Salary distribution")).to_contain_text(
                            "No jobs with a parseable salary are recorded in this window.")

                        # A prior Alpha report arrives after Beta is selected. It must not replace
                        # the current profile's intentionally empty/unknown analytics.
                        delay_next_alpha.set()
                        with page.expect_request(
                                lambda request: request.method == "GET"
                                and urlsplit(request.url).path == "/profiles/analytics-alpha/analytics"):
                            profile_picker.select_option("analytics-alpha")
                        self.assertTrue(delayed_alpha_started.wait(timeout=10),
                                        "The delayed old-profile analytics request did not start")
                        profile_picker.select_option("analytics-beta")
                        _expect_metric(analytics, "Jobs discovered", "0")
                        with page.expect_response(
                                lambda response: response.request.method == "GET"
                                and urlsplit(response.url).path == "/profiles/analytics-alpha/analytics"):
                            release_delayed_alpha.set()
                        self.assertTrue(delayed_alpha_finished.wait(timeout=10),
                                        "The delayed old-profile response did not finish")
                        _expect_metric(analytics, "Jobs discovered", "0")
                        _expect_metric(analytics, "Applications created", "0")
                        expect(analytics.get_by_text("Alpha Board", exact=False)).to_have_count(0)
                        self.assertEqual(unexpected_requests, [])
            finally:
                release_delayed_alpha.set()
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                if thread.is_alive():
                    self.fail("Isolated analytics API server did not stop")


def _expect_metric(dashboard, title, expected_value):
    heading = dashboard.get_by_role("heading", name=title, exact=True)
    expect(heading).to_have_count(1)
    expect(heading.locator("..").locator("strong")).to_have_text(expected_value)


def _seed_alpha_analytics(store):
    occurred = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    profile_version = store.profile("analytics-alpha")["version"]
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), [
            {"id": "analytics-company", "name": "Example Employer", "domain": "example.test",
             "parent_company_id": None, "relationship_type": None},
            {"id": "analytics-company-beta", "name": "Beta Fixture Employer", "domain": "beta.example",
             "parent_company_id": None, "relationship_type": None},
        ])
        for source_id, name in (("alpha-source", "Alpha Board"), ("beta-source", "Beta Board")):
            connection.execute(m.job_sources.insert().values(
                id=source_id, provider="greenhouse", tenant="fixture", name=name,
                enabled=True, strategy="API", capabilities={}, poll_interval=3600,
                concurrency=1, request_timeout=5, rate_limit=30, jitter_seconds=0,
                health_status="HEALTHY", jobs_seen=1,
            ))
        connection.execute(m.company_sources.insert().values(
            id="alpha-company-source", company_id="analytics-company", provider="greenhouse",
            tenant="fixture", endpoint="https://boards.example.test/alpha",
            discovered_automatically=False, collector_source_id="alpha-source",
        ))
        connection.execute(m.company_sources.insert().values(
            id="beta-company-source", company_id="analytics-company-beta", provider="greenhouse",
            tenant="fixture-beta", endpoint="https://boards.example.test/beta",
            discovered_automatically=False, collector_source_id="beta-source",
        ))
        connection.execute(m.source_quality_observations.insert(), [
            {"id": "analytics-quality-alpha", "configured_source_id": None,
             "company_source_id": "alpha-company-source",
             "source_endpoint": "https://boards.example.test/alpha", "observed_at": occurred,
             "succeeded": True, "available": True, "enumerated": 1, "accepted": 1},
            {"id": "analytics-quality-beta", "configured_source_id": None,
             "company_source_id": "beta-company-source",
             "source_endpoint": "https://boards.example.test/beta", "observed_at": occurred,
             "succeeded": True, "available": True, "enumerated": 1, "accepted": 1},
        ])
        for number, (source_id, salary, score) in enumerate((
                ("alpha-source", (80000, 100000), 80.0),
                ("beta-source", (100000, 140000), 60.0)), start=1):
            job_id = f"analytics-job-{number}"
            posting_id = f"analytics-posting-{number}"
            snapshot_id = f"analytics-snapshot-{number}"
            connection.execute(m.jobs.insert().values(
                id=job_id,
                company_id="analytics-company" if number == 1 else "analytics-company-beta",
                requisition=f"analytics-req-{number}",
                title=f"Analytics Role {number}", description="Synthetic analytics fixture",
                skills=[], location="Remote", remote_type="REMOTE",
                attributes={"salary_min": salary[0], "salary_max": salary[1],
                            "salary_currency": "USD", "salary_period": "YEAR"},
            ))
            connection.execute(m.postings.insert().values(
                id=posting_id, job_id=job_id, source=f"https://boards.example.test/{number}",
                source_job_id=f"native-{number}", source_url="https://boards.example.test/jobs",
                application_url="https://boards.example.test/apply", raw={}, fetched_at=occurred,
            ))
            connection.execute(m.posting_snapshots.insert().values(
                id=snapshot_id, posting_id=posting_id, raw={}, sha256=("b" * 63) + str(number),
                retrieved_at=occurred,
            ))
            connection.execute(m.posting_value_candidates.insert().values(
                id=f"analytics-candidate-{number}", posting_id=posting_id,
                posting_snapshot_id=snapshot_id,
                company_source_id="alpha-company-source" if number == 1 else "beta-company-source",
                quality_observation_id=("analytics-quality-alpha" if number == 1
                                        else "analytics-quality-beta"),
                observed_at=occurred,
                normalized={"attributes": {"source_id": source_id}},
                application_url="https://boards.example.test/apply",
            ))
            connection.execute(m.matches.insert().values(
                id=f"analytics-match-{number}", job_id=job_id, profile_id="analytics-alpha",
                profile_version=profile_version,
                score=score, missing=[], components={},
            ))
            connection.execute(m.audit.insert().values(
                id=f"analytics-discovery-{number}", entity_id="analytics-alpha",
                action="JOB_DISCOVERED", payload={"job_id": job_id}, timestamp=occurred,
            ))
            if number == 1:
                application_id = "analytics-application-1"
                connection.execute(m.routes.insert().values(
                    id="analytics-route-1", job_id=job_id, company_id="analytics-company",
                    provider="greenhouse", tenant="fixture", requisition="analytics-req-1",
                    url="https://boards.example.test/apply",
                ))
                connection.execute(m.applications.insert().values(
                    id=application_id, job_id=job_id, route_id="analytics-route-1",
                    profile_id="analytics-alpha", profile_version=profile_version,
                    state="CONFIRMED", target="MOCK", fact_ids=[], trace=[], document_version=1,
                    confirmation={"fixture": True}, created_at=occurred, submitted_at=occurred,
                ))
                connection.execute(m.attempts.insert().values(
                    id="analytics-attempt-1", application_id=application_id,
                    state="CONFIRMED", steps=[], started_at=occurred,
                ))
            elif number == 2:
                connection.execute(m.routes.insert().values(
                    id="analytics-route-2", job_id=job_id, company_id="analytics-company-beta",
                    provider="greenhouse", tenant="fixture-beta", requisition="analytics-req-2",
                    url="https://boards.example.test/apply-2",
                ))
                connection.execute(m.applications.insert().values(
                    id="analytics-application-2", job_id=job_id, route_id="analytics-route-2",
                    profile_id="analytics-alpha", profile_version=profile_version,
                    state="REVIEW_REQUIRED", target="MOCK", fact_ids=[], trace=[], document_version=1,
                    confirmation=None, created_at=occurred, submitted_at=None,
                ))
                connection.execute(m.attempts.insert().values(
                    id="analytics-attempt-2", application_id="analytics-application-2",
                    state="REVIEW_REQUIRED", steps=[], started_at=occurred,
                ))
        connection.execute(m.jobs.insert().values(
            id="analytics-job-unattributed", company_id="analytics-company",
            requisition="analytics-req-unattributed", title="Unattributed fixture role",
            description="No persisted source association", skills=[], location="Remote",
            remote_type="REMOTE", attributes={},
        ))
        connection.execute(m.audit.insert().values(
            id="analytics-discovery-unattributed", entity_id="analytics-alpha",
            action="JOB_DISCOVERED", payload={"job_id": "analytics-job-unattributed"},
            timestamp=occurred,
        ))
    set_application_pipeline_status(
        store, "analytics-alpha", "analytics-application-1", "INTERVIEW", "analytics-status-1",
    )
    set_application_pipeline_status(
        store, "analytics-alpha", "analytics-application-2", "REJECTED", "analytics-status-2",
    )
    return occurred
