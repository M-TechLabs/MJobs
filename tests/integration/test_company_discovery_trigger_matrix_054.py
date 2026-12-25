"""Trigger-reason matrix for company discovery (MJ-REQ-054, spec section 56).

Synthetic fictional companies only (reserved .example domains). Every case runs
in-process against SQLite with socket egress patched to fail, so a network
attempt is an error rather than a silent pass.
"""
import copy
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.domains import record_company_domain
from services.matching.company_preferences import set_company_preference
from services.company_discovery.public_client import PublicFetchError
from services.company_discovery.requests import (
    authorize_source_less_discovery, record_discovery_request, record_discovery_requests,
)
from services.company_discovery.triggers import TRIGGERS, queue_company_discovery
from services.company_discovery.flywheel import discover_company_source
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE

# Reasons whose spec trigger is wired to a protected entry point today.
#   PREVIOUSLY_UNSEEN_COMPANY, HIGH_MATCH_JOB: record_discovery_request (automatic intake)
#   USER_SAVED_COMPANY, USER_PREFERRED_COMPANY: record_discovery_request(explicit_reason=...)
#   USER_ADDED_COMPANY: queue_company_discovery public add (API POST /companies/discovery)
#   NEW_ATS_TENANT: verified route-save review intents and blocked-redirect review
#     requests; collector-less tenants remain review-only and never enqueue an
#     operation, while collector-backed Workable approval queues one bounded
#     COMPANY_DISCOVER operation (see test_route_save_discovery_providers_57.py).
#   KNOWN_SOURCE_BROKEN: monitoring rediscovery (through the same queue entry point here)
WIRED_REASONS = (
    "PREVIOUSLY_UNSEEN_COMPANY",
    "HIGH_MATCH_JOB",
    "USER_SAVED_COMPANY",
    "USER_PREFERRED_COMPANY",
    "USER_ADDED_COMPANY",
    "NEW_ATS_TENANT",
    "KNOWN_SOURCE_BROKEN",
)
# Also accepted as a caller-asserted reason through the queue entry point. Its
# automatic producer is record_discovery_request (services/company_discovery/
# repeated_aggregator.py), exercised end to end by test_repeated_aggregator_trigger_57.py.
EXPLICIT_ONLY_REASONS = ("REPEATED_AGGREGATOR_APPEARANCE",)
AUTOMATIC_PRODUCER_REASONS = ("REPEATED_AGGREGATOR_APPEARANCE", "NEW_ATS_TENANT")


