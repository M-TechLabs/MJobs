"""Unavailable alternate feeds defer monitored migration and preserve siblings."""
import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    configure_monitoring, schedule_company_sources, source_version,
)
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

FROZEN_NOW = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)


def bind_rediscovery_profile(store, operation_id, profile_id="fixture"):
    with store.engine.begin() as connection:
        params = connection.execute(select(m.operations.c.params).where(
            m.operations.c.id == operation_id)).scalar_one()
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id).values(
                params={**params, "profile_id": profile_id}))


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW if tz is not None else FROZEN_NOW.replace(tzinfo=None)


class MonitoredSourceStrategyFallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'strategy-fallback.db').as_posix()}"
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
        self.origin = "https://monitored.example"
        self.company_id = identity("public-company-origin", self.origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.company_id, name="Monitored Employer", domain=""))
        self.primary = upsert_company_job_source(
            self.store, company_id=self.company_id, provider="json_feed",
            tenant_identifier=self.company_id, career_url=self.origin + "/careers",
            public_api_url=self.origin + "/jobs-v1.json", collection_strategy="PUBLIC_JSON",
            enabled=True, discovered_automatically=True, confidence=0.88)
        self.sibling = upsert_company_job_source(
            self.store, company_id=self.company_id, provider="rss",
            tenant_identifier=self.company_id, career_url=self.origin + "/careers",
            feed_url=self.origin + "/jobs.xml", collection_strategy="RSS",
            enabled=True, discovered_automatically=True, confidence=0.88)
        self.original = self._source(self.primary["id"])
        configure_monitoring(self.store, self.primary["id"], source_version(self.primary), 0, 3600)
        configure_monitoring(self.store, self.sibling["id"], source_version(self.sibling), 0, 3600)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _run(self, operation_id, fetch):
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=fetch):
            return execute_operation(operation_id)

    def _source(self, source_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one())

    def _monitor(self, source_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id)).mappings().one())

    def _common_fetch(self, request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /", request=request)
        if request.url.path == "/jobs.xml":
            return httpx.Response(200, text=(
                '<rss version="2.0"><channel><item><guid>sibling-role</guid>'
                '<title>Sibling Engineer</title><link>https://monitored.example/jobs/sibling-role</link>'
                '<description>Python services</description></item></channel></rss>'
            ), request=request)
        if request.url.path in {"/jobs/sibling-role", "/jobs/structured-1"}:
            return httpx.Response(200, text="<html>No structured identity</html>", request=request)
        if request.url.path == "/":
            return httpx.Response(200, text=(
                '<html><head><title>Monitored Employer</title></head>'
                '<body><a href="/careers">Careers</a></body></html>'
            ), request=request)
        return None

    def test_source_loss_with_unavailable_alternates_defers_and_keeps_sibling_active(self):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        operation_ids = {row["source_id"]: row["operation_id"] for row in scheduled}
        self.assertEqual(set(operation_ids), {self.primary["id"], self.sibling["id"]})
        calls = []

        def fetch(url, _deadline):
            calls.append(url)
            request = httpx.Request("GET", url)
            common = self._common_fetch(request)
            if common is not None:
                return common
            if request.url.path == "/careers":
                return httpx.Response(200, text=(
                    '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
                    '<link rel="alternate" type="application/rss+xml" href="/jobs-v2.xml">'
                    '<a href="/jobs-v2.json">Machine-readable openings</a>'
                ), request=request)
            if request.url.path in {"/jobs-v2.json", "/jobs-v2.xml"}:
                return httpx.Response(404, request=request)
            self.fail(f"unexpected synthetic fetch: {url}")

        changed = self._run(operation_ids[self.primary["id"]], fetch)
        self.assertEqual(changed["status"], "BLOCKED", changed)
        monitor = self._monitor(self.primary["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "MONITOR_FEED_CHANGED")
        rediscovery_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(rediscovery_id)
        bind_rediscovery_profile(self.store, rediscovery_id)

        # Discovery has plausible declarations, but neither endpoint yields a stable supported mechanism.
        rediscovery = self._run(rediscovery_id, fetch)
        self.assertEqual(rediscovery["status"], "BLOCKED", rediscovery)
        with self.store.engine.connect() as connection:
            op = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == rediscovery_id)).mappings().one())
            reviews = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.primary["id"],
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW")).mappings())
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "COMPANY_ATS_REVIEW_REQUIRED")
        self.assertEqual(reviews, [])
        self.assertEqual(self._source(self.primary["id"]), self.original)
        # The blocked rediscovery stays attached for explicit follow-up; source monitoring
        # remains in its safe deferred state until a supported replacement is reviewed.
        self.assertEqual(self._monitor(self.primary["id"])["status"], "REDISCOVERY_REQUIRED")
        self.assertTrue(self._source(self.sibling["id"])["enabled"])
        self.assertNotIn(self.origin + "/jobs-v1.json", calls)
        self.assertFalse(any("greenhouse" in url or "lever" in url or "/apply" in url for url in calls))
        self.assertEqual(self.store.count("canonical_jobs"), 0)

        def sibling_fetch(url, deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/careers":
                calls.append(url)
                return httpx.Response(200, text=(
                    '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
                ), request=request)
            return fetch(url, deadline)

        sibling = self._run(operation_ids[self.sibling["id"]], sibling_fetch)
        self.assertEqual(sibling["status"], "COMPLETED", sibling)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self._monitor(self.sibling["id"])["status"], "HEALTHY")

        self.store.engine.dispose()
        self.store = Store(self.url)
        self.assertEqual(self._source(self.primary["id"]), self.original)
        self.assertEqual(self._monitor(self.primary["id"])["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(self._monitor(self.sibling["id"])["status"], "HEALTHY")
        with self.store.engine.connect() as connection:
            jobs = list(connection.execute(select(m.jobs)).mappings())
        self.assertEqual([row["requisition"] for row in jobs], ["sibling-role"])

    def test_structured_html_fallback_is_blocked_after_gone_feed_and_review_only_without_feeds(self):
        record_company_domain(
            self.store,
            self.company_id,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-official-domain"],
        )
        with self.store.engine.begin() as connection:
            self.store._audit(connection, "fixture", "COMPANY_DISCOVERED", {
                "company_id": self.company_id,
            })

        scheduled = schedule_company_sources(self.store, at=FROZEN_NOW)["scheduled"]
        operation_ids = {row["source_id"]: row["operation_id"] for row in scheduled}
        self.assertEqual(set(operation_ids), {self.primary["id"], self.sibling["id"]})
        calls = []

        job_posting_ld_json = json.dumps({
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "title": "Structured Fallback Engineer",
            "description": "Python services",
            "datePosted": "2026-12-01",
            "identifier": {"@type": "PropertyValue", "value": "structured-1"},
            "url": f"{self.origin}/jobs/structured-1",
            "potentialAction": {
                "@type": "ApplyAction",
                "target": f"{self.origin}/apply/structured-1",
            },
            "hiringOrganization": {
                "@type": "Organization",
                "name": "Monitored Employer",
                "url": f"{self.origin}/",
            },
            "jobLocation": {
                "@type": "Place",
                "address": {
                    "@type": "PostalAddress",
                    "addressLocality": "Remote",
                    "addressCountry": "US",
                },
            },
        })
        structured_html_block = f'<script type="application/ld+json">{job_posting_ld_json}</script>'
        careers_mode = {"advertise_gone_feed": True}

        def fetch(url, _deadline):
            calls.append(url)
            request = httpx.Request("GET", url)
            common = self._common_fetch(request)
            if common is not None:
                return common
            if request.url.path == "/careers":
                feed_links = (
                    '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
                    if careers_mode["advertise_gone_feed"] else ""
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    text=(
                        f"<html><head><title>Careers</title>{feed_links}</head>"
                        f"<body><h1>Open jobs</h1>{structured_html_block}</body></html>"
                    ),
                    request=request,
                )
            if request.url.path in {
                "/jobs-v2.json", "/sitemap.xml", "/jobs", "/careers/jobs",
                "/jobs/search", "/work-with-us", "/join-us", "/join-our-team",
                "/employment", "/opportunities",
            }:
                return httpx.Response(404, request=request)
            self.fail(f"unexpected synthetic fetch: {url}")

        changed = self._run(operation_ids[self.primary["id"]], fetch)
        self.assertEqual(changed["status"], "BLOCKED", changed)
        monitor = self._monitor(self.primary["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "MONITOR_FEED_CHANGED")
        rediscovery_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(rediscovery_id)
        bind_rediscovery_profile(self.store, rediscovery_id)

        # Monitored rediscovery must not fall back to PUBLIC_HTML after an advertised feed returns 404.
        rediscovery = self._run(rediscovery_id, fetch)
        self.assertEqual(rediscovery["status"], "BLOCKED", rediscovery)
        with self.store.engine.connect() as connection:
            op = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == rediscovery_id)).mappings().one())
            reviews = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.primary["id"],
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW")).mappings())
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "COMPANY_ATS_REVIEW_REQUIRED")
        self.assertEqual(reviews, [])
        self.assertEqual(self._source(self.primary["id"]), self.original)

        client = TestClient(create_app(self.store, self.origin, self.root, operation_mode="PERSONAL"))
        with client:
            verify_resp = client.post(
                f"/company-sources/{self.primary['id']}/verify",
                json={
                    "profile_id": "fixture",
                    "source_version": source_version(self.primary),
                    "monitoring_revision": monitor["revision"],
                    "request_id": "verify-changed-1",
                },
            )
            self.assertEqual(verify_resp.status_code, 409, verify_resp.text)
            self.assertEqual(verify_resp.json()["detail"], "MONITOR_REVIEW_REQUIRED")
            self.assertEqual(self._monitor(self.primary["id"])["status"], "REDISCOVERY_REQUIRED")
            self.assertEqual(self._source(self.primary["id"]), self.original)

            # Verify 300s rediscovery cooldown deterministically under a frozen clock,
            # then advance past cooldown to exercise /rediscover without advertised feeds.
            frozen_iso = FROZEN_NOW.isoformat()
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == rediscovery_id).values(updated_at=frozen_iso))
                connection.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.id == self.primary["id"]).values(last_attempt=frozen_iso))

            with patch("services.company_discovery.monitoring.datetime", _FrozenDateTime):
                cooldown_resp = client.post(
                    f"/company-sources/{self.primary['id']}/rediscover",
                    json={
                        "profile_id": "fixture",
                        "source_version": source_version(self.primary),
                        "monitoring_revision": monitor["revision"],
                        "request_id": "rediscover-cooldown-1",
                    },
                )
                self.assertEqual(cooldown_resp.status_code, 409, cooldown_resp.text)
                self.assertEqual(cooldown_resp.json()["detail"], "MONITOR_COOLDOWN")

                old = (FROZEN_NOW - timedelta(minutes=10)).isoformat()
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == rediscovery_id).values(updated_at=old))
                    connection.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.id == self.primary["id"]).values(last_attempt=old))

                careers_mode["advertise_gone_feed"] = False
                rediscover_resp = client.post(
                    f"/company-sources/{self.primary['id']}/rediscover",
                    json={
                        "profile_id": "fixture",
                        "source_version": source_version(self.primary),
                        "monitoring_revision": monitor["revision"],
                        "request_id": "rediscover-structured-1",
                    },
                )
            self.assertEqual(rediscover_resp.status_code, 202, rediscover_resp.text)
            manual_rediscovery_id = rediscover_resp.json()["operation_id"]
            manual_result = self._run(manual_rediscovery_id, fetch)
            self.assertEqual(manual_result["status"], "BLOCKED", manual_result)
            self.assertNotIn(self.origin + "/jobs-v1.json", calls)
            self.assertFalse(any("greenhouse" in url or "lever" in url or "/apply" in url for url in calls))

            with self.store.engine.connect() as connection:
                manual_op = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == manual_rediscovery_id)).mappings().one())
                reviews = list(connection.execute(select(m.audit).where(
                    m.audit.c.entity_id == self.primary["id"],
                    m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW")).mappings())
            self.assertEqual(manual_op["state"], "BLOCKED")
            self.assertEqual(manual_op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
            self.assertEqual(len(reviews), 1)
            proposal = reviews[0]["payload"]
            self.assertEqual(proposal["previous_collection_strategy"], "PUBLIC_JSON")
            self.assertEqual(proposal["proposed_collection_strategy"], "PUBLIC_HTML")
            self.assertNotIn("consent_ready", proposal)
            self.assertEqual(self._source(self.primary["id"]), self.original)

            view_resp = client.get("/company-sources/view?profile_id=fixture")
            self.assertEqual(view_resp.status_code, 200, view_resp.text)
            views = {row["id"]: row for row in view_resp.json()["company_sources"]}
            primary_view = views[self.primary["id"]]["monitoring"]
            self.assertEqual(primary_view["status"], "REDISCOVERY_REQUIRED")
            self.assertEqual(primary_view["last_error"], "MONITOR_FEED_CHANGED")
            self.assertEqual(primary_view["rediscovery_operation_state"], "BLOCKED")
            self.assertFalse(primary_view["rediscovery_active"])
            self.assertTrue(views[self.sibling["id"]]["enabled"])

        def sibling_fetch(url, deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/careers":
                return httpx.Response(200, text=(
                    '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
                ), request=request)
            return fetch(url, deadline)

        sibling = self._run(operation_ids[self.sibling["id"]], sibling_fetch)
        self.assertEqual(sibling["status"], "COMPLETED", sibling)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self._monitor(self.sibling["id"])["status"], "HEALTHY")


if __name__ == "__main__":
    unittest.main()
