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
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.monitoring import (
    configure_monitoring, schedule_company_sources, source_version,
)
from services.company_discovery.triggers import queue_company_discovery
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

    def test_manual_rediscovery_is_source_bound_and_replay_safe(self):
        source_id = self.primary_source["id"]
        with self.store.engine.begin() as connection:
            self.store._audit(connection, "fixture", "COMPANY_DISCOVERED", {
                "company_id": self.primary_company,
            })
        # The view policy associates companies through profile-owned discovery receipts.
        version = source_version(self.primary_source)
        revision = self._monitor(self.store, source_id)["revision"]
        client = TestClient(create_app(self.store, self.primary_origin, self.root, operation_mode="PERSONAL"))
        with client:
            payload = {"profile_id": "fixture", "source_version": version,
                       "monitoring_revision": revision, "request_id": "request-1"}
            response = client.post(f"/company-sources/{source_id}/rediscover", json=payload)
            self.assertEqual(response.status_code, 202, response.text)
            first_operation = self._operation(self.store, response.json()["operation_id"])
            replay = client.post(f"/company-sources/{source_id}/rediscover", json=payload)
            self.assertEqual(replay.status_code, 202, replay.text)
            self.assertEqual(response.json(), replay.json())
            op_id = response.json()["operation_id"]
            operation = self._operation(self.store, op_id)
            self.assertEqual(operation["updated_at"], first_operation["updated_at"])
            self.assertEqual(op_id, identity("operation-task", "COMPANY_DISCOVER",
                identity("manual-monitor-rediscovery-v1", source_id, "fixture", "request-1")))
            self.assertEqual(operation["params"]["monitoring_source_id"], source_id)
            self.assertEqual(operation["params"]["monitoring_snapshot"], {
                key: self.primary_source[key] for key in (
                    "company_id", "provider", "tenant", "endpoint", "career_url",
                    "collection_strategy", "collector_source_id")})
            self.assertEqual(operation["params"]["monitoring_revision"], revision)
            self.assertEqual(operation["params"]["profile_id"], "fixture")
            self.assertEqual(self._source(self.store, source_id)["career_url"], self.primary_origin + "/careers")
            changed = {**payload, "source_version": "0" * 64}
            conflict = client.post(f"/company-sources/{source_id}/rediscover", json=changed)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["detail"], "MONITOR_REDISCOVERY_REQUEST_CONFLICT")
            active = client.post(f"/company-sources/{source_id}/rediscover",
                                 json={**payload, "request_id": "request-active"})
            self.assertEqual(active.status_code, 409)
            self.assertEqual(active.json()["detail"], "MONITOR_ACTIVE_OPERATION")
            stale = client.post(f"/company-sources/{source_id}/rediscover",
                                json={**payload, "source_version": "0" * 64, "request_id": "request-stale"})
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["detail"], "MONITOR_SOURCE_VERSION_CONFLICT")
            rediscovery_result = self._run_with_fetch(op_id, self._same_source_rediscovery_fetch())
            self.assertEqual(rediscovery_result["status"], "COMPLETED", rediscovery_result)
            terminal = self._operation(self.store, op_id)
            self.assertEqual(terminal["state"], "COMPLETED")
            source_after_worker = self._source(self.store, source_id)
            self.assertEqual({key: source_after_worker[key] for key in self.source_snapshot}, self.source_snapshot)
            listed = client.get(f"/company-sources/view?profile_id=fixture")
            view = next(row for row in listed.json()["company_sources"] if row["id"] == source_id)
            self.assertEqual(view["monitoring"]["rediscovery_operation_state"], terminal["state"])
            self.assertFalse(view["monitoring"]["rediscovery_active"])
            cooldown = client.post(f"/company-sources/{source_id}/rediscover", json={
                **payload, "request_id": "request-cooldown"})
            self.assertEqual(cooldown.status_code, 409)
            self.assertEqual(cooldown.json()["detail"], "MONITOR_COOLDOWN")

            second_profile = copy.deepcopy(PROFILE)
            second_profile["id"] = "fixture-second"
            self.store.save_profile(second_profile)
            with self.store.engine.begin() as connection:
                self.store._audit(connection, "fixture-second", "COMPANY_DISCOVERED", {
                    "company_id": self.primary_company,
                })
                old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
                connection.execute(update(m.operations).where(m.operations.c.id == op_id).values(updated_at=old))
                connection.execute(update(m.audit).where(
                    m.audit.c.entity_id == source_id,
                    m.audit.c.action == "COMPANY_SOURCE_REDISCOVERY_REQUEST").values(timestamp=old))
            second = client.post(f"/company-sources/{source_id}/rediscover", json={
                **payload, "profile_id": "fixture-second"})
            self.assertEqual(second.status_code, 202, second.text)
            self.assertNotEqual(second.json()["operation_id"], op_id)
            self.assertEqual(self._operation(self.store, second.json()["operation_id"])
                             ["params"]["profile_id"], "fixture-second")
            second_replay = client.post(f"/company-sources/{source_id}/rediscover", json={
                **payload, "profile_id": "fixture-second"})
            self.assertEqual(second_replay.json(), second.json())

            sibling_id = self.sibling_source["id"]
            sibling_version = source_version(self.sibling_source)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == sibling_id).values(status="IDLE"))
                connection.execute(m.audit.insert().values(id="pending-migration-review", entity_id=sibling_id,
                    action="COMPANY_SOURCE_MIGRATION_REVIEW", payload={"proposal_state": "PENDING",
                        "monitoring_revision": revision},
                    timestamp=datetime.now(timezone.utc).isoformat()))
            pending = client.post(f"/company-sources/{sibling_id}/rediscover", json={
                "profile_id": "fixture", "source_version": sibling_version,
                "monitoring_revision": revision, "request_id": "request-pending"})
            self.assertEqual(pending.status_code, 409)
            self.assertEqual(pending.json()["detail"], "MONITOR_MIGRATION_REVIEW_PENDING")
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_sources).where(m.company_sources.c.id == sibling_id)
                    .values(enabled=False))
                connection.execute(update(m.company_source_monitoring).where(
                    m.company_source_monitoring.c.source_id == sibling_id).values(status="IDLE"))
            disabled = client.post(f"/company-sources/{sibling_id}/rediscover", json={
                "profile_id": "fixture", "source_version": sibling_version,
                "monitoring_revision": revision, "request_id": "request-disabled"})
            self.assertEqual(disabled.status_code, 409)
            self.assertEqual(disabled.json()["detail"], "MONITOR_SOURCE_DISABLED")

    def _same_source_rediscovery_fetch(self):
        def fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text, headers = "User-agent: *\nAllow: /", {}
            elif request.url.path == "/careers":
                text = ('<html><title>Monitored Employer Careers</title><link rel="alternate" '
                        'type="application/feed+json" href="/jobs-v1.json"></html>')
                headers = {}
            elif request.url.path == "/jobs-v1.json":
                text = '{"version":"https://jsonfeed.org/version/1.1","items":[]}'
                headers = {"content-type": "application/feed+json"}
            else:
                self.fail(f"unexpected synthetic rediscovery fetch: {url}")
            return httpx.Response(200, text=text, headers=headers, request=request)
        return fetch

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
        self.assertNotIn("consent_ready", payload)
        self.assertNotIn("proposal_state", payload)
        self.assertNotIn("monitoring_operation_attempt", payload)
        self.assertNotIn("response_body", payload)
        self.assertEqual(self._source(self.store, self.primary_source["id"]), self.primary_source)

        self._assert_no_effect_after_reopen()

    def _approve_migration_from_cli(self, source_id, proposal_id, proposal, rediscovery_id,
                                    original_source, old_job, old_observation):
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
        self.assertEqual(inspected["source_id"], source_id)
        self.assertEqual(inspected["operation_id"], rediscovery_id)
        self.assertEqual(inspected["proposed_strategy"], "PUBLIC_JSON")
        self.assertTrue(proposal["consent_ready"])
        self.assertEqual(proposal["proposal_state"], "PENDING")
        self.assertEqual(proposal["previous_provider"], original_source["provider"])
        self.assertEqual(proposal["previous_collection_strategy"],
                         original_source["collection_strategy"])
        self.assertEqual(proposal["monitoring_operation_id"], rediscovery_id)

        with self.store.engine.connect() as connection:
            current_sources = [dict(row) for row in connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.company_id == self.primary_company,
                )
            ).mappings()]
        current_source = self._source(self.store, source_id)
        current_monitor = self._monitor(self.store, source_id)
        current_operation = self._operation(self.store, rediscovery_id)
        self.assertEqual([row["id"] for row in current_sources], [source_id])
        self.assertEqual(current_source, original_source)
        self.assertEqual(current_monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(current_monitor["source_snapshot"], {
            key: current_source[key] for key in (
                "company_id", "provider", "tenant", "endpoint", "career_url",
                "collection_strategy", "collector_source_id",
            )
        })
        self.assertEqual(current_monitor["rediscovery_operation_id"], rediscovery_id)
        self.assertEqual(current_monitor["revision"], proposal["monitoring_revision"])
        self.assertEqual(current_operation["state"], "BLOCKED")
        self.assertEqual(current_operation["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
        self.assertEqual(current_operation["params"]["monitoring_source_id"], source_id)
        self.assertEqual(current_operation["params"]["monitoring_revision"],
                         current_monitor["revision"])
        self.assertEqual(current_operation["attempt_count"],
                         proposal["monitoring_operation_attempt"])
        self.assertEqual(inspected["monitoring_revision"], current_monitor["revision"])
        self.assertEqual(inspected["operation_attempt"], current_operation["attempt_count"])
        self.assertEqual(proposal["source_version"], inspected["source_version"])
        self.assertEqual(source_version(current_source), proposal["source_version"])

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
        with self.store.engine.connect() as connection:
            all_sources = [dict(row) for row in connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.company_id == self.primary_company,
                ).order_by(m.company_sources.c.id)).mappings()]
            retained_job = connection.execute(select(m.jobs).where(
                m.jobs.c.id == old_job["id"],
            )).mappings().one_or_none()
            retained_observation = connection.execute(
                select(m.source_quality_observations).where(
                    m.source_quality_observations.c.id == old_observation["id"],
                    m.source_quality_observations.c.company_source_id == source_id,
                )).mappings().one_or_none()
            approvals = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == source_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_APPROVED",
            )).mappings())
            reviews = list(connection.execute(select(m.audit).where(
                m.audit.c.id == proposal_id,
                m.audit.c.action == "COMPANY_SOURCE_MIGRATION_REVIEW",
            )).mappings())
        self.assertFalse(old_after["enabled"])
        self.assertFalse(old_monitor_after["enabled"])
        self.assertEqual(old_monitor_after["last_error"], "MONITOR_SOURCE_REPLACED")
        self.assertEqual(old_after, {**original_source, "enabled": False})
        self.assertEqual(replacement_after["provider"], "json_feed")
        self.assertEqual(replacement_after["collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(replacement_after["career_url"], original_source["career_url"])
        self.assertEqual(replacement_after["endpoint"], proposal["validated_feed_final_url"])
        self.assertTrue(replacement_after["enabled"])
        self.assertTrue(replacement_monitor_after["enabled"])
        self.assertEqual(replacement_monitor_after["poll_interval"],
                         current_monitor["poll_interval"])
        self.assertIsNotNone(retained_job)
        self.assertIsNotNone(retained_observation)
        self.assertEqual(dict(retained_job), old_job)
        self.assertEqual(dict(retained_observation), old_observation)
        self.assertEqual({row["id"] for row in all_sources}, {source_id, replacement_id})
        self.assertEqual([row["id"] for row in all_sources if row["enabled"]], [replacement_id])
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["payload"]["proposal_id"], proposal_id)
        self.assertEqual(approvals[0]["payload"]["operation_id"], rediscovery_id)
        self.assertEqual(len(reviews), 1)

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
        original_source = self._source(self.store, source_id)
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
        self._approve_migration_from_cli(
            source_id, proposal_id, proposal, rediscovery_id,
            original_source, old_job, old_observation)

    def test_verified_structured_html_to_json_rediscovery_is_approved_from_durable_cli_receipt(self):
        """A real PUBLIC_HTML monitor must preserve its source until typed migration approval."""
        seeded_source_ids = [self.primary_source["id"], self.sibling_source["id"]]
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id.in_(seeded_source_ids)))
            connection.execute(delete(m.company_sources).where(
                m.company_sources.c.id.in_(seeded_source_ids)))

        record_company_domain(
            self.store, self.primary_company, "monitored.example",
            "VERIFIED_EXISTING_DOMAIN", ["verified-official-domain"],
        )
        candidate = {
            "company_name": "Monitored Employer",
            "company_website": self.primary_origin + "/",
            "reason": "USER_ADDED_COMPANY",
        }
        structured_posting = {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            "identifier": {"@type": "PropertyValue", "value": "structured-role"},
            "title": "Historical Structured Engineer",
            "url": self.primary_origin + "/jobs/structured-role",
            "potentialAction": {
                "@type": "ApplyAction",
                "target": self.primary_origin + "/apply/structured-role",
            },
            "description": "Python services",
            "datePosted": "2026-12-01",
            "hiringOrganization": {
                "@type": "Organization",
                "name": "Monitored Employer",
                "url": self.primary_origin + "/",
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
        old_careers_html = (
            '<html><title>Careers</title><h1>Open jobs</h1>'
            '<script type="application/ld+json">'
            + json.dumps(structured_posting) + "</script></html>"
        )
        initial_pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<html><head><title>Monitored Employer</title></head>'
                '<body><a href="/careers">Careers</a></body></html>',
            "/careers": old_careers_html,
            "/jobs/structured-role": "<html>No additional structured identity</html>",
        }
        absent_careers_pages = {
            "/sitemap.xml", "/jobs", "/careers/jobs", "/jobs/search",
            "/work-with-us", "/join-us", "/join-our-team", "/employment",
            "/opportunities",
        }

        def initial_discovery_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.host != "monitored.example":
                self.fail(f"structured discovery escaped its synthetic origin: {url}")
            if request.url.path in absent_careers_pages:
                return httpx.Response(404, request=request)
            body = initial_pages.get(request.url.path)
            if body is None:
                self.fail(f"unexpected structured discovery request: {url}")
            content_type = ("text/plain" if request.url.path == "/robots.txt"
                            else "text/html; charset=utf-8")
            return httpx.Response(
                200, text=body, headers={"content-type": content_type}, request=request)

        queued = queue_company_discovery(
            self.store, candidate, "USER_ADDED_COMPANY", profile_id="fixture", public=True)
        initial_result = self._run_with_fetch(
            queued["operation_id"], initial_discovery_fetch)
        self.assertEqual(initial_result["status"], "COMPLETED", initial_result)

        with self.store.engine.connect() as connection:
            source_rows = [dict(row) for row in connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.company_id == self.primary_company,
                )
            ).mappings()]
            self.assertEqual(connection.execute(
                select(m.company_source_monitoring)
            ).all(), [])
        self.assertEqual(len(source_rows), 1)
        source_id = source_rows[0]["id"]
        enrolled_source = source_rows[0]
        self.assertEqual(enrolled_source["provider"], "structured_html")
        self.assertEqual(enrolled_source["collection_strategy"], "PUBLIC_HTML")
        self.assertEqual(enrolled_source["endpoint"], self.primary_origin + "/careers")
        self.assertTrue(enrolled_source["enabled"])

        initial_schedule = schedule_company_sources(
            self.store, at=datetime.now(timezone.utc) + timedelta(days=2))["scheduled"]
        self.assertEqual([row["source_id"] for row in initial_schedule], [source_id])

        def old_structured_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = old_careers_html
            elif request.url.path == "/jobs/structured-role":
                text = initial_pages[request.url.path]
            else:
                self.fail(f"structured monitor fetched an unexpected URL: {url}")
            return httpx.Response(
                200, text=text, headers={"content-type": "text/html; charset=utf-8"},
                request=request)

        old_refresh = self._run_with_fetch(
            initial_schedule[0]["operation_id"], old_structured_fetch)
        self.assertEqual(old_refresh["status"], "COMPLETED", old_refresh)
        original_source = self._source(self.store, source_id)
        with self.store.engine.connect() as connection:
            old_job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.requisition == "structured-role")).mappings().one())
            old_observation = connection.execute(
                select(m.source_quality_observations).where(
                    m.source_quality_observations.c.company_source_id == source_id,
                    m.source_quality_observations.c.succeeded.is_(True),
                ).order_by(m.source_quality_observations.c.observed_at.desc())
            ).mappings().first()
        self.assertIsNotNone(old_observation)
        old_observation = dict(old_observation)

        monitor = self._monitor(self.store, source_id)
        next_due = datetime.fromisoformat(monitor["next_due"].replace("Z", "+00:00"))
        changed_careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
        )
        broken_schedule = schedule_company_sources(
            self.store, at=next_due + timedelta(seconds=1))["scheduled"]
        self.assertEqual([row["source_id"] for row in broken_schedule], [source_id])
        broken_requests = []

        def broken_structured_fetch(url, _deadline):
            broken_requests.append(url)
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = changed_careers_html
            else:
                self.fail(f"broken structured refresh fetched an unadvertised URL: {url}")
            return httpx.Response(200, text=text, request=request)

        broken_result = self._run_with_fetch(
            broken_schedule[0]["operation_id"], broken_structured_fetch)
        self.assertEqual(broken_result["status"], "BLOCKED", broken_result)
        self.assertTrue(all("/jobs-v2.json" not in url for url in broken_requests))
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
        self.assertEqual(
            rediscovery_op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
        receipts = self._migration_audits(self.store, source_id)
        self.assertEqual(len(receipts), 1)
        proposal_id = receipts[0]["id"]
        proposal = receipts[0]["payload"]
        self.assertEqual(proposal["previous_provider"], "structured_html")
        self.assertEqual(proposal["validated_feed_final_url"],
                         self.primary_origin + "/jobs-v2.json")
        self.assertEqual(proposal["validated_feed_content_type"], "application/feed+json")
        self.assertEqual(proposal["proposal_version"], 1)
        self.assertEqual(proposal["proposal_state"], "PENDING")
        self.assertEqual(proposal["source_version"], source_version(original_source))
        self.assertEqual(proposal["verified_company_id"], self.primary_company)
        self.assertEqual(proposal["verified_tenant"], original_source["tenant"])
        self.assertEqual(proposal["verified_origin"], self.primary_origin)
        self.assertEqual(proposal["resolution_evidence"], ["VERIFIED_DOMAIN_MATCH"])
        self.assertIs(proposal["verified_domain_match"], True)
        self.assertEqual(proposal["identity_authorization"], "VERIFIED_DOMAIN_MATCH")
        feed_bytes = (
            b'{"version":"https://jsonfeed.org/version/1.1","items":['
            b'{"id":"v2-role","title":"Replacement Engineer",'
            b'"url":"https://monitored.example/jobs/v2-role",'
            b'"content_text":"Python services"}]}'
        )
        self.assertEqual(proposal["validated_feed_sha256"], hashlib.sha256(feed_bytes).hexdigest())
        self._approve_migration_from_cli(
            source_id, proposal_id, proposal, rediscovery_id,
            original_source, old_job, old_observation)

    def test_json_to_json_rediscovery_stays_review_only_without_source_mutation(self):
        """Unsupported JSON predecessor rotations remain review-only and fail closed."""
        seeded_source_ids = [self.primary_source["id"], self.sibling_source["id"]]
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id.in_(seeded_source_ids)))
            connection.execute(delete(m.company_sources).where(
                m.company_sources.c.id.in_(seeded_source_ids)))

        record_company_domain(
            self.store, self.primary_company, "monitored.example",
            "VERIFIED_EXISTING_DOMAIN", ["verified-official-domain"],
        )
        candidate = {
            "company_name": "Monitored Employer",
            "company_website": self.primary_origin + "/",
            "reason": "USER_ADDED_COMPANY",
        }
        initial_pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<html><head><title>Monitored Employer</title></head>'
                '<body><a href="/careers">Careers</a></body></html>',
            "/careers": (
                '<link rel="alternate" type="application/feed+json" href="/jobs-v1.json">'
            ),
        }
        absent_career_paths = {
            "/sitemap.xml", "/jobs", "/careers/jobs", "/jobs/search",
            "/work-with-us", "/join-us", "/join-our-team", "/employment",
            "/opportunities",
        }
        old_feed = (
            '{"version":"https://jsonfeed.org/version/1.1","items":['
            '{"id":"json-v1-role","title":"Historical JSON Engineer",'
            '"url":"https://monitored.example/jobs/json-v1-role",'
            '"content_text":"Python services"}]}'
        )

        def initial_discovery_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.host != "monitored.example":
                self.fail(f"JSON source enrollment escaped its synthetic origin: {url}")
            if request.url.path in absent_career_paths:
                return httpx.Response(404, request=request)
            if request.url.path == "/jobs-v1.json":
                return httpx.Response(200, text=old_feed,
                    headers={"content-type": "application/feed+json"}, request=request)
            if request.url.path == "/jobs/json-v1-role":
                return httpx.Response(200, text="<html>Historical role</html>",
                    headers={"content-type": "text/html"}, request=request)
            body = initial_pages.get(request.url.path)
            if body is None:
                self.fail(f"unexpected JSON source enrollment request: {url}")
            content_type = ("text/plain" if request.url.path == "/robots.txt"
                            else "text/html; charset=utf-8")
            return httpx.Response(200, text=body, headers={"content-type": content_type},
                                  request=request)

        queued = queue_company_discovery(
            self.store, candidate, "USER_ADDED_COMPANY", profile_id="fixture", public=True)
        result = self._run_with_fetch(queued["operation_id"], initial_discovery_fetch)
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            source_rows = [dict(row) for row in connection.execute(
                select(m.company_sources).where(
                    m.company_sources.c.company_id == self.primary_company,
                )
            ).mappings()]
            self.assertEqual(connection.execute(
                select(m.company_source_monitoring)
            ).all(), [])
        self.assertEqual(len(source_rows), 1)
        source_id = source_rows[0]["id"]
        self.assertEqual(source_rows[0]["provider"], "json_feed")
        self.assertEqual(source_rows[0]["collection_strategy"], "PUBLIC_JSON")
        self.assertEqual(source_rows[0]["endpoint"], self.primary_origin + "/jobs-v1.json")

        initial_schedule = schedule_company_sources(
            self.store, at=datetime.now(timezone.utc) + timedelta(days=2))["scheduled"]
        self.assertEqual([row["source_id"] for row in initial_schedule], [source_id])

        def old_refresh_fetch(url, _deadline):
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = initial_pages["/careers"]
            elif request.url.path == "/jobs-v1.json":
                response = httpx.Response(200, text=old_feed,
                    headers={"content-type": "application/feed+json"}, request=request)
                return response
            elif request.url.path == "/jobs/json-v1-role":
                text = "<html>Historical role</html>"
            else:
                self.fail(f"unexpected request during JSON source refresh: {url}")
            return httpx.Response(200, text=text, headers={"content-type": "text/html; charset=utf-8"},
                                  request=request)

        old_refresh = self._run_with_fetch(
            initial_schedule[0]["operation_id"], old_refresh_fetch)
        self.assertEqual(old_refresh["status"], "COMPLETED", old_refresh)
        original_source = self._source(self.store, source_id)
        original_monitor = self._monitor(self.store, source_id)
        with self.store.engine.connect() as connection:
            old_job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.requisition == "json-v1-role")).mappings().one())
            old_observation = connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.company_source_id == source_id,
                m.source_quality_observations.c.succeeded.is_(True),
            ).order_by(m.source_quality_observations.c.observed_at.desc())).mappings().first()
        self.assertIsNotNone(old_observation)
        old_observation = dict(old_observation)

        changed_careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_source_monitoring).where(
                m.company_source_monitoring.c.source_id == source_id
            ).values(next_due=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()))
        broken_schedule = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual([row["source_id"] for row in broken_schedule], [source_id])
        broken_requests = []

        def changed_json_refresh_fetch(url, _deadline):
            broken_requests.append(url)
            request = httpx.Request("GET", url)
            if request.url.path == "/robots.txt":
                text = "User-agent: *\nAllow: /"
            elif request.url.path == "/careers":
                text = changed_careers_html
            else:
                self.fail(f"refresh fetched an unadvertised JSON successor: {url}")
            return httpx.Response(200, text=text, request=request)

        broken = self._run_with_fetch(
            broken_schedule[0]["operation_id"], changed_json_refresh_fetch)
        self.assertEqual(broken["status"], "BLOCKED", broken)
        self.assertTrue(all("/jobs-v2.json" not in url for url in broken_requests))
        monitor = self._monitor(self.store, source_id)
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        self.assertEqual(monitor["source_snapshot"], original_monitor["source_snapshot"])
        self.assertEqual(monitor["revision"], original_monitor["revision"])
        rediscovery_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(rediscovery_id)

        rediscovery = self._run_with_fetch(
            rediscovery_id, self._v2_rediscovery_fetch(changed_careers_html))
        self.assertEqual(rediscovery["status"], "BLOCKED", rediscovery)
        operation = self._operation(self.store, rediscovery_id)
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
        receipt = self._migration_audits(self.store, source_id)
        self.assertEqual(len(receipt), 1)
        proposal_id, payload = receipt[0]["id"], receipt[0]["payload"]
        self.assertEqual(payload["previous_provider"], "json_feed")
        self.assertEqual(payload["provider"], "json_feed")
        self.assertEqual(payload["endpoint"], self.primary_origin + "/jobs-v2.json")
        self.assertNotIn("consent_ready", payload)
        self.assertNotIn("proposal_state", payload)
        self.assertEqual(self._source(self.store, source_id), original_source)

        list_out, list_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            list_rc = migration_cli_main(
                ["list", "--limit", "10"], output=list_out, errors=list_err)
        self.assertEqual(list_rc, 0, list_err.getvalue())
        self.assertEqual(json.loads(list_out.getvalue())["proposals"], [])
        typed_prompts = []
        approve_out, approve_err = StringIO(), StringIO()
        with patch.dict(os.environ, self.env):
            approve_rc = migration_cli_main([
                "approve", "--source-id", source_id,
                "--source-version", source_version(original_source),
                "--proposal-id", proposal_id,
                "--proposal-sha256", "0" * 64,
                "--monitoring-revision", str(monitor["revision"]),
                "--operation-id", rediscovery_id,
                "--operation-attempt", str(operation["attempt_count"]),
            ], input_fn=lambda prompt: typed_prompts.append(prompt) or f"approve {proposal_id}",
                output=approve_out, errors=approve_err)
        self.assertEqual(approve_rc, 2)
        self.assertIn("MIGRATION_PROPOSAL_NOT_APPROVABLE", approve_err.getvalue())
        self.assertEqual(typed_prompts, [])

        self.store.engine.dispose()
        self.store = Store(self.url)
        self.assertEqual(self._source(self.store, source_id), original_source)
        final_monitor = self._monitor(self.store, source_id)
        self.assertEqual(final_monitor["status"], "REDISCOVERY_REQUIRED")
        for key in ("poll_interval", "request_timeout", "rate_limit", "concurrency",
                    "jitter_seconds", "source_snapshot", "revision"):
            self.assertEqual(final_monitor[key], original_monitor[key])
        with self.store.engine.connect() as connection:
            self.assertEqual(dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == old_job["id"])).mappings().one()), old_job)
            self.assertEqual(dict(connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.id == old_observation["id"]
            )).mappings().one()), old_observation)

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

    def test_rediscovery_with_new_endpoint_blocks_at_migration_review_and_retains_state(self):
        careers_html = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">'
        )
        rediscovery_id = self._break_primary_and_run_sibling(careers_html)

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
            return httpx.Response(200, text=text, request=request)

        rediscovery_result = self._run_with_fetch(rediscovery_id, rediscovery_fetch)
        self.assertEqual(rediscovery_result["status"], "BLOCKED", rediscovery_result)

        # Even with valid identity-checked /jobs-v2.json evidence, preserve_source_id
        # refuses silent replacement and blocks at COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED.
        rediscovery_op = self._operation(self.store, rediscovery_id)
        self.assertEqual(rediscovery_op["state"], "BLOCKED")
        self.assertEqual(rediscovery_op["error"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")

        audits = self._migration_audits(self.store, self.primary_source["id"])
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["payload"]["endpoint"], self.primary_origin + "/jobs-v2.json")

        # Subsequent scheduling cannot monitor the new endpoint because the source is unchanged
        # and monitoring remains in REDISCOVERY_REQUIRED.
        rescheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(rescheduled, [])

        self.store.engine.dispose()
        self.store = Store(self.url)
        primary_after = self._source(self.store, self.primary_source["id"])
        self.assertEqual({key: primary_after[key] for key in self.source_snapshot}, self.source_snapshot)
        self.assertEqual(self._monitor(self.store, self.primary_source["id"])["status"],
                         "REDISCOVERY_REQUIRED")
        self.assertEqual(self._monitor(self.store, self.sibling_source["id"])["status"], "HEALTHY")
        with self.store.engine.connect() as connection:
            jobs = [dict(row) for row in connection.execute(select(m.jobs)).mappings()]
        self.assertEqual([job["requisition"] for job in jobs], ["sibling-role"])
