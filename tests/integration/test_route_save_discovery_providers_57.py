"""MJ-REQ-056 NEW_ATS_TENANT producer for verified ATS route-save providers.

Synthetic fixtures only. The redirect resolver is mocked and socket egress is
patched to fail, so no live external request can occur.
"""
import copy
import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.verified_route_intents import (
    COLLECTOR_PROVIDERS,
    DISCOVERY_PROVIDERS,
)
from tests.integration.test_spine import PROFILE


NEW_PROVIDERS = (
    "ashby", "workable", "smartrecruiters", "jobvite", "workday", "recruitee",
)
COLLECTORLESS_PROVIDERS = (
    "ashby", "smartrecruiters", "jobvite", "workday", "recruitee",
)
ROUTE_FIELDS = ("id", "job_id", "company_id", "provider", "tenant", "requisition", "url")


class RouteSaveDiscoveryProvider57Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-route-provider-57-")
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
                "id": "route-save-match",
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
        for target, message in ((socket.create_connection, "socket"), (socket.getaddrinfo, "DNS")):
            guard = patch.object(socket, target.__name__,
                                 side_effect=AssertionError(f"route save attempted {message}"))
            guard.start()
            self.addCleanup(guard.stop)

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def client(self):
        return TestClient(self.app)

    def path(self):
        return ("/jobs/route-save-job/routes/route-save-aggregator/"
                "save-verified-destination")

    def add_tenant(self, provider, *, tenant="routesave", tenant_id=None,
                   confidence=0.95, evidence=("PUBLIC_API_BOARD",),
                   organization="", board=""):
        with self.store.engine.begin() as connection:
            upsert(connection, m.company_ats_tenants, {
                "id": tenant_id or f"route-save-tenant-{provider}",
                "company_id": "route-save-company", "provider": provider,
                "tenant_identifier": tenant,
                "organization_identifier": organization,
                "board_identifier": board,
                "confidence": confidence, "evidence": list(evidence),
                "first_seen_at": "2026-10-09T00:00:00Z",
                "last_seen_at": "2026-10-09T00:00:00Z",
            })

    def result(self, provider, *, candidate_url=None):
        host = {
            "greenhouse": "boards.greenhouse.io",
            "ashby": "jobs.ashbyhq.com",
            "workable": "apply.workable.com",
            "smartrecruiters": "jobs.smartrecruiters.com",
            "jobvite": "jobs.jobvite.com",
            "workday": "routesave.myworkdayjobs.com",
            "recruitee": "routesave.recruitee.com",
            "icims": "jobs.icims.com",
        }[provider]
        return {
            "status": "RESOLVED_ATS_ROUTE",
            "candidate_url": candidate_url or f"https://{host}/routesave/jobs/77",
            "provider": provider, "tenant": "routesave",
        }

    def save(self, result, *, body=None, legacy=False):
        with patch("apps.api.main.resolve_aggregator_redirect", return_value=result) as resolver:
            with self.client() as client:
                response = client.post(self.path(), json=None if legacy else body)
            resolver.assert_called_once()
        return response

    def intent_rows(self):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.verified_route_discovery_intents)).mappings()]

    def route_record(self, route_id):
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.routes).where(
                m.routes.c.id == route_id)).mappings().one()
        return {key: row[key] for key in ROUTE_FIELDS}

    def audit_rows(self, action):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.action == action)).mappings()]

    def operation_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.operations)).mappings().all())

    def route_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.routes)).mappings().all())

    def fingerprint(self, *, provider, tenant, snapshot):
        payload = {
            "schema": 1, "trigger": "NEW_ATS_TENANT",
            "profile_id": self.profile["id"],
            "profile_version": self.profile_version,
            "job_id": "route-save-job", "company_id": "route-save-company",
            "provider": provider, "tenant": tenant, "route_snapshot": snapshot,
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def create_intent_direct(self, *, request_id, destination_route_id, resolver_result):
        from services.company_discovery.verified_route_intents import (
            create_verified_route_discovery_intent,
        )
        with self.store.engine.begin() as connection:
            return create_verified_route_discovery_intent(
                connection, self.store, profile_id=self.profile["id"],
                profile_version=self.profile_version,
                job_id="route-save-job", source_route_id="route-save-aggregator",
                destination_route_id=destination_route_id,
                resolver_result=resolver_result, request_id=request_id,
            )

    def test_verified_route_providers_persist_exact_reviewed_intent_provenance(self):
        self.assertEqual(COLLECTOR_PROVIDERS, {"greenhouse", "lever", "workable"})
        self.assertEqual(DISCOVERY_PROVIDERS, {
            "greenhouse", "lever", "ashby", "workable",
            "smartrecruiters", "jobvite", "workday", "recruitee",
        })
        source = self.route_record("route-save-aggregator")
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                request_id = f"provider-{provider}-intent"
                result = self.result(provider)
                saved = self.save(result, body={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": request_id,
                })
                self.assertEqual(saved.status_code, 201, saved.text)
                self.assertTrue(saved.json()["created"])
                route = saved.json()["route"]
                self.assertEqual(route["provider"], provider)
                self.assertEqual(route["tenant"], "routesave")
                self.assertEqual(route["url"], result["candidate_url"])
                self.assertEqual(route["authority"], "VERIFIED_ATS")
                intent = saved.json()["verified_route_discovery_intent"]
                self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertEqual(intent["provider"], provider)
                self.assertEqual(intent["tenant"], "routesave")
                self.assertEqual(intent["profile_id"], self.profile["id"])
                self.assertEqual(intent["profile_version"], self.profile_version)
                self.assertEqual(intent["job_id"], "route-save-job")
                self.assertEqual(intent["company_id"], "route-save-company")
                self.assertEqual(intent["source_route_id"], "route-save-aggregator")
                self.assertEqual(intent["destination_route_id"], route["id"])
                self.assertEqual(intent["request_id"], request_id)
                self.assertEqual(intent["revision"], 1)
                self.assertIsNone(intent["operation_id"])
                self.assertFalse(intent["can_approve"])

                row = next(item for item in self.intent_rows()
                           if item["id"] == intent["id"])
                destination = self.route_record(route["id"])
                expected_snapshot = {"source": source, "destination": destination}
                self.assertEqual(row["route_snapshot"], expected_snapshot)
                self.assertEqual(row["provider"], provider)
                self.assertEqual(row["tenant"], "routesave")
                self.assertEqual(row["fingerprint"], self.fingerprint(
                    provider=provider, tenant="routesave", snapshot=expected_snapshot,
                ))
                self.assertEqual(row["origin_snapshot"], None)
                self.assertEqual(row["operation_id"], None)

                audits = [event for event in self.audit_rows(
                    "VERIFIED_ROUTE_DISCOVERY_INTENT_CREATED",
                ) if event["payload"].get("intent_id") == intent["id"]]
                self.assertEqual(len(audits), 1)
                self.assertEqual(audits[0]["entity_id"], intent["id"])
                self.assertEqual(audits[0]["payload"], {
                    "intent_id": intent["id"], "request_id": request_id,
                    "profile_id": self.profile["id"],
                    "profile_version": self.profile_version,
                    "job_id": "route-save-job", "company_id": "route-save-company",
                    "fingerprint": row["fingerprint"],
                    "route_snapshot": expected_snapshot,
                })
                self.assertEqual(self.operation_count(), 0)

                with self.client() as client:
                    readback = client.get(
                        f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}",
                        params={"expected_profile_version": self.profile_version},
                    )
                    listed = client.get(
                        f"/profiles/{self.profile['id']}/jobs/route-save-job/routes/"
                        "route-save-aggregator/verified-route-discovery-intents",
                        params={"expected_profile_version": self.profile_version},
                    )
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertEqual(readback.json()["provider"], provider)
                self.assertEqual(readback.json()["tenant"], "routesave")
                self.assertEqual(
                    readback.json()["can_approve"], provider in COLLECTOR_PROVIDERS,
                )
                self.assertIsNone(readback.json()["outcome"])
                self.assertEqual(listed.status_code, 200, listed.text)
                self.assertEqual(
                    [item["id"] for item in listed.json() if item["id"] == intent["id"]],
                    [intent["id"]],
                )

                with self.client() as client:
                    approve = None
                    if provider not in COLLECTOR_PROVIDERS:
                        approve = client.post(
                            f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                            f"{request_id}/approve",
                            json={"expected_profile_version": self.profile_version,
                                  "revision": 1},
                        )
                    dismiss = client.post(
                        f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}/dismiss",
                        json={"expected_profile_version": self.profile_version, "revision": 1},
                    )
                    dismiss_replay = client.post(
                        f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"{request_id}/dismiss",
                        json={"expected_profile_version": self.profile_version, "revision": 1},
                    )
                if approve is not None:
                    self.assertEqual(approve.status_code, 409, approve.text)
                    self.assertEqual(approve.json()["detail"],
                                     "VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED")
                self.assertEqual(dismiss.status_code, 200, dismiss.text)
                self.assertEqual(dismiss.json()["state"], "DISMISSED")
                self.assertEqual(dismiss.json()["revision"], 2)
                self.assertEqual(dismiss_replay.json(), dismiss.json())
                final = next(item for item in self.intent_rows()
                             if item["id"] == intent["id"])
                self.assertEqual(final["state"], "DISMISSED")
                self.assertEqual(final["revision"], 2)
                self.assertIsNone(final["operation_id"])
                self.assertEqual(self.operation_count(), 0)

    def test_new_provider_route_save_replay_is_idempotent(self):
        self.add_tenant("ashby")
        result = self.result("ashby")
        body = {"profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "ashby-replay-intent"}
        first = self.save(result, body=body)
        replay = self.save(result, body=body)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertFalse(replay.json()["created"])
        self.assertEqual(replay.json()["route"]["id"], first.json()["route"]["id"])
        self.assertEqual(
            replay.json()["verified_route_discovery_intent"]["id"],
            first.json()["verified_route_discovery_intent"]["id"],
        )
        self.assertEqual(len(self.intent_rows()), 1)
        self.assertEqual(self.operation_count(), 0)

    def test_unknown_and_structurally_unqualified_providers_create_no_intent(self):
        direct = self.create_intent_direct(
            request_id="unknown-provider",
            destination_route_id="unknown-route",
            resolver_result={
                "status": "RESOLVED_ATS_ROUTE",
                "candidate_url": "https://unknown.example/jobs/77",
                "provider": "unknown-ats", "tenant": "routesave",
            },
        )
        self.assertEqual(direct, {"status": "UNSUPPORTED_PROVIDER", "intent": None})

        # iCIMS is a shared-host provider without structural tenant identity in
        # the redirect resolver. Its route still saves, without a discovery intent.
        self.add_tenant("icims")
        response = self.save(self.result("icims"), body={
            "profile_id": self.profile["id"],
            "expected_profile_version": self.profile_version,
            "request_id": "icims-route-only",
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["verified_route_discovery_intent"],
                         {"status": "UNSUPPORTED_PROVIDER", "intent": None})
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.audit_rows("VERIFIED_ROUTE_DISCOVERY_INTENT_CREATED"), [])
        self.assertEqual(self.operation_count(), 0)

    def test_structural_url_tenant_mismatch_is_refused_for_each_new_provider(self):
        wrong_urls = {
            "ashby": "https://jobs.ashbyhq.com/other/jobs/77",
            "workable": "https://apply.workable.com/other/jobs/77",
            "smartrecruiters": "https://jobs.smartrecruiters.com/other/jobs/77",
            "jobvite": "https://jobs.jobvite.com/other/jobs/77",
            "workday": "https://other.myworkdayjobs.com/routesave/jobs/77",
            "recruitee": "https://other.recruitee.com/routesave/jobs/77",
        }
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                result = self.result(provider, candidate_url=wrong_urls[provider])
                route_save = self.save(result, legacy=True)
                self.assertEqual(route_save.status_code, 201, route_save.text)
                with self.assertRaisesRegex(
                    ValueError, "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
                ):
                    self.create_intent_direct(
                        request_id=f"wrong-url-{provider}",
                        destination_route_id=route_save.json()["route"]["id"],
                        resolver_result=result,
                    )
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.operation_count(), 0)

    def test_typed_save_url_tenant_mismatch_rolls_back_route_and_intent(self):
        self.add_tenant("ashby")
        response = self.save(
            self.result("ashby", candidate_url="https://jobs.ashbyhq.com/other/jobs/77"),
            body={
                "profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "ashby-wrong-url-typed",
            },
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED")
        self.assertEqual(self.route_count(), 1)
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.audit_rows("APPLICATION_ROUTE_DESTINATION_SAVED"), [])
        self.assertEqual(self.audit_rows("VERIFIED_ROUTE_DISCOVERY_INTENT_CREATED"), [])
        self.assertEqual(self.operation_count(), 0)

    def test_resolver_result_mismatch_is_refused_for_each_new_provider(self):
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                result = self.result(provider)
                legacy = self.save(result, legacy=True)
                self.assertEqual(legacy.status_code, 201, legacy.text)
                destination_route_id = legacy.json()["route"]["id"]
                wrong_result = {
                    **result,
                    "candidate_url": result["candidate_url"].replace("/jobs/77", "/jobs/78"),
                }
                with self.assertRaisesRegex(
                    ValueError, "VERIFIED_ROUTE_DISCOVERY_RESULT_CHANGED",
                ):
                    self.create_intent_direct(
                        request_id=f"wrong-result-{provider}",
                        destination_route_id=destination_route_id,
                        resolver_result=wrong_result,
                    )
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.operation_count(), 0)

    def test_resolver_result_tenant_and_provider_mismatch_is_refused(self):
        self.add_tenant("ashby")
        result = self.result("ashby")
        legacy = self.save(result, legacy=True)
        destination_route_id = legacy.json()["route"]["id"]
        for field, value in (("tenant", "other-tenant"), ("provider", "workable")):
            with self.subTest(field=field):
                with self.assertRaisesRegex(
                    ValueError, "VERIFIED_ROUTE_DISCOVERY_RESULT_CHANGED",
                ):
                    self.create_intent_direct(
                        request_id=f"wrong-{field}-intent",
                        destination_route_id=destination_route_id,
                        resolver_result={**result, field: value},
                    )
        self.assertEqual(self.intent_rows(), [])

    def test_ambiguous_tenant_evidence_refuses_intent_for_each_new_provider(self):
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                result = self.result(provider)
                legacy = self.save(result, legacy=True)
                self.assertEqual(legacy.status_code, 201, legacy.text)
                self.add_tenant(
                    provider, tenant_id=f"route-save-tenant-{provider}-ambiguous",
                    organization="second-organization",
                )
                with self.assertRaisesRegex(
                    ValueError, "VERIFIED_ROUTE_DISCOVERY_TENANT_CHANGED",
                ):
                    self.create_intent_direct(
                        request_id=f"ambiguous-{provider}",
                        destination_route_id=legacy.json()["route"]["id"],
                        resolver_result=result,
                    )
                with self.store.engine.begin() as connection:
                    connection.execute(m.company_ats_tenants.delete().where(
                        m.company_ats_tenants.c.id
                        == f"route-save-tenant-{provider}-ambiguous",
                    ))
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.operation_count(), 0)

    def test_unverified_tenant_evidence_refuses_intent_for_each_new_provider(self):
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                result = self.result(provider)
                legacy = self.save(result, legacy=True)
                self.assertEqual(legacy.status_code, 201, legacy.text)
                destination_route_id = legacy.json()["route"]["id"]
                for values in (
                    {"confidence": 0.5, "evidence": ["PUBLIC_API_BOARD"]},
                    {"confidence": 0.95, "evidence": []},
                ):
                    with self.store.engine.begin() as connection:
                        connection.execute(update(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.id == f"route-save-tenant-{provider}",
                        ).values(**values))
                    with self.assertRaisesRegex(
                        ValueError, "VERIFIED_ROUTE_DISCOVERY_DESTINATION_UNVERIFIED",
                    ):
                        self.create_intent_direct(
                            request_id=f"unverified-{provider}",
                            destination_route_id=destination_route_id,
                            resolver_result=result,
                        )
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.id == f"route-save-tenant-{provider}",
                    ).values(confidence=0.95, evidence=["PUBLIC_API_BOARD"]))
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.operation_count(), 0)

    def test_new_provider_intent_requires_verified_origin_before_approval(self):
        self.add_tenant("ashby")
        with self.store.engine.begin() as connection:
            connection.execute(m.company_domains.delete().where(
                m.company_domains.c.company_id == "route-save-company",
            ))
        saved = self.save(self.result("ashby"), body={
            "profile_id": self.profile["id"],
            "expected_profile_version": self.profile_version,
            "request_id": "ashby-unproven-origin",
        })
        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertEqual(saved.json()["verified_route_discovery_intent"]["state"],
                         "NEEDS_ORIGIN_REVIEW")
        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "ashby-unproven-origin",
                params={"expected_profile_version": self.profile_version},
            )
            approve = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "ashby-unproven-origin/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertFalse(readback.json()["can_approve"])
        self.assertEqual(approve.status_code, 409, approve.text)
        self.assertEqual(approve.json()["detail"],
                         "VERIFIED_ROUTE_DISCOVERY_EMPLOYER_ORIGIN_UNPROVEN")
        self.assertEqual(len(self.intent_rows()), 1)
        self.assertEqual(self.operation_count(), 0)

    def test_disabled_policy_and_below_threshold_keep_route_save_without_new_intent(self):
        self.add_tenant("ashby")
        for index, (preference, label) in enumerate((
            ({"company_discovery_enabled": False, "minimum_match_for_discovery": 60}, "disabled"),
            ({"company_discovery_enabled": True, "minimum_match_for_discovery": 95,
              "priority_match_for_discovery": 100}, "below-threshold"),
        )):
            with self.subTest(label=label):
                profile = self.store.profile(self.profile["id"])
                profile["preferences"].setdefault("company_discovery", {})
                profile["preferences"]["company_discovery"].update(preference)
                self.profile_version = self.store.save_profile(
                    profile, expected_version=self.profile_version,
                    require_expected_version=True,
                )
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.matches).where(
                        m.matches.c.job_id == "route-save-job",
                        m.matches.c.profile_id == self.profile["id"],
                    ).values(profile_version=self.profile_version))
                result = self.result(
                    "ashby",
                    candidate_url=f"https://jobs.ashbyhq.com/routesave/jobs/{77 + index}",
                )
                saved = self.save(result, body={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": f"gated-{label}",
                })
                self.assertEqual(saved.status_code, 201, saved.text)
                self.assertTrue(saved.json()["created"])
                self.assertIsNone(saved.json()["verified_route_discovery_intent"])
        self.assertEqual(self.intent_rows(), [])
        self.assertEqual(self.operation_count(), 0)

    def test_collectorless_tenants_are_review_only_and_do_not_count_as_queued(self):
        # MJ-REQ-056 trigger text says queue discovery on an ATS redirect without
        # qualifying provider support. Without a bounded collector there is no
        # safe executable queue entry, so these tenants stay NEEDS_ORIGIN_REVIEW
        # with no operation and cannot approve; this is an unmet gap, not a queue.
        # Workable has a bounded collector and is covered by the collector-backed
        # queue test below; Recruitee is discovery-only here and remains in this set.
        self.assertEqual(
            set(COLLECTORLESS_PROVIDERS),
            DISCOVERY_PROVIDERS - COLLECTOR_PROVIDERS,
        )
        self.assertNotIn("workable", COLLECTORLESS_PROVIDERS)
        for provider in COLLECTORLESS_PROVIDERS:
            with self.subTest(provider=provider):
                self.add_tenant(provider)
                saved = self.save(self.result(provider), body={
                    "profile_id": self.profile["id"],
                    "expected_profile_version": self.profile_version,
                    "request_id": f"collectorless-{provider}",
                })
                self.assertEqual(saved.status_code, 201, saved.text)
                intent = saved.json()["verified_route_discovery_intent"]
                self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertFalse(intent["can_approve"])
                self.assertIsNone(intent["operation_id"])
                with self.client() as client:
                    readback = client.get(
                        f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"collectorless-{provider}",
                        params={"expected_profile_version": self.profile_version},
                    )
                    approve = client.post(
                        f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                        f"collectorless-{provider}/approve",
                        json={"expected_profile_version": self.profile_version, "revision": 1},
                    )
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertFalse(readback.json()["can_approve"])
                self.assertIsNone(readback.json()["outcome"])
                self.assertEqual(approve.status_code, 409, approve.text)
                self.assertEqual(approve.json()["detail"],
                                 "VERIFIED_ROUTE_DISCOVERY_PROVIDER_UNSUPPORTED")
                row = next(item for item in self.intent_rows() if item["id"] == intent["id"])
                self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")
                self.assertEqual(row["revision"], 1)
                self.assertIsNone(row["operation_id"])
                with self.store.engine.connect() as connection:
                    self.assertEqual(connection.execute(select(m.operations)).mappings().all(), [])
                    self.assertEqual(connection.execute(select(m.company_sources)).mappings().all(), [])
                    self.assertEqual(connection.execute(select(m.job_sources)).mappings().all(), [])

    def test_collector_supported_approval_queues_new_ats_tenant_operation(self):
        self.add_tenant("greenhouse")
        saved = self.save(self.result("greenhouse", candidate_url=(
            "https://boards.greenhouse.io/routesave/jobs/77")), body={
                "profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "collector-backed-queue",
            })
        self.assertEqual(saved.status_code, 201, saved.text)
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertIsNone(intent["operation_id"])
        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "collector-backed-queue",
                params={"expected_profile_version": self.profile_version},
            )
            approve = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "collector-backed-queue/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertTrue(readback.json()["can_approve"])
        self.assertEqual(approve.status_code, 200, approve.text)
        queued = approve.json()
        self.assertEqual(queued["state"], "QUEUED")
        self.assertIsNotNone(queued["operation_id"])
        self.assertEqual(queued["outcome"]["status"], "queued")
        with self.store.engine.connect() as connection:
            operations = [dict(row) for row in connection.execute(
                select(m.operations)).mappings()]
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["id"], queued["operation_id"])
        self.assertEqual(operations[0]["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(operations[0]["params"]["verified_route_intent_id"], intent["id"])
        self.assertEqual(operations[0]["params"]["candidate"]["ats_provider"], "greenhouse")
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources)).mappings().all(), [])
        with self.client() as client:
            replay = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "collector-backed-queue/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["operation_id"], queued["operation_id"])
        self.assertEqual(self.operation_count(), 1)

    def test_workable_collector_approval_queues_new_ats_tenant_operation(self):
        self.add_tenant("workable")
        saved = self.save(self.result("workable", candidate_url=(
            "https://apply.workable.com/routesave/j/abc123")), body={
                "profile_id": self.profile["id"],
                "expected_profile_version": self.profile_version,
                "request_id": "workable-collector-backed-queue",
            })
        self.assertEqual(saved.status_code, 201, saved.text)
        intent = saved.json()["verified_route_discovery_intent"]
        self.assertEqual(intent["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(intent["provider"], "workable")
        self.assertEqual(intent["tenant"], "routesave")
        self.assertIsNone(intent["operation_id"])
        with self.client() as client:
            readback = client.get(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "workable-collector-backed-queue",
                params={"expected_profile_version": self.profile_version},
            )
            approve = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "workable-collector-backed-queue/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertTrue(readback.json()["can_approve"])
        self.assertEqual(approve.status_code, 200, approve.text)
        queued = approve.json()
        self.assertEqual(queued["state"], "QUEUED")
        self.assertIsNotNone(queued["operation_id"])
        self.assertEqual(queued["outcome"]["status"], "queued")
        with self.store.engine.connect() as connection:
            operations = [dict(row) for row in connection.execute(
                select(m.operations)).mappings()]
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["id"], queued["operation_id"])
        self.assertEqual(operations[0]["params"]["trigger_reason"], "NEW_ATS_TENANT")
        self.assertEqual(operations[0]["params"]["verified_route_intent_id"], intent["id"])
        self.assertEqual(operations[0]["params"]["candidate"]["ats_provider"], "workable")
        self.assertEqual(operations[0]["params"]["candidate"]["ats_tenant"], "routesave")
        self.assertEqual(
            operations[0]["params"]["candidate"]["application_url"],
            "https://apply.workable.com/routesave/j/abc123",
        )
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.company_sources)).mappings().all(), [])
        with self.client() as client:
            replay = client.post(
                f"/profiles/{self.profile['id']}/verified-route-discovery-intents/"
                "workable-collector-backed-queue/approve",
                json={"expected_profile_version": self.profile_version, "revision": 1},
            )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["operation_id"], queued["operation_id"])
        self.assertEqual(self.operation_count(), 1)


if __name__ == "__main__":
    unittest.main()
