"""Synthetic guard for shared ATS origins in employer domain review."""
import copy
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import (
    record_company_domain, resolve_official_domain, resolve_verified_company_domain,
)
from services.company_discovery.requests import (
    _validate_blocked_ats_hint, _website, approve_discovery_request, list_discovery_requests,
)
from services.discovery.sources.collect import collect_source, configure_source
from tests.integration.test_greenhouse import RAW
from tests.integration.test_spine import PROFILE


class CompanyDiscoveryOriginReview55Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-origin-review-55-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'origin-review.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.source_id = configure_source(self.store, "origin-review-tenant")
        network_guard = patch.object(socket, "create_connection",
                                     side_effect=AssertionError("synthetic test attempted a socket"))
        network_guard.start()
        self.addCleanup(network_guard.stop)

    def _collect_offline(self):
        def response(request):
            self.assertEqual(request.url.host, "boards-api.greenhouse.io")
            if request.url.path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": [RAW]})
            return httpx.Response(200, json={"name": "Synthetic Employer"})

        return collect_source(self.store, self.source_id, "fixture", transport=httpx.MockTransport(response))

    def test_shared_ats_origin_refusal_leaves_review_queue_and_domain_evidence_unchanged(self):
        self._collect_offline()
        before = list_discovery_requests(self.store)
        self.assertEqual(len(before), 1)
        row = before[0]
        with self.store.engine.connect() as connection:
            company_id = connection.execute(select(m.company_discovery_requests.c.company_id).where(
                m.company_discovery_requests.c.id == row["id"])).scalar_one()
        before_operations = self.store.count("worker_operations")
        shared_tenant_url = "https://acme.wd5.myworkdayjobs.com/en-US/Careers"

        with self.assertRaisesRegex(ValueError, "DISCOVERY_EMPLOYER_ORIGIN_REQUIRED"):
            approve_discovery_request(self.store, row["id"], shared_tenant_url, row["revision"])

        after = list_discovery_requests(self.store)
        self.assertEqual(after, before)
        self.assertEqual(self.store.count("worker_operations"), before_operations)
        self.assertEqual(self.store.count("company_domains"), 0)
        self.assertIsNone(record_company_domain(
            self.store, company_id, shared_tenant_url,
            "VERIFIED_EXISTING_DOMAIN", ["synthetic shared ATS host"],
        ))
        self.assertEqual(self.store.count("company_domains"), 0)

    def test_verified_resolution_rejects_shared_platform_hosts_but_accepts_official_domain(self):
        company_id = identity("greenhouse", "origin-review-tenant")
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {"id": company_id, "name": "Synthetic Employer", "domain": ""})

        shared = resolve_official_domain([{
            "domain": "jobs.ashbyhq.com", "method": "FIRST_PARTY_JOB_LINK",
            "evidence": ["synthetic tenant listing"],
        }])
        self.assertEqual(shared["status"], "NOT_FOUND")
        self.assertIsNone(record_company_domain(
            self.store, company_id, "https://jobs.ashbyhq.com/acme/role",
            "FIRST_PARTY_JOB_LINK", ["synthetic tenant listing"],
        ))
        self.assertEqual(self.store.count("company_domains"), 0)

        stored = record_company_domain(
            self.store, company_id, "https://careers.synthetic-employer.example/",
            "VERIFIED_EXISTING_DOMAIN", ["synthetic independent employer record"],
        )
        self.assertIsNotNone(stored)
        resolved = resolve_verified_company_domain(self.store, company_id)
        self.assertEqual(resolved["status"], "VERIFIED")
        self.assertEqual(resolved["domain"], "careers.synthetic-employer.example")

        self._collect_offline()
        request = list_discovery_requests(self.store)[0]
        self.assertEqual(request["status"], "QUEUED")
        self.assertEqual(request["authorization"], "VERIFIED_DOMAIN")
        self.assertEqual(request["selected_website"], "https://careers.synthetic-employer.example/")

    def test_custom_domain_and_provider_tenant_hint_keep_existing_paths(self):
        self.assertEqual(_website("https://careers.synthetic-employer.example/jobs"),
                         "https://careers.synthetic-employer.example/jobs")
        hint = _validate_blocked_ats_hint({
            "provider": "greenhouse", "tenant": "synthetic-tenant",
            "host": "job-boards.greenhouse.io",
            "candidate_url": "https://job-boards.greenhouse.io/synthetic-tenant/jobs/123",
            "verified": False,
        })
        self.assertEqual(hint["tenant"], "synthetic-tenant")
        self.assertEqual(hint["provider"], "greenhouse")


if __name__ == "__main__":
    unittest.main()
