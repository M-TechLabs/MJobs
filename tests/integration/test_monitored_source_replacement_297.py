"""Bound migration-review evidence and no-effect retention for broken monitored sources."""
import copy
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update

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
from cli.company_source_migration import main as migration_cli_main


class MonitoredSourceReplacementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'source-replacement.db').as_posix()}"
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

        self.primary_origin = "https://monitored.example"
        self.primary_company = identity("public-company-origin", self.primary_origin)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=self.primary_company, name="Monitored Employer", domain=""))
        self.primary_source = upsert_company_job_source(
            self.store,
            company_id=self.primary_company,
            provider="json_feed",
            tenant_identifier=self.primary_company,
            career_url=self.primary_origin + "/careers",
            public_api_url=self.primary_origin + "/jobs-v1.json",
            collection_strategy="PUBLIC_JSON",
            enabled=True,
            discovered_automatically=True,
            confidence=0.88,
        )
        self.sibling_source = upsert_company_job_source(
            self.store,
            company_id=self.primary_company,
            provider="rss",
            tenant_identifier=self.primary_company,
            career_url=self.primary_origin + "/careers",
            feed_url=self.primary_origin + "/jobs.xml",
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

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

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
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = careers_html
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
                self.fail(f"unexpected fetch during refresh: {url}")
            return httpx.Response(200, text=text, request=request)

        primary_result = self._run_with_fetch(primary_op, monitored_fetch)
        self.assertEqual(primary_result["status"], "BLOCKED", primary_result)
        monitor = self._monitor(self.store, self.primary_source["id"])
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["last_error"], "MONITOR_FEED_CHANGED")
        self.assertIsNotNone(monitor["rediscovery_operation_id"])

        sibling_result = self._run_with_fetch(sibling_op, monitored_fetch)
        self.assertEqual(sibling_result["status"], "COMPLETED", sibling_result)
        self.assertEqual(self._monitor(self.store, self.sibling_source["id"])["status"], "HEALTHY")
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        return monitor["rediscovery_operation_id"]

    def _v2_rediscovery_fetch(self, careers_html):
        def rediscovery_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/":
                text = '<html><head><title>Monitored Employer</title></head><body><a href="/careers">Careers</a></body></html>'
            elif request.url.path == "/careers":
                text = careers_html
            elif request.url.path == "/jobs-v2.json":
                text = (
                    '{"version":"https://jsonfeed.org/version/1.1","items":['
                    '{"id":"v2-role","title":"Replacement Engineer",'
                    '"url":"https://monitored.example/jobs/v2-role",'
                    '"content_text":"Python services"}]}'
                )
            else:
                self.fail(f"unexpected fetch during rediscovery: {url}")
            headers = ({"content-type": "application/feed+json"}
                       if request.url.path == "/jobs-v2.json" else {})
            return httpx.Response(200, text=text, headers=headers, request=request)
        return rediscovery_fetch

    def _assert_no_effect_after_reopen(self, expected_primary_status="REDISCOVERY_REQUIRED",
                                       expected_sibling_status="HEALTHY"):
        self.assertEqual(schedule_company_sources(self.store)["scheduled"], [])
        self.store.engine.dispose()
        self.store = Store(self.url)
        primary_after = self._source(self.store, self.primary_source["id"])
        self.assertEqual({key: primary_after[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(self._monitor(self.store, self.primary_source["id"])["status"],
                         expected_primary_status)
        self.assertEqual(self._monitor(self.store, self.sibling_source["id"])["status"],
                         expected_sibling_status)
        with self.store.engine.connect() as connection:
            jobs = [dict(row) for row in connection.execute(select(m.jobs)).mappings()]
        self.assertEqual([job["requisition"] for job in jobs], ["sibling-role"])

    def test_rediscovery_migration_review_binds_old_source_and_verified_evidence(self):
        record_company_domain(
            self.store,
            self.primary_company,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-official-domain"],
        )
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)

        rediscovery_result = self._run_with_fetch(rediscovery_id, self._v2_rediscovery_fetch(careers_html))
        self.assertEqual(rediscovery_result["status"], "BLOCKED", rediscovery_result)

        rediscovery_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(rediscovery_op["state"], "BLOCKED")
        self.assertEqual(rediscovery_op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")

        audits = self._migration_audits(self.store, self.primary_source["id"])
        self.assertEqual(len(audits), 1)
        payload = audits[0]["payload"]
        self.assertEqual(payload["company_source_id"], self.primary_source["id"])
        self.assertEqual(payload["previous_company_id"], self.primary_company)
        self.assertEqual(payload["previous_provider"], "json_feed")
        self.assertEqual(payload["previous_tenant"], self.primary_company)
        self.assertEqual(payload["previous_collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(payload["previous_career_url"], self.primary_origin + "/careers")
        self.assertEqual(payload["previous_endpoint"], self.primary_origin + "/jobs-v1.json")
        self.assertEqual(payload["provider"], "json_feed")
        self.assertEqual(payload["tenant"], self.primary_company)
        self.assertEqual(payload["endpoint"], self.primary_origin + "/jobs-v2.json")
        self.assertEqual(payload["careers_url"], self.primary_origin + "/careers")
        self.assertEqual(payload["proposed_company_id"], self.primary_company)
        self.assertEqual(payload["proposed_collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(payload["resolution_evidence"], ["VERIFIED_DOMAIN_MATCH"])
        self.assertEqual(payload["resolution_domain"], "monitored.example")
        self.assertIs(payload["verified_domain_match"], True)
        self.assertEqual(payload["identity_authorization"], "VERIFIED_DOMAIN_MATCH")
        self.assertEqual(payload["monitoring_operation_id"], rediscovery_id)
        self.assertEqual(payload["monitoring_revision"], 1)
        self.assertIs(payload["consent_ready"], True)
        self.assertEqual(payload["proposal_version"], 1)
        self.assertEqual(payload["proposal_state"], "PENDING")
        self.assertEqual(payload["source_version"], source_version(
            self._source(self.store, self.primary_source["id"])))
        self.assertEqual(payload["monitoring_operation_attempt"], 1)
        self.assertEqual(payload["verified_company_id"], self.primary_company)
        self.assertEqual(payload["verified_tenant"], self.primary_company)
        self.assertEqual(payload["verified_origin"], self.primary_origin)
        self.assertEqual(payload["validated_feed_final_url"], self.primary_origin + "/jobs-v2.json")
        self.assertEqual(payload["validated_feed_content_type"], "application/feed+json")
        feed_bytes = (
            b'{"version":"https://jsonfeed.org/version/1.1","items":['
            b'{"id":"v2-role","title":"Replacement Engineer",'
            b'"url":"https://monitored.example/jobs/v2-role",'
            b'"content_text":"Python services"}]}'
        )
        self.assertEqual(payload["validated_feed_sha256"], hashlib.sha256(feed_bytes).hexdigest())
        self.assertNotIn("response_body", payload)

        self._assert_no_effect_after_reopen()

    def test_verified_rss_to_json_rediscovery_is_approved_from_durable_cli_receipt(self):
        """Run the real RSS monitor -> rediscovery -> durable receipt -> CLI path."""
        # Keep only the RSS identity for this company/career URL: a preexisting
        # JSON source at that identity would correctly prevent insert-only
        # replacement from being proposed.
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == self.primary_source["id"]))
            connection.execute(delete(m.company_sources).where(
                m.company_sources.c.id == self.primary_source["id"]))
        self.primary_source = self.sibling_source
        self.source_snapshot = {
            key: self.primary_source[key]
            for key in ("id", "company_id", "provider", "tenant", "career_url",
                        "endpoint", "collection_strategy", "enabled")
        }
        source_id = self.primary_source["id"]
        record_company_domain(
            self.store, self.primary_company, "monitored.example",
            "VERIFIED_EXISTING_DOMAIN", ["verified-official-domain"],
        )

        # Capture existing RSS history through the ordinary scheduled worker.
        old_careers_html = (
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual([row["source_id"] for row in scheduled], [source_id])

        def old_rss_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = old_careers_html
            elif request.url.path == "/jobs.xml":
                text = (
                    '<rss version="2.0"><channel><item><guid>old-rss-role</guid>'
                    '<title>Historical RSS Engineer</title>'
                    '<link>https://monitored.example/jobs/old-rss-role</link>'
                    '<description>Python services</description></item></channel></rss>'
                )
            elif request.url.path == "/jobs/old-rss-role":
                text = "<html>No structured identity</html>"
            else:
                self.fail(f"unexpected fetch during initial RSS refresh: {url}")
            return httpx.Response(200, text=text, request=request)

        initial_result = self._run_with_fetch(scheduled[0]["operation_id"], old_rss_fetch)
        self.assertEqual(initial_result["status"], "COMPLETED", initial_result)
        with self.store.engine.connect() as connection:
            old_job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.requisition == "old-rss-role")).mappings().one())
            old_observation = dict(connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.company_source_id == source_id,
                m.source_quality_observations.c.succeeded.is_(True),
            )).mappings().one())
            old_import_receipts = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.primary_company,
                m.audit.c.action == "COMPANY_FEED_IMPORT_COMPLETE",
            )).scalars())
        self.assertTrue(old_import_receipts)
        self.assertEqual(old_observation["source_endpoint"], self.primary_source["endpoint"])

        # Make the same monitor due. The normal refresh observes the missing RSS
        # advertisement and persists the bound rediscovery operation.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id
            ).values(next_due=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()))
        changed_careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
        )
        broken_schedule = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual([row["source_id"] for row in broken_schedule], [source_id])

        def broken_rss_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = changed_careers_html
            else:
                self.fail(f"broken RSS refresh must not fetch an unadvertised feed: {url}")
            return httpx.Response(200, text=text, request=request)

        broken_result = self._run_with_fetch(
            broken_schedule[0]["operation_id"], broken_rss_fetch)
        self.assertEqual(broken_result["status"], "BLOCKED", broken_result)
        monitor = self._monitor(self.store, source_id)
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        rediscovery_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(rediscovery_id)
        rediscovery_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(rediscovery_op["kind"], "COMPANY_DISCOVER")
        self.assertEqual(rediscovery_op["entity_id"], self.primary_company)
        self.assertEqual(rediscovery_op["params"]["monitoring_source_id"], source_id)
        self.assertEqual(rediscovery_op["params"]["monitoring_revision"], monitor["revision"])

        rediscovery_result = self._run_with_fetch(
            rediscovery_id, self._v2_rediscovery_fetch(changed_careers_html))
        self.assertEqual(rediscovery_result["status"], "BLOCKED", rediscovery_result)
        rediscovery_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(rediscovery_op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
        receipts = self._migration_audits(self.store, source_id)
        self.assertEqual(len(receipts), 1)
        proposal_id = receipts[0]["id"]
        proposal = receipts[0]["payload"]
        self.assertEqual(proposal["previous_provider"], "rss")
        self.assertEqual(proposal["provider"], "json_feed")
        self.assertEqual(proposal["monitoring_operation_id"], rediscovery_id)
        self.assertEqual(proposal["monitoring_operation_attempt"], rediscovery_op["attempt_count"])
        self.assertEqual(proposal["monitoring_revision"], monitor["revision"])
        self.assertIs(proposal["consent_ready"], True)
        self.assertEqual(self._source(self.store, source_id)["provider"], "rss")
        self.assertTrue(self._source(self.store, source_id)["enabled"])

        # Inspect and approve via the ordinary local CLI. The proposal itself
        # comes only from the durable worker receipt; the test seeds no proposal.
        list_out, list_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            list_rc = migration_cli_main(
                ["list", "--limit", "10"], output=list_out, errors=list_err)
        self.assertEqual(list_rc, 0, list_err.getvalue())
        self.assertEqual([item["proposal_id"] for item in
                          json.loads(list_out.getvalue())["proposals"]], [proposal_id])
        inspect_out, inspect_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            inspect_rc = migration_cli_main(
                ["inspect", "--source-id", source_id, "--proposal-id", proposal_id],
                output=inspect_out, errors=inspect_err)
        self.assertEqual(inspect_rc, 0, inspect_err.getvalue())
        inspected = json.loads(inspect_out.getvalue())
        self.assertEqual(inspected["operation_id"], rediscovery_id)
        self.assertEqual(inspected["source_id"], source_id)
        self.assertEqual(inspected["proposed_strategy"], "PUBLIC_JSON")
        typed_prompts = []
        approve_out, approve_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            approve_rc = migration_cli_main([
                "approve", "--source-id", source_id,
                "--source-version", inspected["source_version"],
                "--proposal-id", proposal_id,
                "--proposal-sha256", inspected["proposal_sha256"],
                "--monitoring-revision", str(inspected["monitoring_revision"]),
                "--operation-id", inspected["operation_id"],
                "--operation-attempt", str(inspected["operation_attempt"]),
            ], input_fn=lambda _prompt: typed_prompts.append(True) or f"approve {proposal_id}",
                output=approve_out, errors=approve_err)
        self.assertEqual(approve_rc, 0, approve_err.getvalue())
        self.assertEqual(typed_prompts, [True])
        approval = json.loads(approve_out.getvalue().splitlines()[-1])
        self.assertEqual(approval["result"], "APPROVED")
        replacement_id = approval["replacement_source_id"]

        # Reopen and verify insert-only transfer plus retained RSS job,
        # observation and both immutable review/approval history rows.
        self.store.engine.dispose()
        self.store = Store(self.url)
        list_out, list_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            list_rc = migration_cli_main(
                ["list", "--limit", "10"], output=list_out, errors=list_err)
        self.assertEqual(list_rc, 0, list_err.getvalue())
        self.assertEqual(json.loads(list_out.getvalue())["proposals"], [])
        old_after = self._source(self.store, source_id)
        old_monitor_after = self._monitor(self.store, source_id)
        replacement_after = self._source(self.store, replacement_id)
        replacement_monitor_after = self._monitor(self.store, replacement_id)
        self.assertFalse(old_after["enabled"])
        self.assertFalse(old_monitor_after["enabled"])
        self.assertEqual(old_monitor_after["last_error"], "MONITOR_SOURCE_REPLACED")
        self.assertEqual(old_after["endpoint"], self.primary_source["endpoint"])
        self.assertEqual(replacement_after["provider"], "json_feed")
        self.assertEqual(replacement_after["collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(replacement_after["endpoint"], proposal["validated_feed_final_url"])
        self.assertTrue(replacement_after["enabled"])
        self.assertTrue(replacement_monitor_after["enabled"])
        self.assertEqual(replacement_monitor_after["poll_interval"], monitor["poll_interval"])
        with self.store.engine.connect() as connection:
            retained_job = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.id == old_job["id"], m.jobs.c.requisition == "old-rss-role"
            )).scalar_one_or_none()
            retained_observation = connection.execute(select(m.source_quality_observations.c.id).where(
                m.source_quality_observations.c.id == old_observation["id"],
                m.source_quality_observations.c.company_source_id == source_id,
            )).scalar_one_or_none()
            approvals = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_APPROVED",
            )).mappings())
            reviews = list(connection.execute(select(m.audit).where(
                m.audit.c.id == proposal_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW",
            )).mappings())
        self.assertEqual(retained_job, old_job["id"])
        self.assertEqual(retained_observation, old_observation["id"])
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["payload"]["proposal_id"], proposal_id)
        self.assertEqual(approvals[0]["payload"]["operation_id"], rediscovery_id)
        self.assertEqual(len(reviews), 1)

    def test_unverified_domain_does_not_claim_authorization_in_migration_review(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)

        rediscovery_result = self._run_with_fetch(rediscovery_id, self._v2_rediscovery_fetch(careers_html))
        self.assertEqual(rediscovery_result["status"], "BLOCKED", rediscovery_result)

        audits = self._migration_audits(self.store, self.primary_source["id"])
        self.assertEqual(len(audits), 1)
        payload = audits[0]["payload"]
        self.assertEqual(payload["resolution_evidence"], ["CANDIDATE_DOMAIN_UNVERIFIED"])
        self.assertIs(payload["verified_domain_match"], False)
        self.assertIsNone(payload["identity_authorization"])
        self.assertNotIn("consent_ready", payload)

        self._assert_no_effect_after_reopen()

    def test_cross_company_owner_records_conflict_without_mutating_source(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)

        other_company = "other-company"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, dict(
                id=other_company, name="Other Employer", domain=""))
        record_company_domain(
            self.store,
            other_company,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-other-owner"],
        )

        rediscovery_result = self._run_with_fetch(rediscovery_id, self._v2_rediscovery_fetch(careers_html))
        self.assertEqual(rediscovery_result["status"], "BLOCKED", rediscovery_result)

        rediscovery_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(rediscovery_op["state"], "BLOCKED")
        self.assertEqual(rediscovery_op["error"], "MONITOR_COMPANY_IDENTITY_CHANGED")
        self.assertEqual(self._migration_audits(self.store, self.primary_source["id"]), [])

        self._assert_no_effect_after_reopen(
            expected_primary_status="BLOCKED", expected_sibling_status="BLOCKED")

    def test_conflicting_alternate_rejects_before_migration_review_and_retains_state(self):
        careers_html = (
            '<a href="https://boards.greenhouse.io/monitored-gh">GH Jobs</a>'
            '<a href="https://jobs.lever.co/monitored-lever">Lever Jobs</a>'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)

        def conflict_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/":
                text = '<html><head><title>Monitored Employer</title></head><body><a href="/careers">Careers</a></body></html>'
            elif request.url.path == "/careers":
                text = careers_html
            else:
                self.fail(f"unexpected fetch during conflicting rediscovery: {url}")
            return httpx.Response(200, text=text, request=request)

        conflict_result = self._run_with_fetch(rediscovery_id, conflict_fetch)
        self.assertEqual(conflict_result["status"], "BLOCKED", conflict_result)

        conflict_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(conflict_op["state"], "BLOCKED")
        self.assertEqual(conflict_op["error"], "COMPANY_ATS_REVIEW_REQUIRED")
        self.assertEqual(self._migration_audits(self.store, self.primary_source["id"]), [])

        self._assert_no_effect_after_reopen()

    def test_stale_operation_aborts_before_recording_migration_review(self):
        record_company_domain(
            self.store,
            self.primary_company,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-official-domain"],
        )
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        bumped = False
        base_fetch = self._v2_rediscovery_fetch(careers_html)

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

        self._assert_no_effect_after_reopen()

    def test_rediscovery_bound_to_foreign_source_cannot_propose_migration(self):
        record_company_domain(
            self.store,
            self.primary_company,
            "monitored.example",
            "VERIFIED_EXISTING_DOMAIN",
            ["verified-official-domain"],
        )
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)
        operation = self._operation(self.store, rediscovery_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == rediscovery_id
            ).values(params={**operation["params"], "monitoring_source_id": self.sibling_source["id"]}))

        result = self._run_with_fetch(
            rediscovery_id, self._v2_rediscovery_fetch(careers_html))
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(self._operation(self.store, rediscovery_id)["error"],
                         "MONITOR_OPERATION_SUPERSEDED")
        self.assertEqual(self._migration_audits(self.store, self.primary_source["id"]), [])
        self.assertEqual(self._migration_audits(self.store, self.sibling_source["id"]), [])
        self._assert_no_effect_after_reopen()
