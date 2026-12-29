"""Re-enrollment and stale-authority idempotency for KNOWN_SOURCE_BROKEN rediscovery (#57).

Disjoint pure SQLite fixture. Synthetic company data, a temporary database and
mocked local transports only: no child processes, no PostgreSQL, no live
network, no scheduler process and no provider launch. These cases complement
the baseline clean-process and abrupt-exit #57 witnesses by proving that a
completed or retried rediscovery reuses the exact enrolled employer source and
that stale source authority refuses before egress without re-enrolling,
re-enabling or duplicating durable enrollment/source rows.
"""
import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import insert, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse
from services.company_discovery.triggers import queue_company_discovery
from tests.integration.test_spine import PROFILE
from workers.operations import claim, recover_expired
from workers.tasks import execute_operation


REASON = "KNOWN_SOURCE_BROKEN"


class SourceRediscoveryReenrollmentAuthority57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-rediscovery-reenroll-57-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'reenroll.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "canonical-employer", "name": "Example Systems", "domain": "",
            })
        record_company_domain(
            self.store, "canonical-employer", "employer.example",
            "FIRST_PARTY_JOB_LINK", ["verified original posting"],
        )
        save_search_profile(self.store, {
            "id": "all-sources", "profile_id": "fixture",
            "name": "All employers", "enabled": True, "source_ids": [],
        })
        self.env = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
        }
        self.candidate = {
            "company_name": "Example Systems",
            "company_website": "https://employer.example/",
        }
        self.markup = (
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=example">'
            '</script>'
        )
        self.jobs = [{
            "id": 101, "title": "Python Engineer",
            "content": "<p>Python remote role</p>",
            "location": {"name": "Remote"},
            "absolute_url": "https://job-boards.greenhouse.io/example/jobs/101",
        }]
        self._enroll_bound_source()

    def _page(self, client, url, deadline):
        pages = {
            "/robots.txt": "User-agent: *\nAllow: /",
            "/": '<a rel="careers" href="/careers">Careers</a>',
            "/careers": self.markup,
        }
        request = httpx.Request("GET", url)
        if request.url.path not in pages:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=pages[request.url.path], request=request)

    def _board(self, adapter, suffix, params=None):
        return {"name": "Provider display name"} if not suffix else {"jobs": self.jobs}

    def _enroll_bound_source(self):
        queued = queue_company_discovery(
            self.store, self.candidate, "USER_ADDED_COMPANY",
            profile_id="fixture", public=True,
        )
        self.assertEqual(queued["status"], "QUEUED", queued)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params)):
            result = execute_operation(queued["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.begin() as connection:
            self.bound = dict(connection.execute(select(m.company_sources)).mappings().one())
            self.collector = dict(connection.execute(select(m.job_sources)).mappings().one())
            # Settle incidental follow-up work created by initial enrollment so
            # each case executes only the rediscovery operation under test.
            connection.execute(update(m.operations).where(
                m.operations.c.state.in_(("QUEUED", "RUNNING")),
            ).values(state="CANCELLED", cancel_requested=True))
        self.assertTrue(self.bound["discovered_automatically"])
        self.assertEqual(self.bound["collector_source_id"], self.collector["id"])

    def _fail(self, failure_code, *, profile_id="fixture", times=1):
        for _ in range(times):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == self.collector["id"],
                ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
            with patch.object(Greenhouse, "_get", side_effect=SourceError(failure_code)):
                with self.assertRaises(Exception):
                    collect_source(self.store, self.collector["id"], profile_id)

    def _operations(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER",
                m.operations.c.params["trigger_reason"].as_string() == REASON,
            )).mappings()]

    def _operation_row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def _audits(self, action):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == action)).mappings()]

    def _table_rows(self, table, order_column):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(table).order_by(order_column)
            ).mappings()]

    def _enrollment_rows(self):
        return {
            "companies": self._table_rows(m.companies, m.companies.c.id),
            "company_sources": self._table_rows(m.company_sources, m.company_sources.c.id),
            "company_ats_tenants": self._table_rows(
                m.company_ats_tenants, m.company_ats_tenants.c.id,
            ),
            "job_sources": self._table_rows(m.job_sources, m.job_sources.c.id),
            "company_domains": self._table_rows(m.company_domains, m.company_domains.c.id),
        }

    def _enrollment_audit_counts(self):
        return {
            "COMPANY_SOURCE_DISCOVERED": len(self._audits("COMPANY_SOURCE_DISCOVERED")),
            "COMPANY_SOURCE_ENROLLED": len(self._audits("COMPANY_SOURCE_ENROLLED")),
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED": len(self._audits(
                "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")),
            "LEASE_RECOVERY": len(self._audits("LEASE_RECOVERY")),
        }

    def _counts(self):
        from sqlalchemy import func
        tables = {
            "companies": m.companies,
            "company_sources": m.company_sources,
            "job_sources": m.job_sources,
            "company_ats_tenants": m.company_ats_tenants,
            "postings": m.postings,
            "jobs": m.jobs,
            "routes": m.routes,
            "company_domains": m.company_domains,
        }
        with self.store.engine.connect() as connection:
            return {
                name: connection.execute(
                    select(func.count()).select_from(table)
                ).scalar_one()
                for name, table in tables.items()
            }

    def _execute(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params)):
            return execute_operation(operation_id)

    def _fail_after_enrollment(self, operation_id):
        import services.discovery.sources.collect as collect_module

        def fail_after_enrollment(*_args, **_kwargs):
            raise SourceError("SOURCE_HTTP_503")

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
        ), patch.object(collect_module, "collect_source", side_effect=fail_after_enrollment):
            first = execute_operation(operation_id)
        self.assertEqual(first["status"], "QUEUED", first)

    def _rediscovery_receipt(self, operation_id):
        with self.store.engine.connect() as connection:
            receipts = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).mappings().all()
        self.assertEqual(len(receipts), 1, receipts)
        return dict(receipts[0])

    def _assert_stale_refusal(self, mutate, expected_error="DISCOVERY_AUTHORIZATION_CHANGED"):
        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        self.assertEqual(operation["state"], "QUEUED", operation)
        mutate()
        enrollment_before = self._enrollment_rows()
        audits_before = self._enrollment_audit_counts()
        counts_before = self._counts()
        operations_before = len(self._operations())
        with patch.dict(os.environ, self.env), patch(
                "workers.tasks.PublicCompanyClient",
                side_effect=AssertionError("stale authority created a client"),
        ) as client_class, patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("stale authority attempted egress"),
        ) as request_once, patch.object(
                Greenhouse, "_get",
                side_effect=AssertionError("stale authority contacted provider"),
        ) as provider_get:
            result = execute_operation(operation["id"])
        client_class.assert_not_called()
        request_once.assert_not_called()
        provider_get.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], expected_error, result)
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        self.assertEqual(self._counts(), counts_before)
        self.assertEqual(len(self._operations()), operations_before)
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], expected_error)
        # Replaying the blocked stale operation cannot trigger enrollment either.
        with patch.dict(os.environ, self.env), patch(
                "workers.tasks.PublicCompanyClient",
                side_effect=AssertionError("stale replay created a client"),
        ):
            replay = execute_operation(operation["id"])
        self.assertIn(replay["status"], ("ALREADY_CLAIMED_OR_CAPACITY", "BLOCKED"))
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)

    def test_rediscovery_reenrolls_same_source_once_and_replay_is_inert(self):
        before_rows = self._enrollment_rows()
        before_audits = self._enrollment_audit_counts()
        before_counts = self._counts()
        before_ops = len(self._operations())

        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 1, operations)
        operation = operations[0]
        self.assertEqual(operation["params"]["source_broken_id"], self.bound["id"])
        self.assertEqual(operation["params"]["source_broken_collector_id"], self.collector["id"])

        result = self._execute(operation["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        completed = self._operation_row(operation["id"])
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertEqual(completed["attempt_count"], 1)
        self.assertIsNone(completed["error"])

        rows = self._enrollment_rows()
        self.assertEqual(len(rows["company_sources"]), 1)
        self.assertEqual(len(rows["company_ats_tenants"]), 1)
        self.assertEqual(len(rows["job_sources"]), 1)
        source = rows["company_sources"][0]
        for field in (
            "id", "company_id", "provider", "tenant", "endpoint", "career_url",
            "collector_source_id", "ats_tenant_id", "origin", "priority",
        ):
            self.assertEqual(source[field], self.bound[field], field)
        self.assertTrue(source["enabled"])
        self.assertTrue(source["discovered_automatically"])
        self.assertEqual(rows["company_ats_tenants"][0]["id"],
                         before_rows["company_ats_tenants"][0]["id"])
        collector = rows["job_sources"][0]
        self.assertEqual(collector["id"], self.collector["id"])
        self.assertEqual(collector["provider"], self.collector["provider"])
        self.assertEqual(collector["tenant"], self.collector["tenant"])
        self.assertEqual(collector["health_status"], "HEALTHY")
        self.assertEqual(collector["consecutive_failures"], 0)
        self.assertIsNone(collector["last_error"])
        self.assertIsNone(collector["last_failure_kind"])
        self.assertIsNone(collector["backoff_until"])

        counts = self._counts()
        for table in ("companies", "company_sources", "job_sources",
                      "company_ats_tenants", "jobs", "company_domains"):
            self.assertEqual(counts[table], before_counts[table], table)
        audits = self._enrollment_audit_counts()
        self.assertEqual(audits["COMPANY_SOURCE_DISCOVERED"],
                         before_audits["COMPANY_SOURCE_DISCOVERED"] + 1)
        self.assertEqual(audits["COMPANY_SOURCE_ENROLLED"],
                         before_audits["COMPANY_SOURCE_ENROLLED"])
        self.assertEqual(audits["COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"], 1)
        self.assertEqual(len(self._operations()), before_ops + 1)
        enrollment_audit = self._audits("COMPANY_SOURCE_DISCOVERED")[-1]
        self.assertEqual(enrollment_audit["payload"]["company_source_id"], self.bound["id"])
        self.assertEqual(enrollment_audit["payload"]["provider"], self.bound["provider"])
        self.assertEqual(enrollment_audit["payload"]["tenant"], self.bound["tenant"])
        for field, value in (
            ("discovery_authorization", REASON),
            ("discovery_operation_id", operation["id"]),
            ("source_broken_id", self.bound["id"]),
            ("source_broken_collector_id", self.collector["id"]),
        ):
            self.assertEqual(enrollment_audit["payload"].get(field), value, field)

        # Terminal replay is refused before any egress or re-enrollment work.
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("terminal replay attempted egress"),
        ), patch.object(
                Greenhouse, "_get",
                side_effect=AssertionError("terminal replay contacted provider"),
        ):
            replay = execute_operation(operation["id"])
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay)
        self.assertEqual(self._enrollment_rows(), rows)
        self.assertEqual(self._enrollment_audit_counts(), audits)
        self.assertEqual(self._counts(), counts)

    def test_later_failure_episode_reuses_same_source_without_duplicate_enrollment(self):
        original_tenant_id = self._enrollment_rows()["company_ats_tenants"][0]["id"]
        self._fail("SOURCE_HTTP_404")
        first = self._operations()[0]
        result = self._execute(first["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        source_count = self._counts()["company_sources"]
        tenant_count = self._counts()["company_ats_tenants"]
        collector_count = self._counts()["job_sources"]
        audits_after_first = self._enrollment_audit_counts()["COMPANY_SOURCE_DISCOVERED"]

        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 2, operations)
        second = next(row for row in operations if row["id"] != first["id"])
        self.assertEqual(second["params"]["source_broken_id"], self.bound["id"])
        self.assertEqual(second["params"]["source_broken_collector_id"], self.collector["id"])
        result = self._execute(second["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        rows = self._enrollment_rows()
        self.assertEqual(len(rows["company_sources"]), source_count)
        self.assertEqual(len(rows["company_ats_tenants"]), tenant_count)
        self.assertEqual(len(rows["job_sources"]), collector_count)
        self.assertEqual(rows["company_sources"][0]["id"], self.bound["id"])
        self.assertEqual(rows["company_ats_tenants"][0]["id"], original_tenant_id)
        self.assertEqual(self._enrollment_audit_counts()["COMPANY_SOURCE_DISCOVERED"],
                         audits_after_first + 1)

    def test_revoked_domain_authority_blocks_rediscovery_before_egress_without_reenrollment(self):
        def mutate():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).where(
                    m.company_domains.c.company_id == "canonical-employer",
                ).values(verified=False))
        self._assert_stale_refusal(mutate)

    def test_disabled_source_blocks_rediscovery_before_egress_without_reenrollment(self):
        def mutate():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_sources).where(
                    m.company_sources.c.id == self.bound["id"],
                ).values(enabled=False))
        self._assert_stale_refusal(mutate)
        source = self._enrollment_rows()["company_sources"][0]
        self.assertFalse(source["enabled"])

    def test_disabled_collector_blocks_rediscovery_before_egress_without_reenrollment(self):
        def mutate():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == self.collector["id"],
                ).values(enabled=False))
        self._assert_stale_refusal(mutate)
        collector = self._enrollment_rows()["job_sources"][0]
        self.assertFalse(collector["enabled"])

    def test_stale_failure_classification_blocks_rediscovery_before_egress(self):
        def mutate():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == self.collector["id"],
                ).values(
                    health_status="FAILED",
                    consecutive_failures=3,
                    last_error="NETWORK_ERROR",
                    last_failure_kind="RETRYABLE",
                ))
        self._assert_stale_refusal(mutate)
        collector = self._enrollment_rows()["job_sources"][0]
        self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
        self.assertEqual(collector["last_error"], "NETWORK_ERROR")

    def test_changed_profile_authority_blocks_rediscovery_before_egress(self):
        def mutate():
            changed = copy.deepcopy(PROFILE)
            changed["name"] = "Changed Profile"
            self.store.save_profile(changed)
        self._assert_stale_refusal(mutate)

    def test_changed_collector_binding_blocks_rediscovery_before_egress(self):
        def mutate():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == self.collector["id"],
                ).values(tenant="foreign-tenant"))
        self._assert_stale_refusal(mutate)
        collector = self._enrollment_rows()["job_sources"][0]
        self.assertEqual(collector["tenant"], "foreign-tenant")

    def test_changed_ats_identity_during_rediscovery_blocks_without_second_source(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        enrollment_before = self._enrollment_rows()
        audits_before = self._enrollment_audit_counts()
        counts_before = self._counts()
        # The rediscovery page now advertises a different Greenhouse tenant.
        self.markup = (
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=other">'
            '</script>'
        )
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
        ):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._counts(), counts_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(len(self._operations()), 1)

    def test_reclaimed_expired_lease_with_stale_authority_blocks_without_reenrollment(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        claimed = claim(self.store, operation["id"])
        self.assertIsNotNone(claimed)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation["id"],
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        self.assertEqual(recover_expired(self.store), 0)
        recovered = self._operation_row(operation["id"])
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["retry_count"], 1)
        self.assertIsNone(recovered["lease_expires_at"])

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_domains).where(
                m.company_domains.c.company_id == "canonical-employer",
            ).values(verified=False))
        enrollment_before = self._enrollment_rows()
        counts_before = self._counts()
        audits_before = self._enrollment_audit_counts()
        self.assertEqual(audits_before["LEASE_RECOVERY"], 1)
        self.assertEqual(audits_before["COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"], 1)
        with patch.dict(os.environ, self.env), patch(
                "workers.tasks.PublicCompanyClient",
                side_effect=AssertionError("reclaimed stale authority created a client"),
        ) as client_class, patch.object(
                Greenhouse, "_get",
                side_effect=AssertionError("reclaimed stale authority contacted provider"),
        ):
            result = execute_operation(operation["id"])
        client_class.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["attempt_count"], 2)
        self.assertEqual(blocked["retry_count"], 1)
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._counts(), counts_before)
        audits_after = self._enrollment_audit_counts()
        self.assertEqual(audits_after["COMPANY_SOURCE_DISCOVERED"],
                         audits_before["COMPANY_SOURCE_DISCOVERED"])
        self.assertEqual(audits_after["LEASE_RECOVERY"], 1)
        self.assertEqual(audits_after["COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"], 1)
        self.assertEqual(len(self._operations()), 1)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("blocked replay attempted egress"),
        ):
            replay = execute_operation(operation["id"])
        self.assertIn(replay["status"], ("ALREADY_CLAIMED_OR_CAPACITY", "BLOCKED"))
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_after)

    def test_retry_after_failed_collection_keeps_one_source_and_one_rediscovery_receipt(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        before_rows = self._enrollment_rows()
        before_audits = self._enrollment_audit_counts()
        # First attempt completes enrollment then fails retryably before finalization.
        import services.discovery.sources.collect as collect_module
        real_collect = collect_module.collect_source

        def fail_after_enrollment(*_args, **_kwargs):
            raise SourceError("SOURCE_HTTP_503")

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
        ), patch.object(collect_module, "collect_source", side_effect=fail_after_enrollment):
            first = execute_operation(operation["id"])
        self.assertEqual(first["status"], "QUEUED", first)
        queued = self._operation_row(operation["id"])
        self.assertEqual(queued["state"], "QUEUED")
        self.assertEqual(queued["retry_count"], 1)
        self.assertEqual(queued["error"], "SOURCE_HTTP_503")
        rows_after_first = self._enrollment_rows()
        self.assertEqual(len(rows_after_first["company_sources"]), 1)
        self.assertEqual(rows_after_first["company_sources"][0]["id"], self.bound["id"])
        self.assertEqual(len(rows_after_first["company_ats_tenants"]), 1)
        self.assertEqual(len(rows_after_first["job_sources"]), 1)
        audits_after_first = self._enrollment_audit_counts()
        self.assertEqual(audits_after_first["COMPANY_SOURCE_DISCOVERED"],
                         before_audits["COMPANY_SOURCE_DISCOVERED"] + 1)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation["id"],
            ).values(next_attempt_at="2000-01-01T00:00:00+00:00"))
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params),
        ), patch.object(collect_module, "collect_source", real_collect):
            second = execute_operation(operation["id"])
        self.assertEqual(second["status"], "COMPLETED", second)
        rows_after_second = self._enrollment_rows()
        self.assertEqual(len(rows_after_second["company_sources"]), 1)
        self.assertEqual(rows_after_second["company_sources"][0]["id"], self.bound["id"])
        self.assertEqual(len(rows_after_second["company_ats_tenants"]), 1)
        self.assertEqual(len(rows_after_second["job_sources"]), 1)
        audits_after_second = self._enrollment_audit_counts()
        # One recovery episode must leave one enrollment receipt even across attempts.
        self.assertEqual(audits_after_second["COMPANY_SOURCE_DISCOVERED"],
                         before_audits["COMPANY_SOURCE_DISCOVERED"] + 1)
        self.assertEqual(audits_after_second["COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"], 1)

    def _assert_changed_receipt_blocks_retry(self, field, value):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        self._fail_after_enrollment(operation["id"])
        original = self._rediscovery_receipt(operation["id"])
        self.assertEqual(original["payload"]["discovery_operation_id"], operation["id"])
        tampered = copy.deepcopy(original["payload"])
        tampered[field] = value
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.id == original["id"],
            ).values(payload=tampered))
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation["id"],
            ).values(next_attempt_at="2000-01-01T00:00:00+00:00"))

        rows_before = self._enrollment_rows()
        counts_before = self._counts()
        audits_before = self._enrollment_audit_counts()
        provider_calls = []

        def provider_get(adapter, suffix, params=None):
            provider_calls.append(suffix)
            return self._board(adapter, suffix, params)

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(Greenhouse, "_get", provider_get):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")
        self.assertEqual(provider_calls, [])
        self.assertEqual(self._enrollment_rows(), rows_before)
        self.assertEqual(self._counts(), counts_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_ENROLLMENT_RECEIPT_CHANGED")

    def test_changed_persisted_rediscovery_receipt_blocks_retry_without_second_receipt(self):
        self._assert_changed_receipt_blocks_retry("source_broken_id", "foreign-source")

    def test_changed_persisted_rediscovery_authorization_blocks_retry_without_second_receipt(self):
        self._assert_changed_receipt_blocks_retry(
            "discovery_authorization", "VERIFIED_DOMAIN",
        )

    def test_changed_receipt_operation_id_cannot_hide_the_receipt_on_retry(self):
        self._assert_changed_receipt_blocks_retry("discovery_operation_id", "foreign-operation")

    def test_legacy_queued_operation_uses_its_original_source_after_upgrade(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        queued = self._audits("COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")[0]
        legacy_payload = {key: value for key, value in queued["payload"].items()
                          if key != "binding_fingerprint"}
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(m.audit.c.id == queued["id"]).values(
                id="legacy-random-audit-id", payload=legacy_payload))
        result = self._execute(operation["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        receipt = self._rediscovery_receipt(operation["id"])
        self.assertEqual(receipt["payload"]["company_source_id"], self.bound["id"])

    def test_persisted_authority_drift_with_unchanged_fingerprint_blocks_enrollment(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        enrollment_before = self._enrollment_rows()
        audits_before = self._enrollment_audit_counts()
        mutated = False

        def change_persisted_authority(client, url, deadline):
            nonlocal mutated
            if not mutated:
                mutated = True
                params = {**operation["params"], "fetch_mode": "FIXTURE"}
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation["id"]).values(params=params))
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once", change_persisted_authority), patch.object(
                Greenhouse, "_get", side_effect=AssertionError("drift reached ATS inventory")) as board:
            result = execute_operation(operation["id"])
        board.assert_not_called()
        self.assertTrue(mutated)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._operation_row(operation["id"])["params"]["source_broken_fingerprint"],
                         operation["params"]["source_broken_fingerprint"])
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)

    def _assert_alternate_source_requires_review(self, markup, expected_provider):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        enrollment_before = self._enrollment_rows()
        audits_before = self._enrollment_audit_counts()
        counts_before = self._counts()
        self.markup = markup
        seen = []

        def alternate_page(client, url, deadline):
            request = httpx.Request("GET", url)
            self.assertEqual(request.url.host, "employer.example")
            seen.append(request.url.path)
            if request.url.path == "/jobs.xml":
                return httpx.Response(200, request=request, headers={"content-type": "application/rss+xml"},
                    text=("<rss version='2.0'><channel><title>Jobs</title><item>"
                          "<guid>new-role</guid><title>Engineer</title>"
                          "<link>https://employer.example/jobs/new-role</link>"
                          "</item></channel></rss>"))
            response = self._page(client, url, deadline)
            if request.url.path != "/robots.txt":
                response.headers["content-type"] = "text/html"
            return response

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once", alternate_page), patch.object(
                Greenhouse, "_get", side_effect=AssertionError("alternate source reached ATS")) as board:
            result = execute_operation(operation["id"])
        board.assert_not_called()
        self.assertIn("/careers", seen)
        self.assertEqual("/jobs.xml" in seen, expected_provider == "rss")
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "COMPANY_SOURCE_MIGRATION_REVIEW_REQUIRED")
        proposal = self._audits("COMPANY_SOURCE_MIGRATION_REVIEW")
        self.assertEqual(len(proposal), 1)
        self.assertEqual(proposal[0]["entity_id"], self.bound["id"])
        self.assertEqual(proposal[0]["payload"]["provider"], expected_provider)
        self.assertEqual(self._enrollment_rows(), enrollment_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        self.assertEqual(self._counts(), counts_before)

    def test_advertised_feed_needs_review_before_it_can_replace_the_bound_source(self):
        self._assert_alternate_source_requires_review(
            '<link rel="alternate" type="application/rss+xml" href="/jobs.xml">', "rss")

    def test_structured_html_needs_review_before_it_can_replace_the_bound_source(self):
        posting = {
            "@context": "https://schema.org", "@type": "JobPosting",
            "identifier": {"@type": "PropertyValue", "value": "alternate-role"},
            "title": "Python Engineer", "url": "https://employer.example/roles/alternate-role",
            "potentialAction": {"@type": "ApplyAction", "target": "https://employer.example/apply/alternate-role"},
            "hiringOrganization": {"@type": "Organization", "name": "Example Systems",
                                   "url": "https://employer.example/"},
        }
        self._assert_alternate_source_requires_review(
            '<script type="application/ld+json">' + json.dumps(posting) + '</script>', "structured_html")

    def test_extra_running_rediscovery_operation_blocks_without_reenrollment(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        rows_before = self._enrollment_rows()
        counts_before = self._counts()
        audits_before = self._enrollment_audit_counts()
        provider_calls = []
        duplicate_inserted = False

        def provider_get(adapter, suffix, params=None):
            provider_calls.append(suffix)
            return self._board(adapter, suffix, params)

        def page_with_extra_running(client, url, deadline):
            nonlocal duplicate_inserted
            if not duplicate_inserted:
                duplicate_inserted = True
                duplicate = self._operation_row(operation["id"])
                duplicate.update({
                    "id": "duplicate-running-source-57",
                    "state": "RUNNING",
                    "error": None,
                    "attempt_count": 1,
                    "lease_expires_at": None,
                    "completed_at": None,
                })
                with self.store.engine.begin() as connection:
                    connection.execute(insert(m.operations).values(**duplicate))
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once", page_with_extra_running,
        ), patch.object(Greenhouse, "_get", provider_get):
            result = execute_operation(operation["id"])
        self.assertEqual(provider_calls, [])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._enrollment_rows(), rows_before)
        self.assertEqual(self._counts(), counts_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(len(self._operations()), 2)

    def test_changed_running_operation_marker_cannot_bind_receipt_to_other_operation(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        other_id = "sole-running-other-source-57"
        rows_before = self._enrollment_rows()
        counts_before = self._counts()
        audits_before = self._enrollment_audit_counts()
        provider_calls = []
        mutated = False

        def provider_get(adapter, suffix, params=None):
            provider_calls.append(suffix)
            return self._board(adapter, suffix, params)

        def page_with_changed_marker_and_other_running(client, url, deadline):
            nonlocal mutated
            if not mutated:
                mutated = True
                current = self._operation_row(operation["id"])
                other = dict(current)
                other.update({
                    "id": other_id,
                    "state": "RUNNING",
                    "error": None,
                    "attempt_count": 1,
                    "completed_at": None,
                })
                changed_params = copy.deepcopy(current["params"])
                changed_params["source_broken_id"] = "foreign-source-marker"
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation["id"],
                    ).values(params=changed_params))
                    connection.execute(insert(m.operations).values(**other))
            return self._page(client, url, deadline)

        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                page_with_changed_marker_and_other_running,
        ), patch.object(Greenhouse, "_get", provider_get):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(self._enrollment_rows(), rows_before)
        self.assertEqual(self._counts(), counts_before)
        self.assertEqual(self._enrollment_audit_counts(), audits_before)
        self.assertEqual(provider_calls, [])
        blocked = self._operation_row(operation["id"])
        self.assertEqual(blocked["state"], "BLOCKED")
        self.assertEqual(blocked["error"], "DISCOVERY_AUTHORIZATION_CHANGED")
        self.assertEqual(len(self._operations()), 2)
        self.assertTrue(all(
            row["payload"].get("discovery_operation_id") != other_id
            for row in self._audits("COMPANY_SOURCE_DISCOVERED")
        ))


if __name__ == "__main__":
    unittest.main()