class CompanyDiscoveryTriggerMatrix054Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-trigger-matrix-054-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'matrix.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        other = copy.deepcopy(PROFILE)
        other["id"] = "matrix-other-profile"
        self.store.save_profile(other)
        self.source_id = configure_source(self.store, "matrix-tenant")
        guard = patch.object(socket, "create_connection",
                             side_effect=AssertionError("synthetic matrix attempted a socket"))
        guard.start()
        self.addCleanup(guard.stop)
        resolver = patch.object(socket, "getaddrinfo",
                                side_effect=AssertionError("synthetic matrix attempted DNS"))
        resolver.start()
        self.addCleanup(resolver.stop)

    def _slug(self, reason):
        return reason.lower().replace("_", "-")

    def _candidate(self, reason):
        return {"company_name": f"Synthetic {reason.title()} Harbor",
                "company_website": f"https://{self._slug(reason)}-harbor.example"}

    def _company_operations(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.operations).where(
                m.operations.c.kind == "COMPANY_DISCOVER")).mappings()]

    def test_queue_reasons_yield_one_coalesced_operation_per_reason(self):
        for reason in WIRED_REASONS + EXPLICIT_ONLY_REASONS:
            with self.subTest(reason=reason):
                before = len(self._company_operations())
                first = queue_company_discovery(self.store, self._candidate(reason), reason,
                                                "fixture", public=True)
                repeat = queue_company_discovery(self.store, self._candidate(reason), reason,
                                                 "fixture", public=True)
                self.assertEqual(first["status"], "QUEUED")
                self.assertEqual(first["reason"], reason)
                self.assertEqual(repeat["operation_id"], first["operation_id"])
                operations = self._company_operations()
                self.assertEqual(len(operations) - before, 1)
                self.assertEqual(operations[-1]["params"]["trigger_reason"], reason)

    def test_wrong_profile_is_a_separate_operation_not_coalesced(self):
        reason = "USER_ADDED_COMPANY"
        first = queue_company_discovery(self.store, self._candidate(reason), reason,
                                        "fixture", public=True)
        other = queue_company_discovery(self.store, self._candidate(reason), reason,
                                        "matrix-other-profile", public=True)
        self.assertNotEqual(other["operation_id"], first["operation_id"])
        self.assertEqual(len(self._company_operations()), 2)

    def test_distinct_explicit_add_intents_coalesce_while_active(self):
        reason = "USER_ADDED_COMPANY"
        first = queue_company_discovery(self.store, self._candidate(reason), reason,
                                        "fixture", public=True, request_id="matrix-add-1")
        second = queue_company_discovery(self.store, self._candidate(reason), reason,
                                         "fixture", public=True, request_id="matrix-add-2")
        self.assertEqual(second["operation_id"], first["operation_id"])
        self.assertEqual(len(self._company_operations()), 1)

    def test_shared_platform_origin_is_refused_for_review_without_an_operation(self):
        workday = "https://matrix-tenant.wd5.myworkdayjobs.com"
        cases = (
            ("company_website", "https://remotive.com/matrix-board"),
            ("company_website", workday),
            ("website_url", workday),
        )
        for reason in ("USER_ADDED_COMPANY", "HIGH_MATCH_JOB"):
            for key, host in cases:
                with self.subTest(reason=reason, key=key, host=host):
                    candidate = {"company_name": "Synthetic Shared Origin Co", key: host}
                    with self.assertRaises(PublicFetchError) as raised:
                        queue_company_discovery(self.store, candidate, reason,
                                                "fixture", public=True)
                    self.assertEqual(str(raised.exception), "COMPANY_DOMAIN_REVIEW_REQUIRED")
                    self.assertEqual(self._company_operations(), [])

    def test_automatic_intake_with_shared_origin_is_review_only_and_coalesced(self):
        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Synthetic Employer"})

        collect_source(self.store, self.source_id, "fixture", transport=httpx.MockTransport(response))
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
        profile = self.store.profile("fixture")
        repeat_ids = []
        for _ in range(2):
            with self.store.engine.begin() as connection:
                repeat_ids.append(record_discovery_request(connection, request["trigger_job_id"], profile))
        with self.store.engine.connect() as connection:
            requests = [dict(row) for row in connection.execute(select(m.company_discovery_requests)).mappings()]
        self.assertEqual(repeat_ids, [request["id"], request["id"]])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(requests[0]["operation_id"])
        self.assertIn("PREVIOUSLY_UNSEEN_COMPANY", requests[0]["reasons"])
        self.assertEqual(self._company_operations(), [])

    def test_automatic_intake_with_verified_origin_queues_one_coalesced_operation(self):
        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Synthetic Employer"})

        collect_source(self.store, self.source_id, "fixture", transport=httpx.MockTransport(response))
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            record_company_domain(self.store, request["company_id"], "matrix-employer.example",
                                  "VERIFIED_EXISTING_DOMAIN", ["Synthetic reviewed evidence"])
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == "fixture",
            ).values(score=90))
            profile = self.store.profile("fixture")
        for _ in range(2):
            with self.store.engine.begin() as connection:
                request_id = record_discovery_request(connection, request["trigger_job_id"], profile)
                state = dict(connection.execute(select(m.company_discovery_requests).where(
                    m.company_discovery_requests.c.id == request_id)).mappings().one())
        self.assertIn("HIGH_MATCH_JOB", state["reasons"])
        self.assertEqual(state["state"], "QUEUED")
        operations = self._company_operations()
        self.assertEqual(len(operations), 1)
        self.assertEqual(state["operation_id"], operations[0]["id"])

    def _source_less_job(self, company_id, job_id):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name="Synthetic Source-less Employer", domain=""))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company_id, requisition=job_id, title="Platform Engineer",
                description="Synthetic fixture", skills=[], location="Remote", remote_type="REMOTE",
                attributes={"application_url": "https://shared-board.example/jobs/1"}))

    def test_source_less_high_match_uses_only_unique_verified_employer_domain(self):
        company_id = "matrix-source-less-high-match"
        job_id = "matrix-source-less-high-match-job"
        self._source_less_job(company_id, job_id)
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.insert().values(
                id=identity("matrix-source-less-match", job_id, profile["id"]),
                job_id=job_id, profile_id=profile["id"], profile_version=profile["version"],
                score=95, missing=[], components={}))
            record_discovery_requests(connection, [job_id], profile)
        self.assertEqual(self._company_operations(), [])
        record_company_domain(self.store, company_id, "source-less-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic explicit verification"])
        with self.store.engine.begin() as connection:
            record_discovery_requests(connection, [job_id], profile)
        operations = self._company_operations()
        self.assertEqual(len(operations), 1)
        params = operations[0]["params"]
        self.assertEqual(params["trigger_reason"], "HIGH_MATCH_JOB")
        self.assertEqual(params["source_binding"]["method"], "VERIFIED_COMPANY_DOMAIN")
        self.assertEqual(params["candidate"]["company_website"],
                         "https://source-less-employer.example/")
        self.assertNotIn("application_url", params["candidate"])
        self.assertEqual(authorize_source_less_discovery(self.store, operations[0])["company_id"],
                         company_id)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_domains).where(
                m.company_domains.c.company_id == company_id,
                m.company_domains.c.domain == "source-less-employer.example",
            ).values(verified=False))
        with self.assertRaisesRegex(ValueError, "DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED"):
            authorize_source_less_discovery(self.store, operations[0])
        class NoNetworkClient:
            fixture_only = False

            def get(self, *args, **kwargs):
                raise AssertionError("revoked source-less proof reached public egress")

        with self.assertRaisesRegex(ValueError, "DISCOVERY_DOMAIN_AUTHORIZATION_CHANGED"):
            discover_company_source(self.store, params["candidate"], NoNetworkClient(),
                profile_id="fixture", profile_version=profile["version"],
                operation_id=operations[0]["id"])

    def test_source_less_preferred_company_queues_with_verified_domain(self):
        company_id = "matrix-source-less-preferred"
        job_id = "matrix-source-less-preferred-job"
        self._source_less_job(company_id, job_id)
        with self.store.engine.begin() as connection:
            record_company_domain(self.store, company_id, "preferred-employer.example",
                                  "VERIFIED_EXISTING_DOMAIN", ["synthetic explicit verification"])
        result = set_company_preference(self.store, "fixture", company_id, "PREFERRED",
                                        "source-less-preference", job_id)
        self.assertEqual(result["discovery"]["status"], "QUEUED")
        self.assertEqual(result["discovery"]["reason"], "USER_PREFERRED_COMPANY")
        operation = self._company_operations()[0]
        self.assertEqual(operation["params"]["candidate"]["company_website"],
                         "https://preferred-employer.example/")
        self.assertNotIn("application_url", operation["params"]["candidate"])
        self.assertEqual(authorize_source_less_discovery(self.store, operation)["company_id"],
                         company_id)
        set_company_preference(self.store, "fixture", company_id, "NEUTRAL",
                               "source-less-preference-revoked")
        with self.assertRaisesRegex(ValueError, "DISCOVERY_PREFERENCE_CHANGED"):
            authorize_source_less_discovery(self.store, operation)

    def test_high_match_collector_without_verified_company_source_binding_uses_verified_domain(self):
        def response(request):
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Synthetic Employer"})

        collect_source(self.store, self.source_id, "fixture", transport=httpx.MockTransport(response))
        other_collector_id = configure_source(self.store, "other-matrix-tenant")
        with self.store.engine.begin() as connection:
            request = dict(connection.execute(select(m.company_discovery_requests)).mappings().one())
            connection.execute(update(m.matches).where(
                m.matches.c.job_id == request["trigger_job_id"],
                m.matches.c.profile_id == "fixture",
            ).values(score=92))
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == request["company_source_id"],
            ).values(collector_source_id=other_collector_id))
        record_company_domain(self.store, request["company_id"], "matrix-employer.example",
                              "VERIFIED_EXISTING_DOMAIN", ["synthetic explicit verification"])
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            record_discovery_requests(connection, [request["trigger_job_id"]], profile)
        operations = self._company_operations()
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["params"]["trigger_reason"], "HIGH_MATCH_JOB")
        self.assertEqual(operations[0]["params"]["source_binding"]["domain"],
                         "matrix-employer.example")

    def test_repeated_aggregator_has_an_automatic_producer_in_intake(self):
        import inspect
        from services.company_discovery import requests as intake
        self.assertIn("REPEATED_AGGREGATOR_APPEARANCE", AUTOMATIC_PRODUCER_REASONS)
        self.assertIn("REPEATED_AGGREGATOR_APPEARANCE", inspect.getsource(intake.record_discovery_request))

    def test_new_ats_tenant_has_an_automatic_producer_and_collectorless_review_gate(self):
        import inspect
        from services.company_discovery import verified_route_intents
        source = inspect.getsource(verified_route_intents)
        self.assertIn("NEW_ATS_TENANT", AUTOMATIC_PRODUCER_REASONS)
        self.assertIn("NEW_ATS_TENANT", source)
        self.assertIn("VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED", source)
        collectorless = verified_route_intents.DISCOVERY_PROVIDERS - verified_route_intents.COLLECTOR_PROVIDERS
        self.assertEqual(verified_route_intents.COLLECTOR_PROVIDERS, {
            "greenhouse", "lever", "workable",
        })
        self.assertEqual(collectorless, {
            "ashby", "smartrecruiters", "jobvite", "workday", "recruitee",
        })

    def test_every_spec_reason_is_classified(self):
        classified = set(WIRED_REASONS) | set(EXPLICIT_ONLY_REASONS)
        self.assertEqual(classified, TRIGGERS)


if __name__ == "__main__":
    unittest.main()
