"""Opt-in PostgreSQL lock and transaction proof for monitored rediscovery (#297).

Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test* database.
Each test owns one isolated UUID schema (created after loopback validation,
migrated via Alembic, and dropped only if schema creation succeeded).
"""
import copy
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import OperationalError

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    configure_monitoring, schedule_company_sources, source_version,
)
from services.company_discovery.public_resolution import resolve_public_company
from services.company_discovery.sources import upsert_company_job_source
from services.discovery.search_profiles import save_search_profile
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


@unittest.skipUnless(
    os.environ.get("MJOBS_TEST_POSTGRES_URL"),
    "Requires disposable loopback MJOBS_TEST_POSTGRES_URL",
)
class MonitoredRediscoveryPostgresTests(unittest.TestCase):
    def setUp(self):
        url = disposable_url(os.environ["MJOBS_TEST_POSTGRES_URL"])
        self._schema = "monitored_rediscovery_" + uuid4().hex
        self._admin = create_engine(url, connect_args={"connect_timeout": 5}, hide_parameters=True)
        self.addCleanup(self._admin.dispose)
        with self._admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self._schema + '"'))
        self.addCleanup(self._drop_owned_schema)

        self.url = url.update_query_dict({
            "options": f"-csearch_path={self._schema} -clock_timeout=5000 -cstatement_timeout=30000"
        }).render_as_string(hide_password=False)
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.url}):
            command.upgrade(Config("alembic.ini"), "head")

        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.assertEqual(self.store.engine.dialect.name, "postgresql")
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        save_search_profile(self.store, dict(
            id="all-sources", profile_id="fixture", name="All sources", source_ids=[]))
        self._output_dir = str(Path("outputs") / "test-monitored-rediscovery-pg" / self._schema)
        self.env = dict(
            MJOBS_DATABASE_URL=self.url,
            MJOBS_OPERATION_MODE="PERSONAL",
            MJOBS_REDIS_URL="redis://127.0.0.1:1/0",
            MJOBS_OUTPUT_DIR=self._output_dir,
        )

        self.origin = "https://monitored.example"
        self.company_id = identity("public-company-origin", self.origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.company_id, name="Monitored Employer", domain=""))
        record_company_domain(
            self.store,
            self.company_id,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-official-domain"],
        )
        self.primary_source = upsert_company_job_source(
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
        self.sibling_source = upsert_company_job_source(
            self.store,
            company_id=self.company_id,
            provider="rss",
            tenant_identifier=self.company_id,
            career_url=self.origin + "/careers",
            feed_url=self.origin + "/jobs.xml",
            collection_strategy="RSS",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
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

    def _drop_owned_schema(self):
        suffix = self._schema.removeprefix("monitored_rediscovery_")
        if (not self._schema.startswith("monitored_rediscovery_") or len(suffix) != 32
                or any(char not in "0123456789abcdef" for char in suffix)):
            raise ValueError("Unexpected disposable monitored rediscovery schema")
        with self._admin.begin() as connection:
            connection.execute(text('DROP SCHEMA "' + self._schema + '" CASCADE'))

    def _run_with_fetch(self, operation_id, fetch_fn):
        with patch.dict(os.environ, self.env), patch(
                "services.company_discovery.public_client.PublicCompanyClient._request_once",
                side_effect=fetch_fn):
            return execute_operation(operation_id)

    @staticmethod
    def _monitor(store, source_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id)).mappings().one())

    @staticmethod
    def _operation(store, operation_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    @staticmethod
    def _source(store, source_id):
        with store.engine.connect() as connection:
            return dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == source_id)).mappings().one())

    @staticmethod
    def _migration_audits(store, source_id):
        with store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW",
            )).mappings()]

    def _break_primary_and_run_sibling(self, careers_html):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 2)
        operation_ids = {row["source_id"]: row["operation_id"] for row in scheduled}
        primary_op = operation_ids[self.primary_source["id"]]
        sibling_op = operation_ids[self.sibling_source["id"]]

        def monitored_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if (request.url.host == "developers.greenhouse.io"
                    and request.url.path == "/job-board.html"):
                text_body = (
                    '<html><a href="https://monitored.example/jobs-v2.json">JSON feed</a>'
                    '<a href="https://monitored.example/jobs.xml">RSS feed</a></html>'
                )
            elif request.url.path == "/robots.txt":
                text_body = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text_body = careers_html
            elif request.url.path == "/jobs.xml":
                text_body = (
                    '<rss version="2.0"><channel><item><guid>sibling-role</guid>'
                    '<title>Sibling Engineer</title>'
                    '<link>https://monitored.example/jobs/sibling-role</link>'
                    '<description>Python services</description></item></channel></rss>'
                )
            elif request.url.path == "/jobs/sibling-role":
                text_body = "<html>No structured identity</html>"
            else:
                self.fail(f"unexpected fetch during refresh: {url}")
            return httpx.Response(200, text=text_body, request=request)

        primary_result = self._run_with_fetch(primary_op, monitored_fetch)
        self.assertEqual(primary_result["status"], "BLOCKED", primary_result)
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])

        sibling_result = self._run_with_fetch(sibling_op, monitored_fetch)
        self.assertEqual(sibling_result["status"], "COMPLETED", sibling_result)
        self.assertEqual(self._monitor(self.store, self.sibling_source["id"])["status"], "HEALTHY")
        return monitor["rediscovery_operation_id"]

    def _v2_fetch(self, careers_html):
        def fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if (request.url.host == "developers.greenhouse.io"
                    and request.url.path == "/job-board.html"):
                text_body = (
                    '<html><a href="https://monitored.example/jobs-v2.json">JSON feed</a>'
                    '<a href="https://monitored.example/jobs.xml">RSS feed</a></html>'
                )
            elif request.url.path == "/robots.txt":
                text_body = "User-agent: *\nAllow: /"
            elif request.url.path == "/":
                text_body = '<html><head><title>Monitored Employer</title></head><body><a href="/careers">Careers</a></body></html>'
            elif request.url.path == "/careers":
                text_body = careers_html
            elif request.url.path == "/jobs-v2.json":
                text_body = (
                    '{"version":"https://jsonfeed.org/version/1.1","items":['
                    '{"id":"v2-role","title":"Replacement Engineer",'
                    '"url":"https://monitored.example/jobs/v2-role",'
                    '"content_text":"Python services"}]}'
                )
            else:
                self.fail(f"unexpected fetch during rediscovery: {url}")
            headers = ({"content-type": "application/feed+json"}
                       if request.url.path == "/jobs-v2.json" else {})
            return httpx.Response(200, text=text_body, headers=headers, request=request)
        return fetch

    def test_postgres_current_operation_records_bound_migration_review_without_rebinding(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
            '<link rel="documentation" href="https://developers.greenhouse.io/job-board.html">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        result = self._run_with_fetch(rediscovery_id, self._v2_fetch(careers_html))
        self.assertEqual(result["status"], "BLOCKED", result)

        op = self._operation(self.store, rediscovery_id)
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")

        audits = self._migration_audits(self.store, self.primary_source["id"])
        self.assertEqual(len(audits), 1)
        payload = audits[0]["payload"]
        self.assertEqual(payload["monitoring_operation_id"], rediscovery_id)
        self.assertEqual(payload["monitoring_revision"], 1)
        self.assertEqual(payload["previous_endpoint"], self.origin + "/jobs-v1.json")
        self.assertEqual(payload["endpoint"], self.origin + "/jobs-v2.json")
        self.assertIs(payload["verified_domain_match"], True)

        self.store.engine.dispose()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        primary_after = self._source(reopened, self.primary_source["id"])
        self.assertEqual({key: primary_after[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(self._monitor(reopened, self.primary_source["id"])["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(self._monitor(reopened, self.sibling_source["id"])["status"], "HEALTHY")

    def test_postgres_stale_revision_blocks_before_recording_migration_review(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
            '<link rel="documentation" href="https://developers.greenhouse.io/job-board.html">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        bumped = False
        base_fetch = self._v2_fetch(careers_html)

        def stale_fetch(url, deadline):
            nonlocal bumped
            if not bumped and url.endswith("/jobs-v2.json"):
                bumped = True
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.company_source_monitoring).where(
                        m.company_source_monitoring.c.source_id == self.primary_source["id"]
                    ).values(revision=m.company_source_monitoring.c.revision + 1))
            return base_fetch(url, deadline)

        result = self._run_with_fetch(rediscovery_id, stale_fetch)
        self.assertEqual(result["status"], "BLOCKED", result)
        op = self._operation(self.store, rediscovery_id)
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "MONITOR_OPERATION_SUPERSEDED")
        self.assertEqual(self._migration_audits(self.store, self.primary_source["id"]), [])

    def test_postgres_row_lock_held_by_enrollment_and_contention_fails_fast(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
            '<link rel="documentation" href="https://developers.greenhouse.io/job-board.html">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        probed = False

        def lock_probing_resolve(store_arg, candidate, *, connection=None, lock_verified=False):
            nonlocal probed
            if connection is not None and not probed:
                probed = True
                contender = Store(self.url)
                try:
                    probes = (
                        select(m.company_sources.c.id).where(
                            m.company_sources.c.id == self.primary_source["id"]
                        ).with_for_update(nowait=True),
                        select(m.company_source_monitoring.c.source_id).where(
                            m.company_source_monitoring.c.source_id == self.primary_source["id"]
                        ).with_for_update(nowait=True),
                    )
                    for probe in probes:
                        # NOWAIT aborts the current PostgreSQL transaction. Give
                        # each row-lock assertion its own rollback boundary so
                        # the next probe observes its own lock result (55P03).
                        with self.assertRaises(OperationalError) as raised:
                            with contender.engine.begin() as other:
                                other.execute(probe).one()
                        self.assertEqual(
                            getattr(raised.exception.orig, "sqlstate", None), "55P03"
                        )
                finally:
                    contender.engine.dispose()
            return resolve_public_company(
                store_arg, candidate, connection=connection, lock_verified=lock_verified)

        with patch("services.company_discovery.flywheel.resolve_public_company", side_effect=lock_probing_resolve):
            result = self._run_with_fetch(rediscovery_id, self._v2_fetch(careers_html))
        self.assertTrue(probed)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(len(self._migration_audits(self.store, self.primary_source["id"])), 1)

    def test_postgres_changed_authority_during_rediscovery_blocks_without_audit(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
            '<link rel="documentation" href="https://developers.greenhouse.io/job-board.html">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        changed = False
        base_fetch = self._v2_fetch(careers_html)

        def authority_change_fetch(url, deadline):
            nonlocal changed
            if not changed and url.endswith("/jobs-v2.json"):
                changed = True
                other_company = "other-company"
                with self.store.engine.begin() as connection:
                    # Revoke only this test's original proof; then establish a
                    # single, different verified owner in its own committed
                    # transaction below.
                    connection.execute(update(m.company_domains).where(
                        m.company_domains.c.company_id == self.company_id,
                        m.company_domains.c.domain == "monitored.example",
                    ).values(verified=False))
                    upsert(connection, m.companies, dict(
                        id=other_company, name="Other Employer", domain=""))
                record_company_domain(
                    self.store,
                    other_company,
                    "monitored.example",
                    "VERIFIED_EXISTING_DOMAIN",
                    ["verified-other-owner"],
                )
                with self.store.engine.connect() as connection:
                    authorities = connection.execute(select(m.company_domains).where(
                        m.company_domains.c.domain == "monitored.example",
                        m.company_domains.c.verified.is_(True),
                    )).mappings().all()
                self.assertEqual(
                    [(row["company_id"], row["evidence"]) for row in authorities],
                    [(other_company, ["verified-other-owner"])],
                )
            return base_fetch(url, deadline)

        result = self._run_with_fetch(rediscovery_id, authority_change_fetch)
        self.assertEqual(result["status"], "BLOCKED", result)
        op = self._operation(self.store, rediscovery_id)
        self.assertEqual(op["state"], "BLOCKED")
        self.assertEqual(op["error"], "MONITOR_COMPANY_IDENTITY_CHANGED")
        self.assertEqual(self._migration_audits(self.store, self.primary_source["id"]), [])
