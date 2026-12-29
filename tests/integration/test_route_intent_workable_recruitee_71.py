"""Reviewed route-intent admission for Workable, Recruitee and SmartRecruiters.

Synthetic fixtures only. Redirect resolution is either mocked or uses local
transport doubles; sockets, subprocesses and queue enqueue are trapped.
"""
import copy
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.dedupe.route_redirects import RouteRedirectProbeClient
from tests.integration.test_spine import PROFILE


class WorkableRecruiteeRouteIntent71Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-route-intent-71-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'routes.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile = copy.deepcopy(PROFILE)
        self.store.save_profile(self.profile)
        self.profile_version = self.store.profile(self.profile["id"])["version"]
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "route-save-company", "name": "Route Save Employer",
                "domain": "routesave.example",
            })
            upsert(connection, m.jobs, {
                "id": "route-save-job", "company_id": "route-save-company",
                "requisition": "req-7", "title": "Systems Engineer",
                "description": "Support systems.", "skills": [], "location": "Remote",
                "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "route-save-aggregator", "job_id": "route-save-job",
                "company_id": "route-save-company", "provider": "job-board",
                "tenant": "", "requisition": "req-7",
                "url": "https://board.example/jobs/req-7",
            })
            upsert(connection, m.matches, {
                "id": identity("route-save-job", self.profile["id"], self.profile_version),
                "job_id": "route-save-job", "profile_id": self.profile["id"],
                "profile_version": self.profile_version, "score": 91,
                "missing": [], "components": {},
            })
            upsert(connection, m.company_domains, {
                "id": "route-save-domain",
                "company_id": "route-save-company", "domain": "routesave.example",
                "confidence": 0.99, "verified": True,
                "verification_method": "VERIFIED_EXISTING_DOMAIN",
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_verified_at": "2026-10-09T00:00:00Z",
                "evidence": ["SYNTHETIC_VERIFIED_EMPLOYER_DOMAIN"],
            })
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        for target, message in (
            (socket.create_connection, "socket"), (socket.getaddrinfo, "DNS"),
        ):
            guard = patch.object(
                socket, target.__name__,
                side_effect=AssertionError(f"route intent test attempted {message}"),
            )
            guard.start()
            self.addCleanup(guard.stop)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def client(self):
        return TestClient(self.app)

    def route_save_path(self):
        return ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")

    def add_tenant(self, provider, tenant="routesave"):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": f"route-save-tenant-{provider}",
                "company_id": "route-save-company", "provider": provider,
                "tenant_identifier": tenant,
                "organization_identifier": "", "board_identifier": "",
                "confidence": 0.95, "evidence": ["PUBLIC_API_BOARD"],
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_seen_at": "2026-10-09T00:00:00Z",
            })

    def save_route(self, result, request_id):
        with patch("apps.api.main.resolve_aggregator_redirect",
                   return_value=result) as resolver:
            with self.client() as client:
                response = client.post(self.route_save_path(), json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": request_id,
                })
            resolver.assert_called_once()
        return response

    def count(self, table):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(table)).scalar_one()

    def execute_ats_operation(self, operation_id, listing_url, responses):
        root = self.root
        from workers.tasks import execute_operation

        home = '<html><title>Route Save Employer</title><a href="/careers">Careers</a></html>'
        careers = (
            '<html><title>Route Save Employer Careers</title>'
            '<h1>Route Save Employer</h1>'
            f'<a href="{listing_url}">Open roles</a>'
            '</html>'
        )
        pages = {
            "https://routesave.example": home,
            "https://routesave.example/careers": careers,
        }
        employer_calls = []

        def bounded_page(_client, url, *_args, **_kwargs):
            employer_calls.append(url)
            html = pages.get(str(url))
            if html is None:
                raise AssertionError(f"unexpected fictional employer request: {url}")
            return SimpleNamespace(
                url=str(url), text=html, content=html.encode("utf-8"),
                history=(), status_code=200, headers={"content-type": "text/html"},
            )

        ats_calls = []

        def fake_ats_transport(request):
            url = str(request.url.copy_with(query=None))
            ats_calls.append(str(request.url))
            self.assertEqual(request.method, "GET")
            if url not in responses:
                raise AssertionError(f"unexpected ATS request: {request.url}")
            return httpx.Response(200, json=responses[url])

        class FakeClient:
            def close(self):
                return None

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
        }), patch("workers.tasks.PublicCompanyClient", return_value=FakeClient()) as client, \
             patch("services.company_discovery.flywheel.internal_career_links",
                   return_value=["https://routesave.example/careers"]), \
             patch("services.company_discovery.flywheel.bounded_get",
                   side_effect=bounded_page), \
             patch("services.discovery.sources.http_client.SourceTransport",
                   side_effect=lambda _check: httpx.MockTransport(fake_ats_transport)), \
             patch("socket.socket.connect",
                   side_effect=AssertionError("network trap")) as network_connect, \
             patch("socket.create_connection",
                   side_effect=AssertionError("network trap")) as create_connection, \
             patch("subprocess.Popen",
                   side_effect=AssertionError("subprocess trap")), \
             patch.object(__import__("rq").Queue, "enqueue",
                          side_effect=AssertionError("RQ trap")):
            outcome = execute_operation(operation_id)
        client.assert_called_once()
        network_connect.assert_not_called()
        create_connection.assert_not_called()
        return outcome, employer_calls, ats_calls

    def test_workable_route_intent_approves_and_enrolls_bounded_collector(self):
        raw_job = {
            "title": "Synthetic Systems Engineer", "shortcode": "ABC123",
            "employment_type": "Full-time", "telecommuting": True,
            "url": "https://apply.workable.com/j/ABC123",
            "application_url": "https://apply.workable.com/j/ABC123/apply",
            "published_on": "2026-12-16T00:00:00+00:00",
            "country": "United Kingdom", "city": "London",
            "description": "<p>Build and support synthetic systems.</p>",
            "requirements": "<p>Python and SQL.</p>",
        }
        listing = "https://apply.workable.com/routesave/j/abc123"
        endpoint = "https://apply.workable.com/api/v1/widget/accounts/routesave"
        self.assert_redirect_enrolls("workable", listing, endpoint, {
            endpoint: {"name": "Route Save Employer", "jobs": [raw_job]},
        })

    def test_recruitee_redirect_approval_queues_once_and_enrolls_bounded_collector(self):
        listing = "https://routesave.recruitee.com/o/platform-engineer"
        endpoint = "https://routesave.recruitee.com/api/offers"
        self.assert_redirect_enrolls("recruitee", listing, endpoint, {
            endpoint + "/": {"offers": [{
                "id": 77, "slug": "platform-engineer", "title": "Platform Engineer",
                "company_name": "Route Save Employer", "careers_url": listing,
                "status": "published", "description": "Build synthetic systems.", "location": "Remote",
            }]},
        })

    def test_smartrecruiters_redirect_approval_queues_once_and_enrolls_bounded_collector(self):
        listing = "https://jobs.smartrecruiters.com/routesave/743999123456789-role"
        endpoint = "https://api.smartrecruiters.com/v1/companies/routesave/postings"
        self.assert_redirect_enrolls("smartrecruiters", listing, endpoint, {
            endpoint: {"content": [{"id": "77"}], "totalFound": 1, "limit": 50, "offset": 0},
            endpoint + "/77": {
                "id": "77", "name": "Platform Engineer", "applyUrl": listing,
                "company": {"identifier": "routesave", "name": "Route Save Employer"},
                "releasedDate": "2026-12-16T00:00:00Z",
                "location": {"city": "Remote", "country": "US"},
                "jobAd": {"sections": {"jobDescription": {"text": "Required skills: Python and SQL. This role is remote worldwide."}}},
            },
        }, route_tenant="RouteSave")

    def assert_redirect_enrolls(self, provider, listing, endpoint, responses, *, route_tenant="routesave"):
        self.add_tenant(provider, tenant=route_tenant)
        source_url = "https://board.example/jobs/req-7"
        redirects = []

        def redirect_request(_client, url, _deadline):
            redirects.append(url)
            if url == source_url:
                return httpx.Response(302, headers={"location": listing},
                                      request=httpx.Request("GET", url))
            if url == listing:
                return httpx.Response(200, request=httpx.Request("GET", url))
            raise AssertionError(f"unexpected redirect request: {url}")

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_robots_for", return_value=None), \
                patch.object(RouteRedirectProbeClient, "_request_once", redirect_request), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            with self.client() as client:
                saved = client.post(self.route_save_path(), json={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": f"{provider}-route-intent",
                })
        self.assertEqual(redirects, [source_url, listing])
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertTrue(saved.json()["created"])
        route = saved.json()["route"]
        self.assertEqual(route["provider"], provider)
        self.assertEqual(route["tenant"], route_tenant)
        self.assertEqual(route["authority"], "VERIFIED_ATS")
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(intent["provider"], provider)
        self.assertEqual(intent["tenant"], route_tenant)

        self.assertFalse(intent["can_approve"])
        self.assertIsNone(intent["operation_id"])
        self.assertEqual(self.count(m.operations), 0)
        self.assertEqual(self.count(m.company_sources), 0)
        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                f"{provider}-route-intent",
                params={"expected_profile_version": self.profile_version},
            )
            approved = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                f"{provider}-route-intent/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
            replay = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                f"{provider}-route-intent/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertTrue(readback.json()["can_approve"])
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["state"], "QUEUED")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), approved.json())
        operation_id = approved.json()["operation_id"]
        self.assertTrue(operation_id)
        self.assertEqual(self.count(m.operations), 1)

        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(operation["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(operation["params"]["candidate"]["ats_provider"], provider)
        self.assertEqual(operation["params"]["candidate"]["ats_tenant"], route_tenant)
        self.assertEqual(
            operation["params"]["candidate"]["application_url"],
            listing,
        )

        outcome, employer_calls, ats_calls = self.execute_ats_operation(
            operation_id, listing, responses,
        )
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertEqual(
            employer_calls,
            ["https://routesave.example", "https://routesave.example/careers"],
        )
        self.assertEqual(
            {str(httpx.URL(url).copy_with(query=None)) for url in ats_calls},
            set(responses),
        )
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            intent_row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"],
            )).mappings().one()
            sources = connection.execute(select(m.company_sources).where(
                m.company_sources.c.company_id == "route-save-company",
                m.company_sources.c.provider == provider,
                m.company_sources.c.tenant == "routesave",
            )).mappings().all()
            receipts = connection.execute(select(m.audit).where(
                m.audit.c.action == "COMPANY_SOURCE_DISCOVERED",
                m.audit.c.payload["discovery_operation_id"].as_string() == operation_id,
            )).mappings().all()
            postings = connection.execute(select(m.postings).where(
                m.postings.c.source == endpoint,
            )).mappings().all()
        with self.store.engine.connect() as connection:
            discovery_count = connection.execute(select(func.count()).select_from(m.operations)
                .where(m.operations.c.kind == "COMPANY_DISCOVER",
                       m.operations.c.params["trigger_reason"].as_string() == "NEW_ATS_TENANT")
            ).scalar_one()
            saved_route = connection.execute(select(m.routes).where(
                m.routes.c.id == intent["destination_route_id"],
            )).mappings().one()
            source_route = connection.execute(select(m.routes).where(
                m.routes.c.id == intent["source_route_id"],
            )).mappings().one()
            approval_count = connection.execute(select(func.count()).select_from(m.audit)
                .where(m.audit.c.action == "VERIFIED_ROUTE_DISCOVERY_INTENT_APPROVED",
                       m.audit.c.entity_id == intent["id"])
            ).scalar_one()
        self.assertEqual(approval_count, 1)
        self.assertEqual(source_route["url"], source_url)
        self.assertEqual(saved_route["url"], listing)
        self.assertEqual(saved_route["tenant"], route_tenant)
        self.assertEqual(discovery_count, 1)
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(intent_row["operation_id"], operation_id)
        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source["endpoint"], endpoint)
        self.assertEqual(source["public_api_url"], endpoint)
        self.assertEqual(source["collection_strategy"], "API")
        self.assertEqual(source["collector_source_id"], identity(provider, "routesave"))
        self.assertTrue(source["discovered_automatically"])
        self.assertIsNotNone(source["ats_tenant_id"])
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt["entity_id"], "route-save-company")
        for key, value in {
            "company_source_id": source["id"],
            "provider": provider,
            "tenant": "routesave",
            "careers_url": "https://routesave.example/careers",
            "endpoint": endpoint,
            "discovery_authorization": "VERIFIED_ROUTE_TENANT",
            "verified_route_intent_id": intent["id"],
            "verified_route_intent_fingerprint": intent_row["fingerprint"],
            "source_route_id": "route-save-aggregator",
            "destination_route_id": intent["destination_route_id"],
            "discovery_attempt": 1,
        }.items():
            with self.subTest(key=key):
                self.assertEqual(receipt["payload"].get(key), value)
        self.assertEqual(len(postings), 1)
        if provider == "smartrecruiters":
            self.assertEqual(postings[0]["job_id"], "route-save-job")
        self.assertEqual(
            postings[0]["application_url"],
            listing,
        )

    def test_recruitee_route_save_persists_review_intent_without_verified_origin(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.update().where(
                m.company_domains.c.id == "route-save-domain",
            ).values(verified=False))
        self.add_tenant("recruitee")
        result = {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://routesave.recruitee.com/o/platform-engineer",
            "provider": "recruitee", "tenant": "routesave",
        }
        saved = self.save_route(result, "recruitee-route-intent")
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertTrue(saved.json()["created"])
        route = saved.json()["route"]
        self.assertEqual(route["provider"], "recruitee")
        self.assertEqual(route["tenant"], "routesave")
        self.assertEqual(route["authority"], "VERIFIED_ATS")
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(intent["provider"], "recruitee")
        self.assertEqual(intent["tenant"], "routesave")
        self.assertIsNone(intent["operation_id"])

        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "recruitee-route-intent",
                params={"expected_profile_version": self.profile_version},
            )
            approved = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "recruitee-route-intent/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(readback.json()["provider"], "recruitee")
        self.assertEqual(readback.json()["tenant"], "routesave")
        self.assertFalse(readback.json()["can_approve"])
        self.assertIsNone(readback.json()["outcome"])
        self.assertEqual(approved.status_code, 409, approved.text)
        self.assertEqual(
            approved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN",
        )
        self.assertEqual(self.count(m.verified_route_discovery_intents), 1)
        self.assertEqual(self.count(m.operations), 0)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"],
            )).mappings().one()
        self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(row["operation_id"])

    def test_recruitee_route_save_rejects_cross_tenant_host(self):
        self.add_tenant("recruitee")
        result = {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://other.recruitee.com/o/platform-engineer",
            "provider": "recruitee", "tenant": "routesave",
        }
        saved = self.save_route(result, "recruitee-other-host")
        self.assertEqual(saved.status_code, 409, saved.text)
        self.assertEqual(
            saved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
        )
        self.assertEqual(self.count(m.routes), 1)
        self.assertEqual(self.count(m.verified_route_discovery_intents), 0)
        self.assertEqual(self.count(m.operations), 0)

    def test_smartrecruiters_route_save_persists_review_intent_without_verified_origin(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.update().where(
                m.company_domains.c.id == "route-save-domain",
            ).values(verified=False))
        self.add_tenant("smartrecruiters")
        result = {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://jobs.smartrecruiters.com/routesave/743999123456789-role",
            "provider": "smartrecruiters", "tenant": "routesave",
        }
        saved = self.save_route(result, "smartrecruiters-route-intent")
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertTrue(saved.json()["created"])
        route = saved.json()["route"]
        self.assertEqual(route["provider"], "smartrecruiters")
        self.assertEqual(route["tenant"], "routesave")
        self.assertEqual(route["authority"], "VERIFIED_ATS")
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(intent["provider"], "smartrecruiters")
        self.assertEqual(intent["tenant"], "routesave")
        self.assertIsNone(intent["operation_id"])

        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "smartrecruiters-route-intent",
                params={"expected_profile_version": self.profile_version},
            )
            approved = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "smartrecruiters-route-intent/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertFalse(readback.json()["can_approve"])
        self.assertIsNone(readback.json()["outcome"])
        self.assertEqual(approved.status_code, 409, approved.text)
        self.assertEqual(
            approved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN",
        )
        self.assertEqual(self.count(m.verified_route_discovery_intents), 1)
        self.assertEqual(self.count(m.operations), 0)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.verified_route_discovery_intents).where(
                m.verified_route_discovery_intents.c.id == intent["id"],
            )).mappings().one()
        self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(row["operation_id"])

    def test_smartrecruiters_tenant_outside_collector_contract_stays_review_only(self):
        tenant = "a" * 81
        self.add_tenant("smartrecruiters", tenant=tenant)
        request_id = "smartrecruiters-unsupported-tenant"
        saved = self.save_route({
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": f"https://jobs.smartrecruiters.com/{tenant}/77-role",
            "provider": "smartrecruiters", "tenant": tenant,
        }, request_id)
        self.assertEqual(saved.status_code, 201, saved.text)
        path = f"/profiles/{self.profile['id']}/verified-route-discovery-intents/{request_id}"
        with self.client() as client:
            readback = client.get(path, params={"expected_profile_version": self.profile_version})
            approved = client.post(path + "/approve", json={
                "expected_profile_version": self.profile_version, "revision": 1,
            })
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertFalse(readback.json()["can_approve"])
        self.assertEqual(approved.status_code, 409, approved.text)
        self.assertEqual(approved.json()["detail"], "VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED")
        self.assertEqual(self.count(m.operations), 0)
        self.assertEqual(self.count(m.company_sources), 0)

    def test_smartrecruiters_route_save_rejects_cross_tenant_path(self):
        self.add_tenant("smartrecruiters")
        result = {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://jobs.smartrecruiters.com/other/743999123456789-role",
            "provider": "smartrecruiters", "tenant": "routesave",
        }
        saved = self.save_route(result, "smartrecruiters-other-path")
        self.assertEqual(saved.status_code, 409, saved.text)
        self.assertEqual(
            saved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
        )
        self.assertEqual(self.count(m.routes), 1)
        self.assertEqual(self.count(m.verified_route_discovery_intents), 0)
        self.assertEqual(self.count(m.operations), 0)

    def test_workable_route_save_rejects_cross_tenant_and_reserved_paths(self):
        self.add_tenant("workable", tenant="routesave")
        cross_tenant = self.save_route({
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://apply.workable.com/other/j/abc123",
            "provider": "workable", "tenant": "routesave",
        }, "workable-other-path")
        self.assertEqual(cross_tenant.status_code, 409, cross_tenant.text)
        self.assertEqual(
            cross_tenant.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
        )
        self.assertEqual(self.count(m.routes), 1)
        self.assertEqual(self.count(m.verified_route_discovery_intents), 0)
        self.assertEqual(self.count(m.operations), 0)

        with self.store.engine.begin() as connection:
            connection.execute(m.company_ats_tenants.delete())
        self.add_tenant("workable", tenant="www")
        reserved = self.save_route({
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://apply.workable.com/www/j/abc123",
            "provider": "workable", "tenant": "www",
        }, "workable-reserved-path")
        self.assertEqual(reserved.status_code, 409, reserved.text)
        self.assertEqual(
            reserved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
        )
        self.assertEqual(self.count(m.routes), 1)
        self.assertEqual(self.count(m.verified_route_discovery_intents), 0)
        self.assertEqual(self.count(m.operations), 0)

    def test_workable_route_intent_refuses_approval_without_verified_origin(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete())
        self.add_tenant("workable")
        result = {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": "https://apply.workable.com/routesave/j/abc123",
            "provider": "workable", "tenant": "routesave",
        }
        saved = self.save_route(result, "workable-unproven-origin")
        self.assertEqual(saved.status_code, 201, saved.text)
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertFalse(intent["can_approve"])

        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "workable-unproven-origin",
                params={"expected_profile_version": self.profile_version},
            )
            approved = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "workable-unproven-origin/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertFalse(readback.json()["can_approve"])
        self.assertEqual(approved.status_code, 409, approved.text)
        self.assertEqual(
            approved.json()["detail"],
            "VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN",
        )
        self.assertEqual(self.count(m.operations), 0)


if __name__ == "__main__":
    unittest.main()
