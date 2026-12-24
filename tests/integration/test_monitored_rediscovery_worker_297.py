"""Monitored rediscovery worker revalidates ownership and revision at enrollment time."""
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.monitoring import (
    configure_monitoring, schedule_company_sources, source_version,
)
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


class MonitoredRediscoveryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'rediscovery-worker.db').as_posix()}"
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
        self.source = upsert_company_job_source(
            self.store,
            company_id=self.company_id,
            provider="json_feed",
            tenant_identifier=self.company_id,
            career_url=self.origin + "/careers",
            public_api_url=self.origin + "/jobs-v1.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        configure_monitoring(
            self.store, self.source["id"], source_version(self.source), 0, 3600)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _run_with_fetch(self, operation_id, fetch_fn):
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=fetch_fn):
            return execute_operation(operation_id)

    def _queue_broken_rediscovery(self):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1)
        refresh_op_id = scheduled[0]["operation_id"]

        def broken_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
            elif request.url.path == "/jobs-v1.json":
                text = '{"version":"https://jsonfeed.org/version/1.1","items":"changed"}'
            else:
                self.fail(f"unexpected fetch during refresh: {url}")
            return httpx.Response(200, text=text, request=request)

        refresh_result = self._run_with_fetch(refresh_op_id, broken_fetch)
        self.assertEqual(refresh_result["status"], "BLOCKED", refresh_result)
        with self.store.engine.connect() as connection:
            monitor = dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.source["id"])).mappings().one())
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])
        rediscovery_id = monitor["rediscovery_operation_id"]
        with self.store.engine.begin() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == rediscovery_id)).scalar_one()
            connection.execute(update(m.operations).where(
                m.operations.c.id == rediscovery_id).values(
                    params={**params, "profile_id": "fixture"}))
        return rediscovery_id

    def test_rediscovery_worker_revalidates_at_enrollment_and_imports_without_name_error(self):
        rediscovery_id = self._queue_broken_rediscovery()
        requests = []

        def valid_fetch(url, _deadline):
            requests.append(url)
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/":
                text = '<html><head><title>Monitored Employer</title></head><body><a href="/careers">Careers</a></body></html>'
            elif request.url.path == "/careers":
                text = '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
            elif request.url.path == "/jobs-v1.json":
                text = (
                    '{"version":"https://jsonfeed.org/version/1.1","items":['
                    '{"id":"recovered-role","title":"Recovered Engineer",'
                    '"url":"https://monitored.example/jobs/recovered-role",'
                    '"content_text":"Python services"}]}'
                )
            elif request.url.path == "/jobs/recovered-role":
                text = "<html>No structured identity</html>"
            else:
                self.fail(f"unexpected egress URL during rediscovery: {url}")
            return httpx.Response(200, text=text, request=request)

        result = self._run_with_fetch(rediscovery_id, valid_fetch)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(
            [url for url in requests if not url.endswith("/robots.txt")],
            [
                self.origin + "/careers",
                self.origin + "/jobs-v1.json",
                self.origin + "/jobs/recovered-role",
            ],
        )

    def test_rediscovery_worker_blocks_stale_revision_at_enrollment_time(self):
        rediscovery_id = self._queue_broken_rediscovery()
        bumped = False

        def stale_on_enrollment_fetch(url, _deadline):
            nonlocal bumped
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/":
                text = '<html><head><title>Monitored Employer</title></head><body><a href="/careers">Careers</a></body></html>'
            elif request.url.path == "/careers":
                text = '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
            elif request.url.path == "/jobs-v1.json":
                # Simulate a concurrent monitoring revision bump before enrollment_guard runs.
                if not bumped:
                    bumped = True
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.company_source_monitoring).where(
                            m.company_source_monitoring.c.source_id == self.source["id"]
                        ).values(revision=m.company_source_monitoring.c.revision + 1))
                text = (
                    '{"version":"https://jsonfeed.org/version/1.1","items":['
                    '{"id":"stale-role","title":"Stale Engineer",'
                    '"url":"https://monitored.example/jobs/stale-role",'
                    '"content_text":"Python services"}]}'
                )
            else:
                self.fail(f"unexpected egress URL during stale rediscovery: {url}")
            return httpx.Response(200, text=text, request=request)

        result = self._run_with_fetch(rediscovery_id, stale_on_enrollment_fetch)
        self.assertEqual(result["status"], "BLOCKED", result)
        with self.store.engine.connect() as connection:
            op = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == rediscovery_id)).mappings().one())
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "MONITOR_OPERATION_SUPERSEDED")
        self.assertEqual(self.store.count("canonical_jobs"), 0)
