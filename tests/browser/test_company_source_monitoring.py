"""Real browser proof for reviewed public-source monitoring and refresh scheduling."""
import copy
from contextlib import ExitStack
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fixtures.browser_ports import bound_browser_socket
import tempfile
import threading
import time
import unittest
import re
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select, update
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from services.matching.engine import CATEGORY_THRESHOLDS
from services.discovery.scheduler import schedule_due_sources
from services.company_discovery.public_client import PublicCompanyClient
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import configure_monitoring, source_version
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class CompanySourceMonitoringBrowserTests(unittest.TestCase):
    def test_edit_existing_monitoring_interval_is_revision_gated_and_persists_without_provider_requests(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as setup_cleanup:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'monitoring-edit.db').as_posix()}"
            store = Store(database_url)
            setup_cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            company_id = identity("public-company-origin", "https://employer.example")
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {"id": company_id, "name": "Example Public Employer", "domain": ""})
            source = upsert_company_job_source(
                store, company_id=company_id, provider="json_feed", tenant_identifier=company_id,
                career_url="https://employer.example/careers", feed_url="https://employer.example/jobs.json",
                collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
                discovered_automatically=True,
            )
            source_version_value = source_version(source)
            initial_monitoring = configure_monitoring(store, source["id"], source_version_value, 0, 3600)
            identity_fields = (
                "id", "company_id", "provider", "tenant", "endpoint", "career_url", "search_url",
                "feed_url", "public_api_url", "collection_strategy", "collector_source_id",
            )
            initial_identity = {key: source[key] for key in identity_fields}

            env = {"MJOBS_DATABASE_URL": database_url, "MJOBS_OPERATION_MODE": "PERSONAL",
                   "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0", "MJOBS_OUTPUT_DIR": str(root / "outputs")}
            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread_started = False
            external, errors = [], []
            try:
                with patch.dict(os.environ, env):
                    thread.start()
                    thread_started = True
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated browser API did not start")
                        time.sleep(0.02)
                    with sync_playwright() as playwright, ExitStack() as resources:
                        browser = playwright.chromium.launch(headless=True)
                        resources.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        resources.callback(context.close)

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        expect(card).to_contain_text("Idle")
                        card.get_by_text("Monitoring and automatic collection", exact=True).click()
                        interval = card.get_by_role("spinbutton", name="Check interval (minutes)")
                        expect(interval).to_have_value("60")
                        card.get_by_role("button", name="Edit", exact=True).click()
                        expect(interval).to_be_focused()
                        interval.fill("90")
                        with page.expect_response(lambda response:
                                response.request.method == "PUT"
                                and response.url.endswith(f'/company-sources/{source["id"]}/monitoring')) as edit_response:
                            card.get_by_role("button", name="Update monitoring", exact=True).click()
                        response = edit_response.value
                        self.assertEqual(response.status, 200, response.text())
                        self.assertEqual(response.request.post_data_json, {
                            "source_version": source_version_value,
                            "revision": initial_monitoring["revision"],
                            "poll_interval": 5400,
                        })
                        updated_monitoring = response.json()
                        self.assertEqual(updated_monitoring["revision"], initial_monitoring["revision"] + 1)
                        self.assertEqual(updated_monitoring["poll_interval"], 5400)

                        reopened_store = Store(database_url)
                        try:
                            with reopened_store.engine.connect() as connection:
                                persisted_source = connection.execute(select(m.company_sources).where(
                                    m.company_sources.c.id == source["id"])).mappings().one()
                                persisted_monitoring = connection.execute(select(m.company_source_monitoring).where(
                                    m.company_source_monitoring.c.source_id == source["id"])).mappings().one()
                            self.assertEqual({key: persisted_source[key] for key in identity_fields}, initial_identity)
                            self.assertEqual(persisted_monitoring["source_id"], source["id"])
                            self.assertEqual(persisted_monitoring["poll_interval"], 5400)
                            self.assertEqual(persisted_monitoring["revision"], initial_monitoring["revision"] + 1)
                        finally:
                            reopened_store.engine.dispose()

                        page.reload(wait_until="domcontentloaded")
                        with page.expect_response(lambda item:
                                item.request.method == "GET" and "/company-sources/view" in item.url) as view_response:
                            page.locator("#active-profile").select_option("fixture")
                        persisted_view = next(row for row in view_response.value.json()["company_sources"]
                                              if row["id"] == source["id"])
                        self.assertEqual(persisted_view["id"], source["id"])
                        self.assertEqual(persisted_view["monitoring"]["poll_interval"], 5400)
                        self.assertEqual(persisted_view["monitoring"]["revision"], initial_monitoring["revision"] + 1)
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        card.get_by_text("Monitoring and automatic collection", exact=True).click()
                        expect(card.get_by_role("spinbutton", name="Check interval (minutes)")).to_have_value("90")
                        self.assertEqual(errors, [])
                        self.assertEqual(external, [], "Cadence editing must not contact a provider")
            finally:
                server.should_exit = True
                if thread_started:
                    thread.join(timeout=10)
                sock.close()
                try:
                    store.engine.dispose()
                finally:
                    self.assertFalse(thread.is_alive(), "Isolated test API must stop")

    def test_manual_rediscover_queues_for_owned_source_and_leaves_source_unchanged(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as setup_cleanup:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'monitoring-rediscover.db').as_posix()}"
            store = Store(database_url)
            setup_cleanup.callback(store.engine.dispose)
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            store.save_profile({
                **copy.deepcopy(PROFILE),
                "id": "other",
                "name": "Other Synthetic Applicant",
                "email": "other@example.invalid",
            })
            company_id = identity("public-company-origin", "https://employer.example")
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {"id": company_id, "name": "Example Public Employer", "domain": ""})
            record_company_domain(
                store, company_id, "employer.example",
                "VERIFIED_EXISTING_DOMAIN", ["synthetic verified domain"],
            )
            source = upsert_company_job_source(
                store, company_id=company_id, provider="json_feed", tenant_identifier=company_id,
                career_url="https://employer.example/careers", feed_url="https://employer.example/jobs.json",
                collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
                discovered_automatically=True, profile_id="fixture",
            )
            source_version_value = source_version(source)
            initial_monitoring = configure_monitoring(store, source["id"], source_version_value, 0, 3600)
            identity_fields = (
                "id", "company_id", "provider", "tenant", "endpoint", "career_url", "search_url",
                "feed_url", "public_api_url", "collection_strategy", "collector_source_id",
            )
            initial_identity = {key: source[key] for key in identity_fields}

            env = {"MJOBS_DATABASE_URL": database_url, "MJOBS_OPERATION_MODE": "PERSONAL",
                   "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0", "MJOBS_OUTPUT_DIR": str(root / "outputs")}
            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            origin_parts = urlsplit(origin)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread_started = False
            external, errors, post_requests = [], [], []
            try:
                with patch.dict(os.environ, env):
                    thread.start()
                    thread_started = True
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated browser API did not start")
                        time.sleep(0.02)
                    with sync_playwright() as playwright, ExitStack() as resources:
                        browser = playwright.chromium.launch(headless=True)
                        resources.callback(browser.close)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        resources.callback(context.close)

                        def local_only(route):
                            parsed = urlsplit(route.request.url)
                            if (parsed.scheme, parsed.netloc) != (origin_parts.scheme, origin_parts.netloc):
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.on(
                            "request",
                            lambda request: post_requests.append((request.method, urlsplit(request.url).path))
                            if request.method == "POST" else None,
                        )
                        page.goto(origin, wait_until="domcontentloaded")

                        with page.expect_response(lambda item:
                                item.request.method == "GET"
                                and urlsplit(item.url).path == "/company-sources/view"
                                and parse_qs(urlsplit(item.url).query).get("profile_id") == ["other"]) as foreign_view:
                            page.locator("#active-profile").select_option("other")
                        foreign_row = next(row for row in foreign_view.value.json()["company_sources"]
                                           if row["id"] == source["id"])
                        self.assertIs(foreign_row["profile_company_associated"], False)
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        expect(card).to_be_visible()
                        foreign_rediscover = card.get_by_role("button", name=re.compile(r"^Rediscover\b"))
                        expect(foreign_rediscover).to_have_count(1)
                        expect(foreign_rediscover).to_be_disabled()
                        self.assertEqual(post_requests, [])

                        with page.expect_response(lambda item:
                                item.request.method == "GET"
                                and urlsplit(item.url).path == "/company-sources/view"
                                and parse_qs(urlsplit(item.url).query).get("profile_id") == ["fixture"]) as owned_view:
                            page.locator("#active-profile").select_option("fixture")
                        owned_row = next(row for row in owned_view.value.json()["company_sources"]
                                         if row["id"] == source["id"])
                        self.assertIs(owned_row["profile_company_associated"], True)
                        self.assertEqual(owned_row["official_domain"], "employer.example")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        card = page.locator(f'.company-source-card[data-source-id="{source["id"]}"]')
                        rediscover_button = card.get_by_role("button", name="Rediscover", exact=True)
                        expect(rediscover_button).to_be_visible()
                        expect(rediscover_button).to_be_enabled()

                        post_requests.clear()
                        with page.expect_response(lambda response:
                                response.request.method == "POST"
                                and urlsplit(response.url).path == f'/company-sources/{source["id"]}/rediscover') as rediscover_response:
                            rediscover_button.click()
                        response = rediscover_response.value
                        self.assertEqual(response.status, 202, response.text())
                        request_payload = response.request.post_data_json
                        self.assertIsInstance(request_payload, dict)
                        self.assertEqual(set(request_payload.keys()), {
                            "profile_id", "source_version", "monitoring_revision", "request_id",
                        })
                        self.assertEqual(request_payload["profile_id"], "fixture")
                        self.assertEqual(request_payload["source_version"], source_version_value)
                        self.assertEqual(request_payload["monitoring_revision"], initial_monitoring["revision"])
                        request_id = request_payload["request_id"]
                        self.assertIsInstance(request_id, str)
                        self.assertTrue(request_id.strip())
                        queued_body = response.json()
                        self.assertEqual(queued_body.get("status"), "QUEUED")
                        operation_id = queued_body.get("operation_id")
                        self.assertIsInstance(operation_id, str)
                        self.assertTrue(operation_id.strip())
                        expect(page.get_by_role("status").filter(
                            has_text=re.compile(r"\bqueued\b", re.IGNORECASE)).first).to_be_visible()
                        self.assertEqual(post_requests, [("POST", f'/company-sources/{source["id"]}/rediscover')])

                        reopened_store = Store(database_url)
                        try:
                            with reopened_store.engine.connect() as connection:
                                persisted_source = connection.execute(select(m.company_sources).where(
                                    m.company_sources.c.id == source["id"])).mappings().one()
                                persisted_monitoring = connection.execute(select(m.company_source_monitoring).where(
                                    m.company_source_monitoring.c.source_id == source["id"])).mappings().one()
                                persisted_operation = connection.execute(select(m.operations).where(
                                    m.operations.c.id == operation_id)).mappings().one()
                            self.assertEqual({key: persisted_source[key] for key in identity_fields}, initial_identity)
                            self.assertEqual(source_version(dict(persisted_source)), source_version_value)
                            self.assertIs(persisted_source["enabled"], True)
                            self.assertEqual(persisted_monitoring["source_id"], source["id"])
                            self.assertEqual(persisted_monitoring["rediscovery_operation_id"], operation_id)
                            self.assertEqual(persisted_monitoring["revision"], initial_monitoring["revision"])
                            self.assertEqual(persisted_operation["id"], operation_id)
                            self.assertEqual(persisted_operation["kind"], "COMPANY_DISCOVER")
                            self.assertEqual(persisted_operation["entity_id"], company_id)
                            self.assertEqual(persisted_operation["state"], "QUEUED")
                            operation_params = persisted_operation["params"]
                            self.assertIsInstance(operation_params, dict)
                            self.assertEqual(operation_params.get("profile_id"), "fixture")
                            self.assertEqual(operation_params.get("monitoring_source_id"), source["id"])
                            self.assertEqual(operation_params.get("monitoring_revision"), initial_monitoring["revision"])
                            self.assertEqual(operation_params.get("request_id"), request_id)
                        finally:
                            reopened_store.engine.dispose()

                        self.assertEqual(errors, [])
                        self.assertEqual(external, [], "Manual rediscover queueing must not contact external origins")
            finally:
                server.should_exit = True
                if thread_started:
                    thread.join(timeout=10)
                sock.close()
                try:
                    store.engine.dispose()
                finally:
                    self.assertFalse(thread.is_alive(), "Isolated test API must stop")

    def test_review_run_and_due_scheduler_refresh_real_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'monitoring.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(copy.deepcopy(PROFILE))
            company_id = identity("public-company-origin", "https://employer.example")
            with store.engine.begin() as connection:
                upsert(connection, m.companies, {"id": company_id, "name": "Example Public Employer", "domain": ""})
            source = upsert_company_job_source(
                store, company_id=company_id, provider="json_feed", tenant_identifier=company_id,
                career_url="https://employer.example/careers", feed_url="https://employer.example/jobs.json",
                collection_strategy="PUBLIC_JSON", confidence=0.45, enabled=True,
                discovered_automatically=True,
            )
            save_search_profile(store, {"id": "monitor-profile", "profile_id": "fixture", "name": "Monitor",
                                        "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
                                        "employment_types": [], "source_ids": []})
            feed_items = [{"id": "role-1", "url": "https://employer.example/jobs/1", "title": "Python Engineer",
                           "content_text": "Python work.", "location": "Remote - United States"}]
            pages = {
                "/robots.txt": "User-agent: *\nAllow: /",
                "/": '<html>Example Public Employer<a rel="careers" href="/careers">Careers</a></html>',
                "/careers": '<html>Example Public Employer<link rel="alternate" type="application/feed+json" href="/jobs.json"></html>',
                "/jobs/1": '<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting","identifier":{"@type":"PropertyValue","value":"role-1"},"title":"Python Engineer","url":"https://employer.example/jobs/1"}</script>',
                "/jobs/2": '<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting","identifier":{"@type":"PropertyValue","value":"role-2"},"title":"Customer Success Manager","url":"https://employer.example/jobs/2"}</script>',
            }
            seen = []

            def fetch(client, url, deadline):
                parsed = urlsplit(url)
                seen.append(url)
                if parsed.path == "/jobs.json":
                    body = json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": feed_items})
                else:
                    if parsed.path not in pages:
                        raise AssertionError(f"Unexpected synthetic fetch: {url}")
                    body = pages[parsed.path]
                content_type = "application/json" if parsed.path.endswith(".json") else "text/html; charset=utf-8"
                return httpx.Response(200, text=body, headers={"content-type": content_type}, request=httpx.Request("GET", url))

            env = {"MJOBS_DATABASE_URL": store.url, "MJOBS_OPERATION_MODE": "PERSONAL",
                   "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0", "MJOBS_OUTPUT_DIR": str(root / "outputs")}
            app = create_app(store, "http://127.0.0.1:1", root / "outputs",
                             redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                with patch.dict(os.environ, env), patch.object(PublicCompanyClient, "_request_once", fetch):
                    thread.start()
                    deadline = time.monotonic() + 10
                    while not server.started:
                        if not thread.is_alive() or time.monotonic() > deadline:
                            self.fail("Isolated browser API did not start")
                        time.sleep(0.02)
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context(viewport={"width": 1365, "height": 1000})
                        external, errors = [], []

                        def local_only(route):
                            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                route.abort()
                            else:
                                route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.locator("#active-profile").select_option("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        source_card = page.locator(".company-source-card").first
                        source_card.get_by_text("Monitoring and automatic collection", exact=True).click()
                        expect(source_card).to_contain_text("Monitor this reviewed source")
                        with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith("/monitoring")):
                            source_card.get_by_role("button", name="Monitor this reviewed source", exact=True).click()
                        expect(source_card).to_contain_text("Idle")
                        with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/refresh")) as refresh_response:
                            source_card.get_by_role("button", name="Run now", exact=True).click()
                        operation_id = refresh_response.value.json()["operation_id"]
                        worker_result = {}

                        def run_worker():
                            worker_result["value"] = execute_operation(operation_id)

                        worker = threading.Thread(target=run_worker, daemon=True)
                        worker.start()
                        expect(page.get_by_role("status").filter(has_text="Completed")).to_be_visible(timeout=15000)
                        expect(source_card).to_contain_text("Healthy")
                        expect(source_card).to_contain_text("Jobs Found")
                        expect(source_card).to_contain_text("1")
                        worker.join(timeout=10)
                        self.assertFalse(worker.is_alive(), "Initial monitoring worker did not finish")
                        self.assertEqual(worker_result.get("value", {}).get("status"), "COMPLETED", worker_result)

                        feed_items.append({"id": "role-2", "url": "https://employer.example/jobs/2", "title": "Customer Success Manager",
                                           "content_text": "Customer support operations.", "location": "Remote - United States"})
                        due = datetime.now(timezone.utc) - timedelta(minutes=5)
                        with store.engine.begin() as connection:
                            connection.execute(update(m.company_source_monitoring).where(m.company_source_monitoring.c.id == source["id"])
                                               .values(next_due=due.isoformat()))
                        scheduled = schedule_due_sources(store, datetime.now(timezone.utc))
                        self.assertEqual(len(scheduled["company_sources"]["scheduled"]), 1, scheduled)
                        scheduled_operation = scheduled["company_sources"]["scheduled"][0]["operation_id"]
                        second_result = execute_operation(scheduled_operation)
                        self.assertEqual(second_result["status"], "COMPLETED", second_result)
                        possible_floor = next(score for score, category, _label in CATEGORY_THRESHOLDS
                                              if category == "POSSIBLE")
                        profile_version = store.profile("fixture")["version"]
                        with store.engine.connect() as connection:
                            score_rows = connection.execute(select(m.jobs.c.title, m.matches.c.score)
                                .select_from(m.jobs.join(m.postings, m.postings.c.job_id == m.jobs.c.id)
                                    .join(m.matches, m.matches.c.job_id == m.jobs.c.id))
                                .where(m.postings.c.source == "company-feed:" + source["id"],
                                       m.matches.c.profile_id == "fixture",
                                       m.matches.c.profile_version == profile_version)).all()
                            receipt_rows = connection.execute(select(m.audit.c.payload).where(
                                m.audit.c.entity_id == source["id"],
                                m.audit.c.action == "COMPANY_SOURCE_REFRESHED",
                            )).scalars().all()
                        scheduled_receipt = next(
                            payload for payload in receipt_rows
                            if isinstance(payload, dict) and payload.get("operation_id") == scheduled_operation
                        )
                        persisted_scores = dict(score_rows)
                        self.assertEqual(set(persisted_scores), {"Python Engineer", "Customer Success Manager"})
                        self.assertGreaterEqual(persisted_scores["Python Engineer"], possible_floor)
                        # Missing approved skill evidence is represented as UNKNOWN
                        # rather than fabricated as a zero-score match.
                        self.assertTrue(persisted_scores["Customer Success Manager"] is None
                                        or persisted_scores["Customer Success Manager"] < possible_floor)
                        page.reload(wait_until="domcontentloaded")
                        with page.expect_response(lambda response:
                                response.request.method == "GET"
                                and "/company-sources/view" in response.url) as company_view_response:
                            page.locator("#active-profile").select_option("fixture")
                        page.get_by_role("button", name="Sources", exact=True).click()
                        page.locator(".sources-health-details > summary").click()
                        company_rows = company_view_response.value.json()["company_sources"]
                        persisted_source = next(row for row in company_rows if row["id"] == source["id"])
                        self.assertEqual(persisted_source["profile_id"], "fixture")
                        self.assertEqual(persisted_source["provider"], "json_feed")
                        self.assertIsNone(persisted_source["ats_provider"])
                        self.assertEqual(persisted_source["jobs_found"], 2)
                        self.assertEqual(persisted_source["relevant_jobs"], 1)
                        self.assertEqual(persisted_source["monitoring"]["status"], "HEALTHY")
                        self.assertEqual(persisted_source["monitoring"]["failure_count"], 0)
                        measured_duration = persisted_source["monitoring"]["duration_ms"]
                        self.assertIs(type(measured_duration), int)
                        self.assertGreaterEqual(measured_duration, 0)
                        self.assertEqual(measured_duration, scheduled_receipt["duration_ms"])
                        self.assertEqual(persisted_source["monitoring"]["new_postings"], 1)
                        self.assertEqual(persisted_source["monitoring"]["duplicates"], 0)
                        self.assertIsNotNone(persisted_source["last_checked"])
                        self.assertIsNotNone(persisted_source["last_success"])

                        def display_time(value):
                            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
                                timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

                        health_table = page.get_by_role("table", name="Company health dashboard table")
                        self.assertEqual([header.inner_text() for header in health_table.locator("thead th").all()], [
                            "Company", "ATS", "Priority", "Jobs", "Relevant Jobs",
                            "Last Validation", "Last Collection", "Consecutive Failures",
                        ])
                        health_row = health_table.locator("tbody tr").filter(
                            has_text=persisted_source["company_name"])
                        expect(health_row).to_have_count(1)
                        self.assertEqual([cell.inner_text() for cell in health_row.locator("td").all()], [
                            persisted_source["company_name"],
                            "Not recorded",
                            persisted_source["priority"],
                            "2",
                            "1",
                            display_time(persisted_source["last_checked"]),
                            display_time(persisted_source["last_success"]),
                            "0",
                        ])
                        company_sources_table = page.get_by_role("table", name="Company Sources health table")
                        company_health_row = company_sources_table.locator("tbody tr").filter(
                            has_text=persisted_source["company_name"])
                        expect(company_health_row).to_have_count(1)
                        expect(company_health_row.get_by_role("cell").nth(7)).to_have_text("1")
                        expect(company_health_row.get_by_role("cell").nth(8)).to_have_text("0")
                        expect(company_health_row.get_by_role("cell").nth(10)).to_have_text(f"{measured_duration} ms")
                        source_card = page.locator(".company-source-card").first
                        expect(source_card).to_contain_text("Jobs Found")
                        expect(source_card).to_contain_text("2")
                        page.get_by_role("button", name=re.compile(r"^Jobs")).click()
                        expect(page.locator(".job-card").filter(has_text="Customer Success Manager")).to_be_visible()
                        self.assertEqual(errors, [])
                        self.assertEqual(external, [])
                        context.close()
                        browser.close()
                    self.assertEqual(set(seen), {"https://employer.example" + path for path in pages if path != "/"} | {"https://employer.example/jobs.json"})
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), "Isolated test API must stop")


if __name__ == "__main__":
    unittest.main()
