"""A changed monitored route requires review without blocking sibling imports."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.monitoring import (
    configure_monitoring, schedule_company_sources, source_version,
)
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class MonitoredSourceChangeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'source-change.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(
            id="all-sources", profile_id="fixture", name="All sources", source_ids=[]))
        self.env = dict(
            MJOBS_DATABASE_URL=self.url,
            MJOBS_OPERATION_MODE="PERSONAL",
            MJOBS_REDIS_URL="redis://127.0.0.1:1/0",
            MJOBS_OUTPUT_DIR=str(self.root / "out"),
        )

        primary_origin = "https://monitored.example"
        self.primary_company = identity("public-company-origin", primary_origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.primary_company, name="Monitored Employer", domain=""))
        self.primary_source = upsert_company_job_source(
            self.store,
            company_id=self.primary_company,
            provider="json_feed",
            tenant_identifier=self.primary_company,
            career_url=primary_origin + "/careers",
            public_api_url=primary_origin + "/jobs-v1.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=.88,
        )
        self.sibling_source = upsert_company_job_source(
            self.store,
            company_id=self.primary_company,
            provider="rss",
            tenant_identifier=self.primary_company,
            career_url=primary_origin + "/careers",
            feed_url=primary_origin + "/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=.88,
        )
        self.source_snapshot = {
            key: self.primary_source[key]
            for key in ("id", "company_id", "provider", "tenant", "career_url",
                        "endpoint", "collection_strategy", "enabled")
        }
        configure_monitoring(
            self.store, self.primary_source["id"], source_version(self.primary_source), 0, 3600)
        configure_monitoring(
            self.store, self.sibling_source["id"], source_version(self.sibling_source), 0, 3600)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_changed_monitored_route_requires_rediscovery_while_existing_alternate_imports(self):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 2)
        operation_ids = {row["source_id"]: row["operation_id"] for row in scheduled}
        primary_operation_id = operation_ids[self.primary_source["id"]]
        sibling_operation_id = operation_ids[self.sibling_source["id"]]

        primary_origin = "https://monitored.example"
        requests = []

        def monitored_fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = (
                    '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
                    '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
                )
            elif request.url.path == "/jobs.xml":
                text = (
                    '<rss version="2.0"><channel><item><guid>sibling-role</guid>'
                    '<title>Sibling Engineer</title>'
                    '<link>https://monitored.example/jobs/sibling-role</link>'
                    '<description>Python services</description></item></channel></rss>'
                )
            elif request.url.path == "/jobs/sibling-role":
                text = "<html>No structured identity</html>"
            else:
                self.fail(f"scheduled refresh fetched an unsupported URL: {url}")
            return httpx.Response(200, text=text, request=request)

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=monitored_fetch):
            result = execute_operation(primary_operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(requests, [primary_origin + "/robots.txt", primary_origin + "/careers"])
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "MONITOR_FEED_CHANGED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])
        with self.store.engine.connect() as connection:
            primary_after = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.primary_source["id"])).mappings().one())
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor["rediscovery_operation_id"])).mappings().one())
        self.assertEqual({key: primary_after[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(rediscovery["state"], "QUEUED")
        self.assertEqual(rediscovery["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(primary_after["endpoint"], primary_origin + "/jobs-v1.json")
        self.assertNotIn(primary_origin + "/jobs-v1.json", requests)
        self.assertNotIn(primary_origin + "/jobs-v2.json", requests)
        self.assertNotIn(primary_origin + "/jobs.xml", requests)
        self.assertEqual(self.store.count("canonical_jobs"), 0)

        sibling_request_start = len(requests)
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=monitored_fetch):
            sibling_result = execute_operation(sibling_operation_id)
        self.assertEqual(sibling_result["status"], "COMPLETED", sibling_result)
        sibling_requests = requests[sibling_request_start:]
        self.assertEqual([url for url in sibling_requests if not url.endswith("/robots.txt")], [
            primary_origin + "/careers",
            primary_origin + "/jobs.xml",
            primary_origin + "/jobs/sibling-role",
        ])
        self.assertLessEqual(sibling_requests.count(primary_origin + "/robots.txt"), 1)
        sibling_monitor = self._monitor(self.store, self.sibling_source["id"])
        self.assertEqual(sibling_monitor["status"], "HEALTHY")
        self.assertEqual(self.store.count("canonical_jobs"), 1)

        self.store.engine.dispose()
        self.store = Store(self.url)
        with self.store.engine.connect() as connection:
            primary_readback = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.primary_source["id"])).mappings().one())
            rediscovery_readback = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor["rediscovery_operation_id"])).mappings().one())
            jobs = [dict(row) for row in connection.execute(select(m.jobs)).mappings()]
        self.assertEqual({key: primary_readback[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(rediscovery_readback["state"], "QUEUED")
        self.assertEqual([job["requisition"] for job in jobs], ["sibling-role"])
        self.assertEqual(self._monitor(self.store, self.primary_source["id"])["status"],
                         "REDISCOVERY_REQUIRED")
        self.assertEqual(self._monitor(self.store, self.sibling_source["id"])["status"], "HEALTHY")

    def test_new_authoritative_ats_tenant_queues_rediscovery_without_retargeting_source(self):
        source = self.primary_source
        scheduled = schedule_company_sources(self.store)["scheduled"]
        operation_id = next(row["operation_id"] for row in scheduled if row["source_id"] == source["id"])
        requests = []

        def changed_tenant_fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                body = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                body = '<a href="https://boards.greenhouse.io/new-board">Jobs</a>'
            else:
                self.fail(f"unexpected request after ATS identity changed: {url}")
            return httpx.Response(200, text=body, request=request)

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=changed_tenant_fetch):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        monitor = self._monitor(self.store, source["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "MONITOR_ATS_IDENTITY_CHANGED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])
        self.assertEqual(requests, ["https://monitored.example/robots.txt", "https://monitored.example/careers"])
        with self.store.engine.connect() as connection:
            persisted = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source["id"])).mappings().one())
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor["rediscovery_operation_id"])).mappings().one())
        self.assertEqual(persisted["provider"], "json_feed")
        self.assertEqual(persisted["tenant"], self.primary_company)
        self.assertEqual(persisted["endpoint"], source["endpoint"])
        self.assertIsNone(persisted["ats_tenant_id"])
        self.assertEqual(rediscovery["state"], "QUEUED")
        self.assertEqual(rediscovery["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")

    def test_ats_link_beside_a_still_advertised_feed_does_not_stop_it(self):
        pages = {
            "/careers": (
                '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
                '<a href="https://boards.greenhouse.io/partner-board">Partner jobs</a>'),
            "/jobs-v1.json": self._feed("still-served-role"),
            "/jobs/still-served-role": "<html>No structured identity</html>",
        }

        result, requests = self._refresh_primary(pages)

        self.assertEqual(result["status"], "COMPLETED", result)
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["status"], "HEALTHY")
        self.assertIsNone(monitor["last_error"])
        self.assertIsNone(monitor["rediscovery_operation_id"])
        self.assertIn("https://monitored.example/jobs-v1.json", requests)
        self.assertEqual(self.store.count("canonical_jobs"), 1)

    def test_markup_ats_detection_cannot_read_does_not_stop_a_working_feed(self):
        result, _ = self._refresh_primary({
            "/careers": (
                '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
                '<form action="http://[broken"></form>'),
            "/jobs-v1.json": self._feed("still-served-role"),
            "/jobs/still-served-role": "<html>No structured identity</html>",
        })

        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self._monitor(
            self.store, self.primary_source["id"])["status"], "HEALTHY")

    def test_markup_ats_detection_cannot_read_still_queues_a_lost_feed(self):
        result, _ = self._refresh_primary({"/careers": '<form action="http://[broken"></form>'})

        self._assert_queued_without_retargeting(result, "MONITOR_FEED_CHANGED")

    def test_lost_feed_with_a_new_ats_is_named_as_an_ats_change(self):
        # Workday exposes no exact board tenant, so this is not enrollment evidence.
        # It only names why an already lost route needs rediscovery.
        result, requests = self._refresh_primary({"/careers": (
            '<iframe src="https://employer.wd5.myworkdayjobs.com/External"></iframe>')})

        self._assert_queued_without_retargeting(result, "MONITOR_ATS_IDENTITY_CHANGED")
        self.assertEqual(requests, [
            "https://monitored.example/robots.txt", "https://monitored.example/careers"])

    def test_cross_domain_career_redirect_queues_rediscovery_without_following_it(self):
        result, requests = self._refresh_primary({"/careers": httpx.Response(
            301, headers={"location": "https://moved.example/careers"})})

        self._assert_queued_without_retargeting(result, "REDIRECT_BLOCKED")
        self.assertFalse([url for url in requests if "moved.example" in url])

    def test_moved_career_url_queues_rediscovery(self):
        result, _ = self._refresh_primary({
            "/careers": httpx.Response(301, headers={"location": "/work-here"}),
            "/work-here": '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">',
        })

        self._assert_queued_without_retargeting(result, "MONITOR_CAREER_URL_CHANGED")

    def test_missing_career_page_queues_rediscovery(self):
        result, _ = self._refresh_primary({"/careers": httpx.Response(404)})

        self._assert_queued_without_retargeting(result, "HTTP_STATUS_ERROR")

    def test_unparseable_feed_queues_rediscovery(self):
        result, _ = self._refresh_primary({
            "/careers": '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">',
            "/jobs-v1.json": "<html>This is no longer a feed</html>",
        })

        self._assert_queued_without_retargeting(result, "COMPANY_JOB_FEED_INVALID")

    @staticmethod
    def _feed(job_id):
        return json.dumps({"version": "https://jsonfeed.org/version/1.1", "items": [{
            "id": job_id, "title": "Python Engineer", "content_text": "Python services",
            "url": f"https://monitored.example/jobs/{job_id}"}]})

    def _refresh_primary(self, pages):
        """Run the scheduled refresh of the primary source over fixed public pages."""
        source_id = self.primary_source["id"]
        operation_id = next(row["operation_id"] for row in schedule_company_sources(
            self.store)["scheduled"] if row["source_id"] == source_id)
        requests = []

        def fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            path = request.url.path
            page = "User-agent: *\nAllow: /" if path == "/robots.txt" else pages[path]
            if isinstance(page, httpx.Response):
                return httpx.Response(page.status_code, headers=page.headers, request=request)
            return httpx.Response(200, text=page, request=request)

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=fetch):
            result = execute_operation(operation_id)
        return result, requests

    def _assert_queued_without_retargeting(self, result, error_code):
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["last_error"], error_code, result)
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        with self.store.engine.connect() as connection:
            persisted = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.primary_source["id"])).mappings().one())
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor["rediscovery_operation_id"])).mappings().one())
        self.assertEqual({key: persisted[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(rediscovery["state"], "QUEUED")
        self.assertEqual(rediscovery["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(self.store.count("canonical_jobs"), 0)

    @staticmethod
    def _monitor(store, source_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id)).mappings().one())


class StructuredHtmlSourceRevalidationTests(unittest.TestCase):
    """A working structured HTML source stays healthy; a lost route queues rediscovery."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'html-source-change.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(
            id="all-sources", profile_id="fixture", name="All sources", source_ids=[]))
        self.env = dict(
            MJOBS_DATABASE_URL=self.url,
            MJOBS_OPERATION_MODE="PERSONAL",
            MJOBS_REDIS_URL="redis://127.0.0.1:1/0",
            MJOBS_OUTPUT_DIR=str(self.root / "out"),
        )
        self.origin = "https://html-monitored.example"
        self.company = identity("public-company-origin", self.origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.company, name="Monitored HTML Employer", domain=""))
        self.source = upsert_company_job_source(
            self.store,
            company_id=self.company,
            provider="structured_html",
            tenant_identifier=self.company,
            career_url=self.origin + "/careers",
            collection_strategy="PUBLIC_HTML",
            enabled=True,
            discovered_automatically=True,
            confidence=.88,
        )
        self.source_snapshot = {
            key: self.source[key]
            for key in ("id", "company_id", "provider", "tenant", "career_url",
                        "endpoint", "collection_strategy", "enabled")
        }
        configure_monitoring(
            self.store, self.source["id"], source_version(self.source), 0, 3600)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_ats_link_beside_still_parseable_structured_html_jobs_does_not_stop_it(self):
        result, requests = self._refresh({
            "/careers": self._page(
                '<a href="https://boards.greenhouse.io/partner-board">Partner jobs</a>')
        })

        self.assertEqual(result["status"], "COMPLETED", result)
        monitor = self._monitor()
        self.assertEqual(monitor["status"], "HEALTHY")
        self.assertIsNone(monitor["last_error"])
        self.assertIsNone(monitor["rediscovery_operation_id"])
        self.assertEqual(requests, [
            self.origin + "/robots.txt", self.origin + "/careers"])
        self.assertEqual(self.store.count("canonical_jobs"), 1)

    def test_markup_ats_detection_cannot_read_does_not_stop_a_working_structured_html_source(self):
        result, _ = self._refresh({
            "/careers": self._page('<form action="http://[broken"></form>')
        })

        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self._monitor()["status"], "HEALTHY")
        self.assertEqual(self.store.count("canonical_jobs"), 1)

    def test_lost_structured_html_page_with_new_ats_is_named_as_an_ats_change(self):
        result, requests = self._refresh({
            "/careers": (
                '<html><body><iframe '
                'src="https://employer.wd5.myworkdayjobs.com/External"></iframe></body></html>'
            )
        })

        self._assert_queued_without_retargeting(result, "MONITOR_ATS_IDENTITY_CHANGED")
        self.assertEqual(requests, [
            self.origin + "/robots.txt", self.origin + "/careers"])

    def test_lost_structured_html_page_without_ats_keeps_parser_code(self):
        result, _ = self._refresh({
            "/careers": "<html><body><h1>No structured postings remain</h1></body></html>"
        })

        self._assert_queued_without_retargeting(result, "COMPANY_STRUCTURED_HTML_INVALID")

    def test_unreadable_ats_markup_still_queues_rediscovery_on_a_lost_structured_html_page(self):
        result, _ = self._refresh({
            "/careers": '<html><body><form action="http://[broken"></form></body></html>'
        })

        self._assert_queued_without_retargeting(result, "COMPANY_STRUCTURED_HTML_INVALID")

    @staticmethod
    def _posting():
        return {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "identifier": {"@type": "PropertyValue", "value": "html-role-1"},
            "title": "Structured Python Engineer",
            "url": "https://html-monitored.example/jobs/html-role-1",
            "potentialAction": {
                "@type": "ApplyAction",
                "target": "https://html-monitored.example/apply/html-role-1",
            },
            "description": "Python services",
            "datePosted": "2026-12-01",
            "hiringOrganization": {
                "@type": "Organization",
                "name": "Monitored HTML Employer",
                "url": "https://html-monitored.example/",
            },
            "jobLocation": {
                "@type": "Place",
                "address": {
                    "@type": "PostalAddress",
                    "addressLocality": "Remote",
                    "addressCountry": "US",
                },
            },
        }

    def _page(self, extra_markup=""):
        return (
            '<html><body><h1>Open jobs</h1>'
            '<script type="application/ld+json">'
            + json.dumps(self._posting())
            + "</script>" + extra_markup + "</body></html>"
        )

    def _refresh(self, pages):
        source_id = self.source["id"]
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual([row["source_id"] for row in scheduled], [source_id])
        requests = []

        def fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            path = request.url.path
            if path == "/robots.txt":
                return httpx.Response(
                    200, text="User-agent: *\nAllow: /",
                    headers={"content-type": "text/plain"}, request=request)
            if path != "/careers":
                self.fail(f"scheduled refresh fetched an unexpected URL: {url}")
            return httpx.Response(
                200, text=pages[path],
                headers={"content-type": "text/html; charset=utf-8"}, request=request)

        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=fetch):
            result = execute_operation(scheduled[0]["operation_id"])
        return result, requests

    def _assert_queued_without_retargeting(self, result, error_code):
        monitor = self._monitor()
        self.assertEqual(monitor["last_error"], error_code, result)
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        with self.store.engine.connect() as connection:
            persisted = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == self.source["id"])).mappings().one())
            rediscovery = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == monitor["rediscovery_operation_id"])).mappings().one())
        self.assertEqual({key: persisted[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(rediscovery["state"], "QUEUED")
        self.assertEqual(rediscovery["params"]["trigger_reason"], "KNOWN_SOURCE_BROKEN")
        self.assertEqual(self.store.count("canonical_jobs"), 0)

    def _monitor(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source["id"])).mappings().one())
