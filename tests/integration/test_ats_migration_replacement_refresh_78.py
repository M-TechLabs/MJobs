"""Approved synthetic source replacement remains usable after a restart (issue #78)."""

import unittest
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.monitoring import schedule_company_sources
import tests.integration.test_monitored_source_replacement_297 as fixture


class ReplacementRefresh78Tests(unittest.TestCase):
    # Reuse the real monitored RSS -> reviewed JSON -> typed CLI approval journey.
    setUp = fixture.MonitoredSourceReplacementTests.setUp
    tearDown = fixture.MonitoredSourceReplacementTests.tearDown
    _run_with_fetch = fixture.MonitoredSourceReplacementTests._run_with_fetch
    _monitor = staticmethod(fixture.MonitoredSourceReplacementTests._monitor)
    _operation = staticmethod(fixture.MonitoredSourceReplacementTests._operation)
    _source = staticmethod(fixture.MonitoredSourceReplacementTests._source)
    _migration_audits = staticmethod(fixture.MonitoredSourceReplacementTests._migration_audits)
    _v2_rediscovery_fetch = fixture.MonitoredSourceReplacementTests._v2_rediscovery_fetch

    def _approve_migration_from_cli(self, source_id, proposal_id, proposal, rediscovery_id,
                                    original_source, old_job, old_observation):
        fixture.MonitoredSourceReplacementTests._approve_migration_from_cli(
            self, source_id, proposal_id, proposal, rediscovery_id,
            original_source, old_job, old_observation)

        # The helper reopens SQLite after approval. Only the replacement should
        # be scheduled, and its worker must actually import the new feed.
        scheduled = schedule_company_sources(
            self.store, at=datetime.now(timezone.utc) + timedelta(days=2))["scheduled"]
        self.assertEqual(len(scheduled), 1)
        replacement_id = scheduled[0]["source_id"]
        self.assertNotEqual(replacement_id, source_id)
        requests = []

        def fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            self.assertEqual(request.url.host, "monitored.example")
            if request.url.path == "/robots.txt":
                body, content_type = "User-agent: *\nAllow: /", "text/plain"
            elif request.url.path == "/careers":
                body, content_type = '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">', "text/html"
            elif request.url.path == "/jobs-v2.json":
                body, content_type = ('{"version":"https://jsonfeed.org/version/1.1","items":['
                                      '{"id":"v2-role","title":"Replacement Engineer",'
                                      '"url":"https://monitored.example/jobs/v2-role",'
                                      '"content_text":"Python services"}]}'), "application/feed+json"
            elif request.url.path == "/jobs/v2-role":
                body, content_type = "<html>No structured identity</html>", "text/html"
            else:
                self.fail(f"unexpected synthetic refresh request: {url}")
            return httpx.Response(200, text=body, headers={"content-type": content_type}, request=request)

        result = self._run_with_fetch(scheduled[0]["operation_id"], fetch)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertIn("https://monitored.example/jobs-v2.json", requests)
        self.store.engine.dispose()
        self.store = Store(self.url)
        self.assertFalse(self._source(self.store, source_id)["enabled"])
        self.assertTrue(self._source(self.store, replacement_id)["enabled"])
        with self.store.engine.connect() as connection:
            retained = connection.execute(select(m.jobs).where(m.jobs.c.id == old_job["id"])).mappings().one()
            new_job = connection.execute(select(m.jobs).where(m.jobs.c.requisition == "v2-role")).mappings().one()
            observation = connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.id == old_observation["id"])).mappings().one()
            new_observations = list(connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.company_source_id == replacement_id,
                m.source_quality_observations.c.succeeded.is_(True))).mappings())
        self.assertEqual(dict(retained), old_job)
        self.assertEqual(dict(observation), old_observation)
        self.assertEqual(new_job["company_id"], self.primary_company)
        self.assertTrue(new_observations)

    def test_approved_replacement_refreshes_after_reopen(self):
        fixture.MonitoredSourceReplacementTests.test_verified_rss_to_json_rediscovery_is_approved_from_durable_cli_receipt(self)
