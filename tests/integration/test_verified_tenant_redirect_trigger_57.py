"""Post-#2264 integration: verified-tenant redirects reach the NEW_ATS_TENANT trigger.

Synthetic records only. Redirect resolution uses local transport doubles and
socket egress is trapped, so no provider or employer network request can occur.
"""
import copy
import socket
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.verified_route_intents import (
    COLLECTOR_PROVIDERS,
    DISCOVERY_PROVIDERS,
)
from services.dedupe.route_redirects import RouteRedirectProbeClient
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from tests.integration.test_spine import PROFILE


COMPANY_ID = "verified-tenant-trigger-company"
JOB_ID = "verified-tenant-trigger-job"
SOURCE_ROUTE_ID = "verified-tenant-trigger-aggregator"
SOURCE_URL = "https://board.example/jobs/verified-tenant-trigger"
EMPLOYER_DOMAIN = "verified-trigger.example"
EMPLOYER_NAME = "Verified Trigger Employer"

# One synthetic redirect destination per approved collector adapter. The
# expected route/intent tenant keeps the resolver's exact stored spelling;
# collector_tenant is the canonical board identity used for enrollment.
PROVIDER_CASES = {
    "greenhouse": (
        "routesave",
        "https://boards.greenhouse.io/routesave/jobs/77",
        "routesave",
    ),
    "lever": (
        "global:routesave",
        "https://jobs.lever.co/routesave/00000000-0000-0000-0000-000000000077",
        "global:routesave",
    ),
    "workable": (
        "routesave",
        "https://apply.workable.com/routesave/j/abc123",
        "routesave",
    ),
    "recruitee": (
        "routesave",
        "https://routesave.recruitee.com/o/platform-engineer",
        "routesave",
    ),
    "smartrecruiters": (
        "RouteSave",
        "https://jobs.smartrecruiters.com/RouteSave/743999123456789-role",
        "routesave",
    ),
}


