"""MJ-REQ-056 KNOWN_SOURCE_BROKEN for configured first-party ATS collectors.

Synthetic fixtures and mocked transports only; no live network request occurs.
"""
import copy
import os
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.company_discovery.source_failure import (
    SourceBrokenAuthorizationError,
    authorize_source_broken_rediscovery,
    queue_broken_source_rediscovery,
    validate_source_broken_dispatch,
)
from services.company_discovery.triggers import queue_company_discovery
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.greenhouse import Greenhouse
from services.discovery.sources.lever import Lever, endpoint as lever_endpoint
from services.discovery.sources.recruitee import Recruitee, endpoint as recruitee_endpoint
from services.discovery.sources.smartrecruiters import (
    SmartRecruiters,
    endpoint as smartrecruiters_endpoint,
)
from services.discovery.sources.workable import Workable, endpoint as workable_endpoint
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.operations import claim, recover_expired
from workers.tasks import execute_operation


REASON = "KNOWN_SOURCE_BROKEN"


class FirstPartySourceFailure57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-source-failure-57-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'failure.db').as_posix()}")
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
            # each test executes only the trigger operation it is testing.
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

    def _fail_httpx(self, *, collector_id=None, adapter=None, times=1):
        collector_id = collector_id or self.collector["id"]
        adapter = adapter or Greenhouse
        for _ in range(times):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(
                    m.job_sources.c.id == collector_id,
                ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
            with patch.object(
                    adapter, "_get",
                    side_effect=httpx.ConnectError("provider-token=PRIVATE-CAUSE")):
                with self.assertRaises(Exception) as raised:
                    collect_source(self.store, collector_id, "fixture")
            self.assertNotIn("PRIVATE-CAUSE", repr(raised.exception))

    def _operations(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER",
                m.operations.c.params["trigger_reason"].as_string() == REASON,
            )).mappings()]

    def _collector(self):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == self.collector["id"])).mappings().one())

    def _audits(self, action):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == action)).mappings()]

    def test_structural_failure_queues_one_bounded_rediscovery_operation(self):
        self._fail("SOURCE_HTTP_404")
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        params = operation["params"]
        self.assertEqual(operation["entity_id"], "canonical-employer")
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(params["trigger_reason"], REASON)
        self.assertEqual(params["fetch_mode"], "PUBLIC_HTTPS")
        self.assertEqual(params["profile_id"], "fixture")
        self.assertEqual(params["profile_version"], self.store.profile("fixture")["version"])
        self.assertEqual(params["source_broken_id"], self.bound["id"])
        self.assertEqual(params["source_broken_collector_id"], self.collector["id"])
        self.assertEqual(params["source_broken_failure_kind"], "STRUCTURAL")
        self.assertEqual(params["candidate"], {
            "company_name": "Example Systems",
            "company_website": self.bound["career_url"],
            "application_url": self.bound["public_api_url"] or self.bound["endpoint"],
            "ats_provider": "greenhouse",
            "ats_tenant": "example",
            "trigger_evidence": [REASON],
        })
        self.assertEqual(params["resolution"], {
            "company_id": "canonical-employer",
            "confidence": 0.99,
            "evidence": ["VERIFIED_DOMAIN_MATCH"],
        })
        for forbidden in (
            "discovery_request_id", "monitoring_source_id", "monitoring_revision",
            "verified_route_intent_id", "verified_route_intent_fingerprint",
        ):
            self.assertNotIn(forbidden, params)
        self.assertEqual(self._collector()["last_failure_kind"], "STRUCTURAL")
        audits = self._audits("COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["entity_id"], self.bound["id"])
        self.assertEqual(audits[0]["payload"], {
            "company_source_id": self.bound["id"],
            "company_id": "canonical-employer",
            "collector_source_id": self.collector["id"],
            "provider": "greenhouse",
            "profile_id": "fixture",
            "profile_version": params["profile_version"],
            "operation_id": operation["id"],
            "failure_kind": "STRUCTURAL",
            "error_code": None,
            "consecutive_failures": 1,
            "last_success": self.bound["last_success"],
            "binding_fingerprint": params["source_broken_fingerprint"],
        })
        # The exact queued operation passes read-only revalidation.
        authorize_source_broken_rediscovery(self.store, operation)
        with self.store.engine.connect() as connection:
            validate_source_broken_dispatch(connection, self.store, operation)
        # Replaying the same failure episode never creates or rewrites a second op.
        self._fail("SOURCE_HTTP_404")
        self.assertEqual([row["id"] for row in self._operations()], [operation["id"]])

    def test_retryable_failures_queue_only_at_the_third_consecutive_failure(self):
        self._fail("SOURCE_HTTP_503", times=2)
        self.assertEqual(self._operations(), [])
        self._fail("SOURCE_HTTP_503")
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        self.assertEqual(
            operations[0]["params"]["source_broken_failure_kind"], "RETRYABLE")
        collector = self._collector()
        self.assertEqual(collector["consecutive_failures"], 3)
        self.assertEqual(collector["health_status"], "FAILED")
        authorize_source_broken_rediscovery(self.store, operations[0])
        self._fail("SOURCE_HTTP_503")
        self.assertEqual(len(self._operations()), 1)

    def test_raw_httpx_retryable_failures_queue_and_complete_rediscovery(self):
        self._fail_httpx(times=2)
        self.assertEqual(self._operations(), [])
        collector = self._collector()
        self.assertEqual(collector["consecutive_failures"], 2)
        self.assertEqual(collector["health_status"], "FAILED")
        self.assertEqual(collector["last_error"], "NETWORK_ERROR")
        self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
        self._fail_httpx()
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(
            operation["params"]["source_broken_failure_kind"], "RETRYABLE")
        collector = self._collector()
        self.assertEqual(collector["consecutive_failures"], 3)
        self.assertEqual(collector["health_status"], "FAILED")
        self.assertEqual(collector["last_error"], "NETWORK_ERROR")
        self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
        authorize_source_broken_rediscovery(self.store, operation)
        result = self._execute(operation["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        after = self._collector()
        self.assertEqual(after["health_status"], "HEALTHY")
        self.assertEqual(after["consecutive_failures"], 0)
        self.assertIsNone(after["last_error"])
        self.assertIsNone(after["last_failure_kind"])
        self.assertIsNone(after["backoff_until"])

    def test_lever_raw_httpx_retryable_failures_queue_rediscovery(self):
        collector_id = configure_source(
            self.store, "global:example", provider="lever")
        endpoint = lever_endpoint("global:example")
        career_url = "https://employer.example/careers"
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": "canonical-employer-lever-example",
                "company_id": "canonical-employer",
                "provider": "lever",
                "tenant": "global:example",
                "endpoint": endpoint,
                "public_api_url": endpoint,
                "career_url": career_url,
                "collection_strategy": "API",
                "confidence": 0.99,
                "enabled": True,
                "discovered_automatically": True,
                "collector_source_id": collector_id,
            })
        self._fail_httpx(collector_id=collector_id, adapter=Lever, times=2)
        self.assertEqual(self._operations(), [])
        self._fail_httpx(collector_id=collector_id, adapter=Lever)
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation["params"]["source_broken_collector_id"], collector_id)
        self.assertEqual(
            operation["params"]["source_broken_failure_kind"], "RETRYABLE")
        self.assertEqual(operation["params"]["candidate"]["ats_provider"], "lever")
        self.assertEqual(operation["params"]["candidate"]["ats_tenant"], "global:example")
        with self.store.engine.connect() as connection:
            collector = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == collector_id)).mappings().one())
        self.assertEqual(collector["consecutive_failures"], 3)
        self.assertEqual(collector["health_status"], "FAILED")
        self.assertEqual(collector["last_error"], "NETWORK_ERROR")
        self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
        authorize_source_broken_rediscovery(self.store, operation)
        with self.store.engine.connect() as connection:
            validate_source_broken_dispatch(connection, self.store, operation)

    def test_workable_retryable_and_structural_failures_queue_rediscovery(self):
        collector_id = configure_source(
            self.store, "example", provider="workable")
        endpoint = workable_endpoint("example")
        career_url = "https://employer.example/careers"
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_sources, {
                "id": "canonical-employer-workable-example",
                "company_id": "canonical-employer",
                "provider": "workable",
                "tenant": "example",
                "endpoint": endpoint,
                "public_api_url": endpoint,
                "career_url": career_url,
                "collection_strategy": "API",
                "confidence": 0.99,
                "enabled": True,
                "discovered_automatically": True,
                "collector_source_id": collector_id,
            })
        self._fail_httpx(collector_id=collector_id, adapter=Workable, times=2)
        self.assertEqual(self._operations(), [])
        self._fail_httpx(collector_id=collector_id, adapter=Workable)
        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation["params"]["source_broken_collector_id"], collector_id)
        self.assertEqual(
            operation["params"]["source_broken_failure_kind"], "RETRYABLE")
        self.assertEqual(operation["params"]["candidate"]["ats_provider"], "workable")
        self.assertEqual(operation["params"]["candidate"]["ats_tenant"], "example")
        with self.store.engine.connect() as connection:
            collector = dict(connection.execute(select(m.job_sources).where(
                m.job_sources.c.id == collector_id)).mappings().one())
        self.assertEqual(collector["consecutive_failures"], 3)
        self.assertEqual(collector["health_status"], "FAILED")
        self.assertEqual(collector["last_error"], "NETWORK_ERROR")
        self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
        authorize_source_broken_rediscovery(self.store, operation)
        with self.store.engine.connect() as connection:
            validate_source_broken_dispatch(connection, self.store, operation)

        # Cancel the retryable operation and confirm a structural failure also
        # queues one bounded rediscovery for Workable.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation["id"],
            ).values(state="CANCELLED", cancel_requested=True))
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == "canonical-employer-workable-example",
            ).values(last_success="2026-12-20T00:00:00+00:00"))
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == collector_id,
            ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
        with patch.object(Workable, "_get", side_effect=SourceError("SOURCE_HTTP_404")):
            with self.assertRaises(Exception):
                collect_source(self.store, collector_id, "fixture")
        structural = [op for op in self._operations() if op["id"] != operation["id"]]
        self.assertEqual(len(structural), 1)
        self.assertEqual(
            structural[0]["params"]["source_broken_failure_kind"], "STRUCTURAL")
        self.assertEqual(structural[0]["params"]["candidate"]["ats_provider"], "workable")
        authorize_source_broken_rediscovery(self.store, structural[0])
        with self.store.engine.connect() as connection:
            validate_source_broken_dispatch(connection, self.store, structural[0])

    def test_recruitee_and_smartrecruiters_failures_queue_rediscovery(self):
        cases = (
            ("recruitee", Recruitee, recruitee_endpoint("example")),
            ("smartrecruiters", SmartRecruiters, smartrecruiters_endpoint("example")),
        )
        career_url = "https://employer.example/careers"
        seen_op_ids = set()
        for provider, adapter, endpoint in cases:
            with self.subTest(provider=provider):
                collector_id = configure_source(
                    self.store, "example", provider=provider)
                company_source_id = f"canonical-employer-{provider}-example"
                with self.store.engine.begin() as connection:
                    upsert(connection, m.company_sources, {
                        "id": company_source_id,
                        "company_id": "canonical-employer",
                        "provider": provider,
                        "tenant": "example",
                        "endpoint": endpoint,
                        "public_api_url": endpoint,
                        "career_url": career_url,
                        "collection_strategy": "API",
                        "confidence": 0.99,
                        "enabled": True,
                        "discovered_automatically": True,
                        "collector_source_id": collector_id,
                    })
                self._fail_httpx(collector_id=collector_id, adapter=adapter, times=2)
                self.assertEqual(
                    [op for op in self._operations() if op["id"] not in seen_op_ids],
                    [],
                )
                self._fail_httpx(collector_id=collector_id, adapter=adapter)
                created = [op for op in self._operations() if op["id"] not in seen_op_ids]
                self.assertEqual(len(created), 1)
                operation = created[0]
                seen_op_ids.add(operation["id"])
                self.assertEqual(operation["params"]["source_broken_collector_id"], collector_id)
                self.assertEqual(
                    operation["params"]["source_broken_failure_kind"], "RETRYABLE")
                self.assertEqual(operation["params"]["candidate"]["ats_provider"], provider)
                self.assertEqual(operation["params"]["candidate"]["ats_tenant"], "example")
                with self.store.engine.connect() as connection:
                    collector = dict(connection.execute(select(m.job_sources).where(
                        m.job_sources.c.id == collector_id)).mappings().one())
                self.assertEqual(collector["consecutive_failures"], 3)
                self.assertEqual(collector["health_status"], "FAILED")
                self.assertEqual(collector["last_error"], "NETWORK_ERROR")
                self.assertEqual(collector["last_failure_kind"], "RETRYABLE")
                authorize_source_broken_rediscovery(self.store, operation)
                with self.store.engine.connect() as connection:
                    validate_source_broken_dispatch(connection, self.store, operation)

                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == operation["id"],
                    ).values(state="CANCELLED", cancel_requested=True))
                    connection.execute(update(m.company_sources).where(
                        m.company_sources.c.id == company_source_id,
                    ).values(last_success="2026-12-20T00:00:00+00:00"))
                    connection.execute(update(m.job_sources).where(
                        m.job_sources.c.id == collector_id,
                    ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
                with patch.object(adapter, "_get", side_effect=SourceError("SOURCE_HTTP_404")):
                    with self.assertRaises(Exception):
                        collect_source(self.store, collector_id, "fixture")
                structural = [op for op in self._operations() if op["id"] not in seen_op_ids]
                self.assertEqual(len(structural), 1)
                seen_op_ids.add(structural[0]["id"])
                self.assertEqual(
                    structural[0]["params"]["source_broken_failure_kind"], "STRUCTURAL")
                self.assertEqual(structural[0]["params"]["candidate"]["ats_provider"], provider)
                authorize_source_broken_rediscovery(self.store, structural[0])
                with self.store.engine.connect() as connection:
                    validate_source_broken_dispatch(connection, self.store, structural[0])
                # Cancel before next subtest so the shared canonical employer has
                # no active operation blocking the second provider's trigger.
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(
                        m.operations.c.id == structural[0]["id"],
                    ).values(state="CANCELLED", cancel_requested=True))

    def test_unbound_aggregator_and_profileless_failures_do_not_queue(self):
        self._fail("SOURCE_HTTP_404", profile_id=None)
        self.assertEqual(self._operations(), [])
        source_id = configure_source(self.store, "default", provider="remoteok")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == source_id).values(
                    last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
        with self.assertRaises(Exception):
            collect_source(
                self.store, source_id, "fixture",
                transport=httpx.MockTransport(lambda request: httpx.Response(503)),
            )
        self.assertEqual(self._operations(), [])

    def test_authorization_revalidates_live_binding_origin_and_failure_state(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        with self.store.engine.connect() as connection:
            self.assertIsNone(authorize_source_broken_rediscovery(
                self.store, operation, connection=connection))

        def assert_refused(mutator, restorer):
            mutator()
            try:
                with self.assertRaisesRegex(
                        PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    authorize_source_broken_rediscovery(self.store, operation)
                with self.assertRaisesRegex(
                        ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    with self.store.engine.connect() as connection:
                        validate_source_broken_dispatch(connection, self.store, operation)
            finally:
                restorer()

        def sql_update(table, values, row_id=None):
            def apply():
                with self.store.engine.begin() as connection:
                    connection.execute(update(table).where(
                        table.c.id == (row_id if row_id is not None else (
                            self.collector["id"] if table is m.job_sources
                            else self.bound["id"]))
                    ).values(**values))
            return apply

        assert_refused(
            sql_update(m.job_sources, {"health_status": "HEALTHY"}),
            sql_update(m.job_sources, {
                "health_status": "FAILED", "consecutive_failures": 1, "last_error": None,
            }),
        )
        assert_refused(
            sql_update(m.company_sources, {"enabled": False}),
            sql_update(m.company_sources, {"enabled": True}),
        )
        assert_refused(
            sql_update(m.job_sources, {"enabled": False}),
            sql_update(m.job_sources, {"enabled": True}),
        )
        with self.store.engine.connect() as connection:
            domain_row = dict(connection.execute(select(m.company_domains)).mappings().one())
        assert_refused(
            sql_update(m.company_domains, {"verified": False}, domain_row["id"]),
            sql_update(m.company_domains, {"verified": True}, domain_row["id"]),
        )

        original = copy.deepcopy(operation["params"])
        for field, value in (
            ("candidate", {**original["candidate"],
                           "company_website": "https://other.example/careers"}),
            ("source_broken_fingerprint", "0" * 64),
            ("source_broken_failure_kind", "RETRYABLE"),
            ("discovery_request_id", "foreign-request"),
        ):
            operation["params"] = {**original, field: value}
            with self.assertRaisesRegex(PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                authorize_source_broken_rediscovery(self.store, operation)
            with self.assertRaisesRegex(ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                with self.store.engine.connect() as connection:
                    validate_source_broken_dispatch(connection, self.store, operation)
        operation["params"] = original
        authorize_source_broken_rediscovery(self.store, operation)

    def test_disabled_policy_and_worker_tamper_are_refused_before_egress(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        with self.assertRaisesRegex(PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, {**operation, "params": {
                **operation["params"],
                "candidate": {**operation["params"]["candidate"],
                              "company_website": "https://other.example/careers"},
            }})
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation["id"],
            ).values(params={**operation["params"],
                             "candidate": {**operation["params"]["candidate"],
                                           "company_website": "https://other.example/careers"}}))
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("tampered operation attempted egress")):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)
        with self.store.engine.connect() as connection:
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
        self.assertEqual(row["state"], "BLOCKED")
        self.assertEqual(row["error"], "DISCOVERY_AUTHORIZATION_CHANGED")

    def _set_params(self, operation_id, params):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(params=params, state="QUEUED", error=None))

    def _assert_blocked_before_client(self, operation_id):
        with patch.dict(os.environ, self.env), patch(
                "workers.tasks.PublicCompanyClient",
                side_effect=AssertionError("refused operation created a client")) as client:
            result = execute_operation(operation_id)
        client.assert_not_called()
        self.assertEqual(result["status"], "BLOCKED", result)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.operations.c.error).where(
                m.operations.c.id == operation_id)).scalar_one(),
                "DISCOVERY_AUTHORIZATION_CHANGED")

    def test_stripped_or_partial_markers_are_refused_before_client_creation(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        original = operation["params"]
        markers = sorted(key for key in original if key.startswith("source_broken_"))
        self.assertEqual(len(markers), 4)
        unmarked = {key: value for key, value in original.items() if key not in markers}
        cases = {
            "all-stripped": unmarked,
            "stripped-and-relabelled": {**unmarked, "trigger_reason": "USER_SAVED_COMPANY"},
            "stripped-with-monitoring": {**unmarked, "monitoring_source_id": "foreign"},
            **{f"without-{marker}": {key: value for key, value in original.items()
                                     if key != marker} for marker in markers},
        }
        for case, params in cases.items():
            with self.subTest(case=case):
                self._set_params(operation["id"], params)
                self._assert_blocked_before_client(operation["id"])
        # Without the ledger row, the content-derived id still refuses it.
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.delete().where(
                m.audit.c.action == "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED"))
        self._set_params(operation["id"], unmarked)
        self._assert_blocked_before_client(operation["id"])

    def test_unmarked_broken_reason_is_admitted_only_as_an_unmodified_explicit_request(self):
        queued = queue_company_discovery(
            self.store, self.candidate, REASON, profile_id="fixture", public=True,
        )
        operation = next(item for item in self._operations()
                         if item["id"] == queued["operation_id"])
        with self.store.engine.connect() as connection:
            self.assertFalse(validate_source_broken_dispatch(
                connection, self.store, operation))
        # The same params under any other id have no verified state at all.
        for changed in (
            {**operation, "id": "0" * 64},
            {**operation, "params": {**operation["params"], "profile_id": "other"}},
        ):
            with self.store.engine.connect() as connection:
                with self.assertRaisesRegex(ValueError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    validate_source_broken_dispatch(connection, self.store, changed)

    def _bound_guard(self):
        def guard(_connection):
            raise AssertionError("the fetch fails before any import")
        guard.source_broken_collector_id = self.collector["id"]
        return guard

    def _release_backoff(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.collector["id"],
            ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))

    def test_only_local_authorization_failure_preserves_health_during_rediscovery(self):
        self._fail("SOURCE_HTTP_404")
        before = self._collector()
        with patch.object(Greenhouse, "_get", side_effect=SourceBrokenAuthorizationError(
                "DISCOVERY_AUTHORIZATION_CHANGED")):
            with self.assertRaises(SourceBrokenAuthorizationError):
                collect_source(self.store, self.collector["id"], "fixture",
                               import_guard=self._bound_guard())
        after = self._collector()
        for key in ("health_status", "consecutive_failures", "last_error",
                    "last_failure_kind", "backoff_until"):
            self.assertEqual(after[key], before[key], key)

        for code in ("PUBLIC_DNS_FAILED", "COMPANY_DISCOVERY_ROBOTS_BLOCKED",
                     "COMPANY_DISCOVERY_REDIRECT_BLOCKED"):
            with self.subTest(code=code):
                self._release_backoff()
                failures = self._collector()["consecutive_failures"]
                with patch.object(Greenhouse, "_get", side_effect=PublicFetchError(code)):
                    with self.assertRaises(Exception):
                        collect_source(self.store, self.collector["id"], "fixture",
                                       import_guard=self._bound_guard())
                failed = self._collector()
                self.assertEqual(failed["health_status"], "FAILED")
                self.assertEqual(failed["consecutive_failures"], failures + 1)
                self.assertIsNotNone(failed["backoff_until"])

    def test_backoff_bypass_applies_only_to_the_named_collector(self):
        other = configure_source(self.store, "othertenant")
        for field, value, code in (
            ("backoff_until", "2999-01-01T00:00:00+00:00", "SOURCE_BACKOFF"),
            ("last_attempt", "2999-01-01T00:00:00+00:00", "SOURCE_COOLDOWN"),
        ):
            with self.subTest(code=code):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.job_sources).where(
                        m.job_sources.c.id == other,
                    ).values(backoff_until=None, last_attempt=None))
                    connection.execute(update(m.job_sources).where(
                        m.job_sources.c.id == other).values(**{field: value}))
                with patch.object(Greenhouse, "_get",
                                  side_effect=AssertionError("unexpected fetch")) as fetch:
                    with self.assertRaisesRegex(SourceError, code):
                        collect_source(self.store, other, "fixture",
                                       import_guard=self._bound_guard())
                fetch.assert_not_called()

    def test_disabled_company_discovery_policy_refuses_queued_operation(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        version = operation["params"]["profile_version"]
        self.assertEqual(self.store.profile("fixture")["version"], version)
        # Disable the policy in the exact current version snapshot so the
        # version check passes and the policy-enabled branch is exercised.
        with self.store.engine.begin() as connection:
            row = dict(connection.execute(select(m.profile_versions).where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == version,
            )).mappings().one())
            contact = copy.deepcopy(row["contact"])
            contact["preferences"]["company_discovery"] = {
                "company_discovery_enabled": False,
            }
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.id == row["id"],
            ).values(contact=contact))
        current = self.store.profile("fixture")
        self.assertEqual(current["version"], version)
        self.assertFalse(
            current["preferences"]["company_discovery"]["company_discovery_enabled"])
        with self.assertRaisesRegex(PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
            authorize_source_broken_rediscovery(self.store, operation)
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("disabled policy attempted egress")):
            result = execute_operation(operation["id"])
        self.assertEqual(result["status"], "BLOCKED", result)

    def _execute(self, operation_id):
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                lambda client, url, deadline: self._page(client, url, deadline),
        ), patch.object(
                Greenhouse, "_get",
                lambda adapter, suffix, params=None: self._board(adapter, suffix, params)):
            return execute_operation(operation_id)

    def test_structural_failure_rediscovery_executes_completes_and_restores_health(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        before = self._collector()
        self.assertEqual(before["health_status"], "FAILED")
        self.assertIsNotNone(before["backoff_until"])
        self.assertEqual(before["consecutive_failures"], 1)
        result = self._execute(operation["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        with self.store.engine.connect() as connection:
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"])).mappings().one())
            receipts = [dict(audit) for audit in connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation["id"],
            )).mappings()]
        self.assertEqual(row["state"], "COMPLETED")
        self.assertIsNone(self.bound["identity_authorization"])
        self.assertEqual(len(receipts), 1)
        self.assertEqual(
            receipts[0]["payload"]["discovery_method"], "VERIFIED_OFFICIAL_ATS_BOARD",
        )
        self.assertTrue(receipts[0]["payload"]["independent_verification"])
        after = self._collector()
        self.assertEqual(after["health_status"], "HEALTHY")
        self.assertEqual(after["consecutive_failures"], 0)
        self.assertIsNone(after["last_error"])
        self.assertIsNone(after["last_failure_kind"])
        self.assertIsNone(after["backoff_until"])
        self.assertNotEqual(after["last_success"], before["last_success"])
        self.assertEqual(len(self._operations()), 1)
        # Replaying the terminal operation is refused without new work.
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("replay attempted egress")):
            replay = execute_operation(operation["id"])
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual([item["id"] for item in self._operations()], [operation["id"]])
        self.assertEqual(self._collector()["health_status"], "HEALTHY")
        # A later failure is a new episode and queues exactly one new operation.
        self._fail("SOURCE_HTTP_404")
        later = self._operations()
        self.assertEqual(len(later), 2)
        self.assertNotEqual(later[0]["id"], later[1]["id"])

    def _operation_row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def test_recover_expired_reclaims_authorized_inflight_rediscovery_once(self):
        self._fail("SOURCE_HTTP_404")
        queued = self._operations()[0]
        baseline = {
            "companies": self.store.count("companies"),
            "company_job_sources": self.store.count("company_job_sources"),
            "job_sources": self.store.count("job_sources"),
            "worker_operations": self.store.count("worker_operations"),
        }
        self.assertEqual(queued["state"], "QUEUED")
        self.assertEqual(queued["attempt_count"], 0)
        params = queued["params"]
        for key in ("source_broken_id", "source_broken_collector_id",
                    "source_broken_failure_kind", "source_broken_fingerprint"):
            self.assertIsInstance(params[key], str)
            self.assertTrue(params[key])
        self.assertEqual(params["source_broken_id"], self.bound["id"])
        self.assertEqual(params["source_broken_collector_id"], self.collector["id"])
        authorize_source_broken_rediscovery(self.store, queued)

        # Fictional in-flight attempt: claimed and authorized before any egress.
        claimed = claim(self.store, queued["id"])
        self.assertIsNotNone(claimed)
        self.assertEqual((claimed["state"], claimed["attempt_count"]), ("RUNNING", 1))
        self.assertIsNotNone(claimed["lease_expires_at"])
        authorize_source_broken_rediscovery(self.store, claimed)

        # Expire the lease without killing a process or contacting a provider.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == queued["id"],
                m.operations.c.state == "RUNNING",
            ).values(lease_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        self.assertEqual(recover_expired(self.store), 0)
        recovered = self._operation_row(queued["id"])
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["retry_count"], 1)
        self.assertIsNone(recovered["lease_expires_at"])
        self.assertEqual(recovered["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(recovered["params"], params)
        authorize_source_broken_rediscovery(self.store, recovered)
        with self.store.engine.connect() as connection:
            self.assertTrue(validate_source_broken_dispatch(
                connection, self.store, recovered))

        # Reclaim preparation keeps one persisted intent and creates no duplicates.
        self.assertEqual({name: self.store.count(name) for name in baseline}, baseline)
        self.assertEqual([row["id"] for row in self._operations()], [queued["id"]])
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)
        lease_audits = self._audits("LEASE_RECOVERY")
        self.assertEqual([{key: audit["payload"].get(key) for key in (
            "state", "error", "attempt_count")} for audit in lease_audits], [{
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1}])

        # The reclaimed attempt completes once, restoring the original collector.
        before = self._collector()
        result = self._execute(queued["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        completed = self._operation_row(queued["id"])
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertEqual(completed["attempt_count"], 2)
        self.assertEqual(completed["retry_count"], 1)
        self.assertIsNone(completed["error"])
        self.assertIsNone(completed["lease_expires_at"])
        after = self._collector()
        self.assertEqual(after["health_status"], "HEALTHY")
        self.assertEqual(after["consecutive_failures"], 0)
        self.assertIsNone(after["last_error"])
        self.assertIsNone(after["last_failure_kind"])
        self.assertIsNone(after["backoff_until"])
        self.assertNotEqual(after["last_success"], before["last_success"])
        self.assertEqual({name: self.store.count(name) for name in baseline}, baseline)
        self.assertEqual([row["id"] for row in self._operations()], [queued["id"]])
        self.assertEqual(len(self._audits(
            "COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")), 1)
        self.assertEqual(len(self._audits("LEASE_RECOVERY")), 1)

        # Terminal replay remains refused without new work or egress.
        with patch.dict(os.environ, self.env), patch.object(
                PublicCompanyClient, "_request_once",
                side_effect=AssertionError("replay attempted egress")):
            replay = execute_operation(queued["id"])
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual({name: self.store.count(name) for name in baseline}, baseline)
        self.assertEqual(self._collector()["health_status"], "HEALTHY")

    def test_retryable_failure_rediscovery_executes_to_completion(self):
        self._fail("SOURCE_HTTP_503", times=3)
        operation = self._operations()[0]
        self.assertEqual(
            operation["params"]["source_broken_failure_kind"], "RETRYABLE")
        before = self._collector()
        self.assertEqual(before["backoff_until"] is not None, True)
        result = self._execute(operation["id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        after = self._collector()
        self.assertEqual(after["health_status"], "HEALTHY")
        self.assertEqual(after["consecutive_failures"], 0)
        self.assertIsNone(after["last_error"])
        self.assertIsNone(after["last_failure_kind"])
        self.assertIsNone(after["backoff_until"])

    def test_failed_rediscovery_authorization_does_not_poison_collector_health(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        before = self._collector()

        def revoke_during_fetch(adapter, suffix, params=None):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).values(verified=False))
            return self._board(adapter, suffix, params)

        try:
            with patch.dict(os.environ, self.env), patch.object(
                    PublicCompanyClient, "_request_once",
                    lambda client, url, deadline: self._page(client, url, deadline),
            ), patch.object(Greenhouse, "_get", revoke_during_fetch):
                result = execute_operation(operation["id"])
            self.assertNotEqual(result["status"], "COMPLETED", result)
            after = self._collector()
            for key in ("health_status", "consecutive_failures", "last_error",
                        "last_failure_kind", "backoff_until"):
                self.assertEqual(after[key], before[key], key)
        finally:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).values(verified=True))

    def test_unverified_domain_refuses_without_network_and_queue_honors_strategy(self):
        self._fail("SOURCE_HTTP_404")
        operation = self._operations()[0]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_domains).values(verified=False))
        try:
            with patch.object(PublicCompanyClient, "_request_once",
                              side_effect=AssertionError("unexpected egress")), \
                    patch.object(socket, "create_connection",
                                 side_effect=AssertionError("unexpected socket")):
                with self.assertRaisesRegex(
                        PublicFetchError, "DISCOVERY_AUTHORIZATION_CHANGED"):
                    authorize_source_broken_rediscovery(self.store, operation)
                self.assertIsNone(queue_broken_source_rediscovery(
                    self.store, self.collector["id"], "fixture", "STRUCTURAL"))
        finally:
            with self.store.engine.begin() as connection:
                connection.execute(update(m.company_domains).values(verified=True))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.params["trigger_reason"].as_string() == REASON,
            ).values(state="CANCELLED", cancel_requested=True))
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.collector["id"],
            ).values(
                strategy="FEED", health_status="FAILED", consecutive_failures=1,
                last_error=None, last_failure_kind="STRUCTURAL",
            ))
        self.assertIsNone(queue_broken_source_rediscovery(
            self.store, self.collector["id"], "fixture", "STRUCTURAL"))
        self.assertEqual(len(self._operations()), 1)  # only the cancelled prior op

    def test_active_other_trigger_operation_blocks_duplicate_broken_source_queue(self):
        enqueue_operation(self.store, "COMPANY_DISCOVER", "canonical-employer", {
            "candidate": self.candidate,
            "fetch_mode": "PUBLIC_HTTPS",
            "trigger_reason": "USER_SAVED_COMPANY",
            "profile_id": "fixture",
        })
        self._fail("SOURCE_HTTP_404")
        self.assertEqual(self._operations(), [])
        audits = self._audits("COMPANY_SOURCE_BROKEN_REDISCOVERY_QUEUED")
        self.assertEqual(audits, [])

    def test_trigger_persistence_failure_preserves_original_collection_error(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.collector["id"],
            ).values(last_attempt="2000-01-01T00:00:00+00:00", backoff_until=None))
        with patch(
                "services.company_discovery.source_failure.queue_broken_source_rediscovery",
                side_effect=RuntimeError("private trigger text"),
        ), patch.object(Greenhouse, "_get", side_effect=SourceError("SOURCE_HTTP_404")):
            with self.assertRaises(Exception) as raised:
                collect_source(self.store, self.collector["id"], "fixture")
        self.assertNotIn("private trigger text", repr(raised.exception))
        self.assertIn("SOURCE_COLLECTION_FAILED", str(raised.exception))
        collector = self._collector()
        self.assertEqual(collector["health_status"], "FAILED")
        self.assertEqual(collector["consecutive_failures"], 1)
        self.assertEqual(collector["last_failure_kind"], "STRUCTURAL")
        self.assertEqual(self._operations(), [])


if __name__ == "__main__":
    unittest.main()
