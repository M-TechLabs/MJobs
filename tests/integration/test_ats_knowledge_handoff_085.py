"""Focused verification of persisted ATS discovery knowledge in application routing (#85 / MJ-REQ-084)."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.applications.knowledge import application_adapter_knowledge
from services.company_discovery.sources import register_ats_tenant
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class AtsKnowledgeHandoff085Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        with self.store.engine.begin() as conn:
            upsert(conn, m.companies, {"id": "company", "name": "Acme Corp", "domain": ""})
            upsert(conn, m.companies, {"id": "other", "name": "Acme Corp", "domain": ""})
            self._seed_job_with_routes(conn, "job-1", "REQ-1")

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    @staticmethod
    def _seed_job_with_routes(conn, job_id, requisition):
        upsert(conn, m.jobs, {
            "id": job_id,
            "company_id": "company",
            "requisition": requisition,
            "title": "Systems Engineer",
            "description": "Responsibilities: Manage Python infrastructure.",
            "skills": ["Python"],
            "location": "Remote",
            "remote_type": "REMOTE",
        })
        upsert(conn, m.routes, {
            "id": f"{job_id}-agg",
            "job_id": job_id,
            "company_id": "company",
            "provider": "rss",
            "tenant": "board",
            "requisition": requisition,
            "url": f"https://board.example/jobs/{requisition}",
        })
        upsert(conn, m.routes, {
            "id": f"{job_id}-ats",
            "job_id": job_id,
            "company_id": "company",
            "provider": "greenhouse",
            "tenant": "acme",
            "requisition": requisition,
            "url": "https://boards.greenhouse.io/acme/jobs/1",
        })

    def _prepare_no_network(self, job_id="job-1"):
        with patch("httpx.Client.get", side_effect=AssertionError("No network")), \
                patch("services.ats_detection.detector.detect_ats",
                      side_effect=AssertionError("No rediscovery")):
            return prepare(self.store, job_id, "fixture", self.root)

    def test_trusted_persisted_ats_knowledge_changes_routing_decision_without_rediscovery(self):
        baseline_app_id = self._prepare_no_network("job-1")
        self.assertEqual(self.store.application(baseline_app_id)["route_id"], "job-1-agg")

        tenant = register_ats_tenant(
            self.store,
            "company",
            provider="greenhouse",
            tenant_identifier="acme",
            confidence=0.95,
            evidence=["PUBLIC_API_BOARD"],
        )
        with self.store.engine.begin() as conn:
            self._seed_job_with_routes(conn, "job-2", "REQ-2")

        routed_app_id = self._prepare_no_network("job-2")
        self.assertEqual(self.store.application(routed_app_id)["route_id"], "job-2-ats")

        with TestClient(create_app(self.store, "http://127.0.0.1:8090", self.root)) as client:
            app_detail = client.get(f"/profiles/fixture/applications/{routed_app_id}").json()
            routes_detail = client.get("/jobs/job-2/routes").json()

        self.assertEqual(app_detail["route_id"], "job-2-ats")
        self.assertEqual(app_detail["adapter_knowledge"]["basis"], "ROUTE_AND_DISCOVERY")
        self.assertEqual(app_detail["adapter_knowledge"]["ats_tenant_id"], tenant["id"])
        self.assertEqual(app_detail["adapter_knowledge"]["provider"], "greenhouse")
        self.assertEqual(app_detail["adapter_knowledge"]["adapter_status"], "UNSUPPORTED")
        self.assertIsNone(app_detail["adapter_knowledge"]["adapter_key"])
        self.assertFalse(app_detail["adapter_knowledge"]["external_submission_enabled"])
        self.assertEqual(
            routes_detail["all_options"][0]["preferred_route"]["id"],
            "job-2-ats",
        )
        self.assertEqual(
            routes_detail["all_options"][0]["preferred_route"]["authority"],
            "VERIFIED_ATS",
        )

    def test_mismatched_company_or_tenant_binding_stays_advisory_and_does_not_reroute(self):
        # Another company with the same display name must not qualify this job's ATS route.
        register_ats_tenant(
            self.store,
            "other",
            provider="greenhouse",
            tenant_identifier="acme",
            confidence=0.97,
            evidence=["PUBLIC_API_BOARD"],
        )
        # Same company, but different discovered tenant identifier than the route's tenant/URL.
        register_ats_tenant(
            self.store,
            "company",
            provider="greenhouse",
            tenant_identifier="different-board",
            confidence=0.97,
            evidence=["PUBLIC_API_BOARD"],
        )

        app_id = self._prepare_no_network("job-1")
        self.assertEqual(self.store.application(app_id)["route_id"], "job-1-agg")

        with self.store.engine.connect() as conn:
            agg_knowledge = application_adapter_knowledge(conn, "job-1-agg", operation_mode="PERSONAL")
            ats_knowledge = application_adapter_knowledge(conn, "job-1-ats", operation_mode="PERSONAL")
        self.assertEqual(agg_knowledge["basis"], "COMPANY_DISCOVERY")
        self.assertEqual(agg_knowledge["provider"], "greenhouse")
        self.assertEqual(agg_knowledge["tenant_identifier"], "different-board")
        self.assertEqual(agg_knowledge["adapter_status"], "UNSUPPORTED")
        self.assertIsNone(agg_knowledge["adapter_key"])
        self.assertFalse(agg_knowledge["external_submission_enabled"])

        self.assertEqual(ats_knowledge["basis"], "ROUTE")
        self.assertEqual(ats_knowledge["provider"], "greenhouse")
        self.assertEqual(ats_knowledge["tenant_identifier"], "acme")
        self.assertIsNone(ats_knowledge["ats_tenant_id"])
        self.assertEqual(ats_knowledge["candidates"], [])
        self.assertEqual(ats_knowledge["adapter_status"], "UNSUPPORTED")
        self.assertIsNone(ats_knowledge["adapter_key"])
        self.assertFalse(ats_knowledge["external_submission_enabled"])

    def test_low_confidence_binding_stays_advisory_and_does_not_reroute(self):
        tenant = register_ats_tenant(
            self.store,
            "company",
            provider="greenhouse",
            tenant_identifier="acme",
            confidence=0.95,
            evidence=["PUBLIC_API_BOARD"],
        )
        with self.store.engine.begin() as conn:
            conn.execute(
                update(m.company_ats_tenants)
                .where(m.company_ats_tenants.c.id == tenant["id"])
                .values(confidence=0.45)
            )

        app_id = self._prepare_no_network("job-1")
        self.assertEqual(self.store.application(app_id)["route_id"], "job-1-agg")

        with self.store.engine.connect() as conn:
            agg_knowledge = application_adapter_knowledge(conn, "job-1-agg", operation_mode="PERSONAL")
        self.assertEqual(agg_knowledge["basis"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(agg_knowledge["adapter_status"], "REVIEW_REQUIRED")
        self.assertIsNone(agg_knowledge["provider"])
        self.assertIsNone(agg_knowledge["adapter_key"])
        self.assertFalse(agg_knowledge["external_submission_enabled"])


if __name__ == "__main__":
    unittest.main()