class VerifiedTenantRedirectTrigger57Tests(unittest.TestCase):
    def setUp(self):
        for target, message in (
            (socket.create_connection, "socket"),
            (socket.getaddrinfo, "DNS"),
        ):
            guard = patch.object(
                socket, target.__name__,
                side_effect=AssertionError(
                    f"verified-tenant trigger test attempted {message}"
                ),
            )
            guard.start()
            self.addCleanup(guard.stop)
        transport_guard = patch(
            "services.discovery.sources.http_client.SourceTransport",
            side_effect=AssertionError("verified-tenant trigger test constructed a provider transport"),
        )
        transport_guard.start()
        self.addCleanup(transport_guard.stop)

    def make_fixture(self):
        temp = tempfile.TemporaryDirectory(prefix="mjobs-verified-trigger-57-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = Store(f"sqlite:///{(root / 'trigger.db').as_posix()}")
        self.addCleanup(store.engine.dispose)
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        profile = copy.deepcopy(PROFILE)
        profile["preferences"] = {
            "company_discovery": {
                "company_discovery_enabled": True,
                "minimum_match_for_discovery": 60,
                "priority_match_for_discovery": 80,
                "max_new_company_discoveries_per_hour": 12,
            }
        }
        store.save_profile(profile)
        saved_profile = store.profile(profile["id"])
        with store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": EMPLOYER_NAME,
                "domain": EMPLOYER_DOMAIN,
            })
            upsert(connection, m.jobs, {
                "id": JOB_ID,
                "company_id": COMPANY_ID,
                "requisition": "req-verified-trigger",
                "title": "Platform Engineer",
                "description": "Synthetic systems role.",
                "skills": ["python"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": SOURCE_ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "job-board",
                "tenant": "",
                "requisition": "req-verified-trigger",
                "url": SOURCE_URL,
            })
            upsert(connection, m.matches, {
                "id": "verified-trigger-match",
                "job_id": JOB_ID,
                "profile_id": saved_profile["id"],
                "profile_version": saved_profile["version"],
                "score": 91,
                "missing": [],
                "components": {},
            })
            upsert(connection, m.company_domains, {
                "id": "verified-trigger-domain",
                "company_id": COMPANY_ID,
                "domain": EMPLOYER_DOMAIN,
                "confidence": 0.99,
                "verified": True,
                "verification_method": "VERIFIED_EXISTING_DOMAIN",
                "first_seen_at": "2026-12-20T00:00:00Z",
                "last_verified_at": "2026-12-20T00:00:00Z",
                "evidence": ["SYNTHETIC_VERIFIED_EMPLOYER_DOMAIN"],
            })
        app = create_app(
            store, "http://127.0.0.1:8090", root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        return {
            "store": store,
            "app": app,
            "profile": saved_profile,
            "profile_version": saved_profile["version"],
        }

    def add_tenant(self, store, provider, tenant, *, confidence=0.95,
                   evidence=("PUBLIC_API_BOARD",)):
        with store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": f"verified-trigger-tenant-{provider}",
                "company_id": COMPANY_ID,
                "provider": provider,
                "tenant_identifier": tenant,
                "organization_identifier": "",
                "board_identifier": "",
                "confidence": confidence,
                "evidence": list(evidence),
                "first_seen_at": "2026-12-20T00:00:00Z",
                "last_seen_at": "2026-12-20T00:00:00Z",
            })

    @contextmanager
    def redirect_to(self, target_url, calls, *, follow_target=True):
        def request_once(_client, url, _deadline):
            url = str(url)
            calls.append(url)
            if url == SOURCE_URL:
                return httpx.Response(
                    302,
                    headers={"location": target_url},
                    request=httpx.Request("GET", url),
                )
            if follow_target and url == target_url:
                return httpx.Response(
                    200,
                    html="<html><title>Verified Trigger Employer</title></html>",
                    request=httpx.Request("GET", url),
                )
            raise AssertionError(f"unexpected synthetic redirect request: {url}")

        with patch.object(RouteRedirectProbeClient, "_load_robots"), \
                patch.object(RouteRedirectProbeClient, "_robots_for", return_value=None), \
                patch.object(RouteRedirectProbeClient, "_request_once", request_once), \
                patch("services.company_discovery.public_client.MIN_REQUEST_INTERVAL", 0):
            yield calls

    def counts(self, store):
        with store.engine.connect() as connection:
            return {
                "routes": connection.execute(
                    select(func.count()).select_from(m.routes)
                ).scalar_one(),
                "intents": connection.execute(
                    select(func.count()).select_from(m.verified_route_discovery_intents)
                ).scalar_one(),
                "operations": connection.execute(
                    select(func.count()).select_from(m.operations)
                ).scalar_one(),
                "requests": connection.execute(
                    select(func.count()).select_from(m.company_discovery_requests)
                ).scalar_one(),
            }

    def operations(self, store):
        with store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.operations).where(m.operations.c.kind == "COMPANY_DISCOVER")
            ).mappings()]

    def test_approved_supported_adapters_reach_one_persisted_trigger_without_network(self):
        self.assertEqual(
            set(PROVIDER_CASES),
            set(COLLECTOR_PROVIDERS),
        )
        self.assertTrue(set(COLLECTOR_PROVIDERS).issubset(DISCOVERY_PROVIDERS))
        self.assertTrue(
            set(COLLECTOR_PROVIDERS).issubset(
                set(DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
            )
        )
        for provider, (tenant, target_url, collector_tenant) in PROVIDER_CASES.items():
            with self.subTest(provider=provider):
                fixture = self.make_fixture()
                store = fixture["store"]
                profile = fixture["profile"]
                profile_version = fixture["profile_version"]
                self.add_tenant(store, provider, tenant)
                calls = []
                request_id = f"verified-tenant-{provider}-redirect"
                route_path = (
                    f"/jobs/{JOB_ID}/routes/{SOURCE_ROUTE_ID}/save-verified-destination"
                )
                body = {
                    "profile_id": profile["id"],
                    "expected_profile_version": profile_version,
                    "request_id": request_id,
                }
                with self.redirect_to(target_url, calls), self.client(fixture) as client:
                    resolved = client.post(
                        f"/jobs/{JOB_ID}/routes/{SOURCE_ROUTE_ID}/resolve"
                    )
                    self.assertEqual(resolved.status_code, 200, resolved.text)
                    self.assertEqual(resolved.json()["status"], "RESOLVED_ATS_ROUTE")
                    self.assertEqual(resolved.json()["provider"], provider)
                    self.assertEqual(resolved.json()["tenant"], tenant)
                    self.assertEqual(self.counts(store), {
                        "routes": 1, "intents": 0, "operations": 0, "requests": 0,
                    })

                    saved = client.post(route_path, json=body)
                    self.assertEqual(saved.status_code, 201, saved.text)
                    self.assertTrue(saved.json()["created"])
                    route = saved.json()["route"]
                    self.assertEqual(route["provider"], provider)
                    self.assertEqual(route["tenant"], tenant)
                    self.assertEqual(route["url"], target_url)
                    self.assertEqual(route["authority"], "VERIFIED_ATS")
                    intent = saved.json()["verified_route_discovery_intent"]
                    self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
                    self.assertEqual(intent["provider"], provider)
                    self.assertEqual(intent["tenant"], tenant)
                    self.assertEqual(intent["job_id"], JOB_ID)
                    self.assertEqual(intent["source_route_id"], SOURCE_ROUTE_ID)
                    self.assertEqual(intent["revision"], 1)
                    self.assertFalse(intent["can_approve"])
                    self.assertIsNone(intent["operation_id"])
                    # Saved but unapproved intents never admit a trigger.
                    self.assertEqual(self.counts(store), {
                        "routes": 2, "intents": 1, "operations": 0, "requests": 0,
                    })

                    replay_save = client.post(route_path, json=body)
                    self.assertEqual(replay_save.status_code, 200, replay_save.text)
                    self.assertFalse(replay_save.json()["created"])
                    self.assertEqual(
                        replay_save.json()["verified_route_discovery_intent"]["id"],
                        intent["id"],
                    )
                    self.assertEqual(self.operations(store), [])

                    intent_path = (
                        f"/profiles/{profile['id']}/verified-route-discovery-intents/{request_id}"
                    )
                    readback = client.get(
                        intent_path, params={"expected_profile_version": profile_version},
                    )
                    self.assertEqual(readback.status_code, 200, readback.text)
                    self.assertTrue(readback.json()["can_approve"])
                    self.assertIsNone(readback.json()["outcome"])

                    approved = client.post(
                        intent_path + "/approve",
                        json={
                            "expected_profile_version": profile_version,
                            "revision": 1,
                        },
                    )
                    self.assertEqual(approved.status_code, 200, approved.text)
                    queued = approved.json()
                    self.assertEqual(queued["state"], "QUEUED")
                    self.assertEqual(queued["outcome"]["status"], "queued")
                    operation_id = queued["operation_id"]
                    self.assertIsInstance(operation_id, str)
                    self.assertTrue(operation_id)

                    replay = client.post(
                        intent_path + "/approve",
                        json={
                            "expected_profile_version": profile_version,
                            "revision": 1,
                        },
                    )
                    self.assertEqual(replay.status_code, 200, replay.text)
                    self.assertEqual(replay.json(), queued)

                self.assertEqual(set(calls), {SOURCE_URL, target_url})
                # /resolve, route save, and route-save replay each perform one
                # local source probe and one local destination probe.
                self.assertEqual(len(calls), 6)
                self.assertEqual(self.counts(store), {
                    "routes": 2, "intents": 1, "operations": 1, "requests": 0,
                })
                operations = self.operations(store)
                self.assertEqual(len(operations), 1)
                operation = operations[0]
                self.assertEqual(operation["id"], operation_id)
                self.assertEqual(operation["entity_id"], COMPANY_ID)
                self.assertEqual(operation["state"], "QUEUED")
                self.assertEqual(operation["params"]["trigger_reason"], "NEW_ATS_TENANT")
                self.assertEqual(
                    operation["params"]["verified_route_intent_id"], intent["id"],
                )
                self.assertEqual(
                    operation["params"]["discovery_request_id"], intent["id"],
                )
                self.assertEqual(operation["params"]["profile_id"], profile["id"])
                self.assertEqual(operation["params"]["profile_version"], profile_version)
                self.assertEqual(
                    operation["params"]["candidate"]["ats_provider"], provider,
                )
                self.assertEqual(
                    operation["params"]["candidate"]["ats_tenant"], tenant,
                )
                self.assertEqual(
                    operation["params"]["candidate"]["application_url"], target_url,
                )
                with store.engine.connect() as connection:
                    intent_row = connection.execute(select(
                        m.verified_route_discovery_intents,
                    ).where(
                        m.verified_route_discovery_intents.c.id == intent["id"],
                    )).mappings().one()
                    approvals = connection.execute(select(func.count()).select_from(m.audit).where(
                        m.audit.c.action == "VERIFIED_ROUTE_DISCOVERY_INTENT_APPROVED",
                        m.audit.c.entity_id == intent["id"],
                    )).scalar_one()
                self.assertEqual(intent_row["state"], "QUEUED")
                self.assertEqual(intent_row["operation_id"], operation_id)
                self.assertEqual(intent_row["revision"], 2)
                self.assertEqual(approvals, 1)

                # The persisted operation passes the real worker claim and
                # typed-route authorization path without opening a provider client.
                from services.company_discovery.requests import authorize_discovery_request
                from workers.operations import claim
                claimed = claim(store, operation_id)
                self.assertIsNotNone(claimed)
                with store.engine.connect() as connection:
                    authorization = authorize_discovery_request(
                        store, claimed, connection=connection,
                    )
                self.assertEqual(authorization["authorization"], "VERIFIED_ROUTE_TENANT")
                self.assertEqual(authorization["operation_id"], operation_id)
                self.assertEqual(authorization["provider"], provider)
                self.assertEqual(authorization["tenant"], collector_tenant)
                self.assertIsNone(authorization["enrollment_receipt"])
                self.assertEqual(self.counts(store), {
                    "routes": 2, "intents": 1, "operations": 1, "requests": 0,
                })

    def client(self, fixture):
        return TestClient(fixture["app"])

    def test_unknown_tenant_redirect_is_refused_without_provider_fetch_or_trigger(self):
        fixture = self.make_fixture()
        store = fixture["store"]
        profile = fixture["profile"]
        profile_version = fixture["profile_version"]
        self.add_tenant(store, "recruitee", "routesave")
        unknown_target = "https://other.recruitee.com/o/platform-engineer"
        calls = []
        with self.redirect_to(unknown_target, calls, follow_target=False), \
                self.client(fixture) as client:
            response = client.post(
                f"/jobs/{JOB_ID}/routes/{SOURCE_ROUTE_ID}/save-verified-destination",
                json={
                    "profile_id": profile["id"],
                    "expected_profile_version": profile_version,
                    "request_id": "unknown-tenant-redirect",
                },
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "ROUTE_DESTINATION_NOT_VERIFIED")
        # The denied destination was never fetched; the only synthetic request
        # was the bounded probe of the saved aggregator URL.
        self.assertEqual(calls, [SOURCE_URL])
        self.assertNotIn(unknown_target, calls)
        self.assertEqual(self.counts(store), {
            "routes": 1, "intents": 0, "operations": 0, "requests": 0,
        })
        self.assertEqual(self.operations(store), [])

    def test_unapproved_or_unverified_tenants_cannot_admit_a_trigger(self):
        # Unverified tenant evidence: the resolver cannot qualify the destination,
        # so route save is refused before any intent or queue admission.
        fixture = self.make_fixture()
        store = fixture["store"]
        profile = fixture["profile"]
        profile_version = fixture["profile_version"]
        self.add_tenant(store, "recruitee", "routesave", confidence=0.5, evidence=())
        target = PROVIDER_CASES["recruitee"][1]
        calls = []
        with self.redirect_to(target, calls, follow_target=False), \
                self.client(fixture) as client:
            refused = client.post(
                f"/jobs/{JOB_ID}/routes/{SOURCE_ROUTE_ID}/save-verified-destination",
                json={
                    "profile_id": profile["id"],
                    "expected_profile_version": profile_version,
                    "request_id": "unverified-tenant-redirect",
                },
            )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()["detail"], "ROUTE_DESTINATION_NOT_VERIFIED")
        self.assertEqual(calls, [SOURCE_URL])
        self.assertEqual(self.counts(store), {
            "routes": 1, "intents": 0, "operations": 0, "requests": 0,
        })

        # Collectorless provider: a verified tenant persists review-only state,
        # but approval is refused and never admits a NEW_ATS_TENANT operation.
        for provider, tenant, target_url in (
            ("ashby", "routesave", "https://jobs.ashbyhq.com/routesave/job-77"),
            ("jobvite", "routesave", "https://jobs.jobvite.com/routesave/job/77"),
            ("workday", "routesave", "https://routesave.wd5.myworkdayjobs.com/en-US/External"),
        ):
            with self.subTest(provider=provider):
                fixture = self.make_fixture()
                store = fixture["store"]
                profile = fixture["profile"]
                profile_version = fixture["profile_version"]
                self.assertNotIn(provider, COLLECTOR_PROVIDERS)
                self.add_tenant(store, provider, tenant)
                calls = []
                request_id = f"collectorless-{provider}-redirect"
                with self.redirect_to(target_url, calls), \
                        self.client(fixture) as client:
                    saved = client.post(
                        f"/jobs/{JOB_ID}/routes/{SOURCE_ROUTE_ID}/save-verified-destination",
                        json={
                            "profile_id": profile["id"],
                            "expected_profile_version": profile_version,
                            "request_id": request_id,
                        },
                    )
                    self.assertEqual(saved.status_code, 201, saved.text)
                    intent = saved.json()["verified_route_discovery_intent"]
                    self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
                    self.assertFalse(intent["can_approve"])
                    self.assertIsNone(intent["operation_id"])
                    self.assertEqual(self.operations(store), [])
                    refused = client.post(
                        f"/profiles/{profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}/approve",
                        json={
                            "expected_profile_version": profile_version,
                            "revision": 1,
                        },
                    )
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual(
                        refused.json()["detail"],
                        "VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED",
                    )
                self.assertEqual(set(calls), {SOURCE_URL, target_url})
                self.assertEqual(self.counts(store), {
                    "routes": 2, "intents": 1, "operations": 0, "requests": 0,
                })
                with store.engine.connect() as connection:
                    intent_row = connection.execute(select(
                        m.verified_route_discovery_intents,
                    ).where(
                        m.verified_route_discovery_intents.c.id == intent["id"],
                    )).mappings().one()
                self.assertEqual(intent_row["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertIsNone(intent_row["operation_id"])


if __name__ == "__main__":
    unittest.main()
