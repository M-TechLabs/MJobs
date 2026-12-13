"""Mounted synthetic browser acceptance for the eleven dashboard counters."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import copy
from contextlib import ExitStack
import os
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
from services.audit_history import record_company_discovered
from services.company_discovery.sources import upsert_company_job_source
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
METRICS_ALPHA = {
    "Jobs discovered today": 1,
    "Unique jobs": 4,
    "Duplicates merged": 1,
    "New companies": 1,
    "Direct company sources added": 1,
    "Strong matches": 1,
    "Applications prepared": 3,
    "Applications submitted": 1,
    "Manual reviews": 1,
    "Interviews": 1,
    "Offers": 1,
}
METRICS_BETA = {
    "Jobs discovered today": 1,
    "Unique jobs": 4,
    "Duplicates merged": 1,
    "New companies": 1,
    "Direct company sources added": 1,
    "Strong matches": 1,
    "Applications prepared": 1,
    "Applications submitted": 0,
    "Manual reviews": 1,
    "Interviews": 0,
    "Offers": 1,
}


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class DashboardMetricsBrowserTests(unittest.TestCase):
    def test_all_dashboard_metrics_are_mounted_and_profile_scoped(self):
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="mjobs-dashboard-metrics-browser-"))
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'dashboard.db').as_posix()}")
            cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({**copy.deepcopy(PROFILE), "id": "metrics-profile", "name": "Metrics profile"})
            store.save_profile({**copy.deepcopy(PROFILE), "id": "other-profile", "name": "Other profile",
                                "email": "other@example.test"})
            profile_version = store.profile("metrics-profile")["version"]
            other_version = store.profile("other-profile")["version"]
            fixed_now = datetime.now(timezone.utc).replace(microsecond=0)
            today = fixed_now.date()
            today_timestamp = fixed_now.isoformat()
            yesterday = (fixed_now - timedelta(days=1)).isoformat()
            _seed_dashboard_catalogue(store, profile_version, other_version, today_timestamp, yesterday)

            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            unexpected_requests = []

            class FixedDashboardClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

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
                        "services.analytics.dashboard_metrics.datetime", FixedDashboardClock):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated dashboard metrics API did not start")
                        time.sleep(0.02)

                    with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                        browser = playwright.chromium.launch(headless=True)
                        browser_cleanup.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        browser_cleanup.callback(context.close)
                        context.route("**/*", local_get_only)
                        page = context.new_page()
                        page.goto(origin, wait_until="domcontentloaded")
                        profile_picker = page.locator("#active-profile")
                        profile_picker.select_option("metrics-profile")
                        page.get_by_role("button", name="Dashboard", exact=True).click()

                        dashboard = page.locator("#dashboard")
                        expect(dashboard.get_by_role("heading", name="Dashboard metrics", exact=True)).to_be_visible()
                        expect(dashboard).to_contain_text(f"As of {today.isoformat()} (UTC).")
                        _assert_visible_metric_set(dashboard, METRICS_ALPHA)
                        expect(dashboard.get_by_role(
                            "article", name="Jobs discovered today: 1")).to_contain_text("Workspace")
                        expect(dashboard.get_by_role(
                            "article", name="Strong matches: 1")).to_contain_text("Selected profile")
                        expect(dashboard).to_contain_text("local MOCK confirmations are excluded.")

                        # Workspace totals remain stable while profile outcomes switch to the
                        # other profile's own current matches and user-reported statuses.
                        profile_picker.select_option("other-profile")
                        _assert_visible_metric_set(dashboard, METRICS_BETA)
                        expect(dashboard).to_contain_text(f"As of {today.isoformat()} (UTC).")
                        self.assertEqual(unexpected_requests, [])
            finally:
                server.should_exit = True
                if thread.ident is not None:
                    thread.join(timeout=5)
                if thread.is_alive():
                    self.fail("Isolated dashboard metrics API server did not stop")


def _assert_visible_metric_set(dashboard, expected):
    for label, count in expected.items():
        card = dashboard.get_by_role("article", name=f"{label}: {count}", exact=True)
        expect(card).to_be_visible()
        expect(card.locator("h3")).to_have_text(label)
        expect(card.locator(".dashboard-metric-value")).to_have_text(str(count))


def _seed_dashboard_catalogue(store, profile_version, other_version, today_timestamp, yesterday):
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), [
            {"id": "metrics-company", "name": "Metrics Company", "domain": "metrics.example"},
            {"id": "second-company", "name": "Second Company", "domain": "second.example"},
        ])
        connection.execute(m.jobs.insert(), [
            {"id": "job-strong", "company_id": "metrics-company", "requisition": "strong",
             "title": "Systems Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": today_timestamp}},
            {"id": "job-other", "company_id": "metrics-company", "requisition": "other",
             "title": "Platform Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": yesterday}},
            {"id": "job-prepared", "company_id": "second-company", "requisition": "prepared",
             "title": "Support Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": yesterday}},
            {"id": "job-external", "company_id": "second-company", "requisition": "external",
             "title": "External Application", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": today_timestamp}},
        ])
        connection.execute(m.postings.insert(), [
            {"id": "posting-strong-a", "job_id": "job-strong", "source": "feed-a",
             "source_job_id": "strong-a", "source_url": "https://example.test/a",
             "application_url": "https://example.test/apply/a", "raw": {},
             "fetched_at": today_timestamp},
            {"id": "posting-strong-b", "job_id": "job-strong", "source": "feed-b",
             "source_job_id": "strong-b", "source_url": "https://example.test/b",
             "application_url": "https://example.test/apply/b", "raw": {},
             "fetched_at": today_timestamp},
            {"id": "posting-other", "job_id": "job-other", "source": "feed-a",
             "source_job_id": "other", "source_url": "https://example.test/c",
             "application_url": "https://example.test/apply/c", "raw": {},
             "fetched_at": yesterday},
            {"id": "posting-prepared", "job_id": "job-prepared", "source": "feed-a",
             "source_job_id": "prepared", "source_url": "https://example.test/d",
             "application_url": "https://example.test/apply/d", "raw": {},
             "fetched_at": yesterday},
        ])
        connection.execute(m.matches.insert(), [
            {"id": "match-current-strong", "job_id": "job-strong",
             "profile_id": "metrics-profile", "profile_version": profile_version,
             "score": 75, "missing": [], "components": {}},
            {"id": "match-current-possible", "job_id": "job-other",
             "profile_id": "metrics-profile", "profile_version": profile_version,
             "score": 74, "missing": [], "components": {}},
            {"id": "match-stale-strong", "job_id": "job-prepared",
             "profile_id": "metrics-profile", "profile_version": "old-version",
             "score": 99, "missing": [], "components": {}},
            {"id": "match-other-profile", "job_id": "job-other",
             "profile_id": "other-profile", "profile_version": other_version,
             "score": 99, "missing": [], "components": {}},
        ])

    with patch("services.audit_history.now", return_value=today_timestamp):
        with store.engine.begin() as connection:
            record_company_discovered(connection, "metrics-profile", "metrics-company")
            record_company_discovered(connection, "other-profile", "metrics-company")

    upsert_company_job_source(
        store, company_id="metrics-company", provider="greenhouse", tenant_identifier="metrics",
        career_url="https://metrics.example/careers", discovered_automatically=False,
    )
    upsert_company_job_source(
        store, company_id="second-company", provider="lever", tenant_identifier="second",
        career_url="https://second.example/jobs", discovered_automatically=True,
    )

    _create_application(store, "application-review", "job-strong", "metrics-profile",
                        "REVIEW_REQUIRED", today_timestamp)
    _create_application(store, "application-confirmed", "job-other", "metrics-profile",
                        "CONFIRMED", today_timestamp, submitted_at=today_timestamp)
    _create_application(store, "application-prepared", "job-prepared", "metrics-profile",
                        "PREPARED", today_timestamp)
    _create_application(store, "application-external", "job-external", "metrics-profile",
                        "EXTERNALLY_APPLIED", today_timestamp)
    _create_application(store, "application-other-profile", "job-strong", "other-profile",
                        "REVIEW_REQUIRED", today_timestamp)
    set_application_pipeline_status(
        store, "metrics-profile", "application-review", "INTERVIEW", "review-status")
    set_application_pipeline_status(
        store, "metrics-profile", "application-confirmed", "OFFER", "offer-status")
    set_application_pipeline_status(
        store, "metrics-profile", "application-prepared", "APPLIED", "reported-applied")
    set_application_pipeline_status(
        store, "other-profile", "application-other-profile", "OFFER", "other-offer")


def _create_application(store, application_id, job_id, profile_id, state, timestamp, *, submitted_at=None):
    company_id = "second-company" if job_id in {"job-prepared", "job-external"} else "metrics-company"
    route_id = f"route-{application_id}"
    with store.engine.begin() as connection:
        connection.execute(m.routes.insert().values(
            id=route_id, job_id=job_id, company_id=company_id,
            provider="greenhouse", tenant="metrics", requisition=application_id,
            url=f"https://example.test/apply/{application_id}",
        ))
        connection.execute(m.applications.insert().values(
            id=application_id, job_id=job_id, route_id=route_id, profile_id=profile_id,
            profile_version=store.profile(profile_id)["version"], state=state, target="MOCK",
            fact_ids=[], trace=[], document_version=1,
            confirmation={"receipt": "fixture-receipt"} if state == "CONFIRMED" else None,
            created_at=timestamp, submitted_at=submitted_at,
        ))
