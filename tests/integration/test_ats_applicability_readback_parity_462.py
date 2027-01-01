"""Readback/evaluation parity and requested-provider conflict regressions (#462).

All rows and documents are synthetic SQLite fixtures. No provider, vendor or
external service is called; upload bytes and source rows must stay unchanged.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.ats_compatibility import ats_compatibility_profiles
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    PROFILE_APPLICABILITY_INVALID,
    PROFILE_INTEGRITY_INVALID,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_ats_resume_compatibility_462_api import (
    SYNTHETIC_RESUME,
    compatibility_profile,
)
from tests.integration.test_spine import PROFILE


ROUTE_ID = "parity-route-462"
APPLICATION_ID = "parity-application-462"
TENANT_TEXT = "synthetic-parity-workday-tenant"
TENANT_SHA256 = hashlib.sha256(TENANT_TEXT.encode("utf-8")).hexdigest()
AS_OF = "2026-12-23"


class AtsApplicabilityReadbackParity462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-ats-parity-462-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'parity.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.resume = save_resume(
            self.store,
            self.root,
            "fixture",
            "resume.txt",
            "text/plain",
            SYNTHETIC_RESUME,
        )
        profile, content = compatibility_profile(provider="workday")
        register_ats_compatibility_profile(
            self.store,
            profile_id="workday-v1",
            profile=profile,
            evidence_content=content,
        )
        profile_version = self.store.profile("fixture")["version"]
        self.resume_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="parity-company",
                name="Parity Synthetic Employer",
                domain="parity.example",
                parent_company_id=None,
                relationship_type=None,
            ))
            connection.execute(m.jobs.insert().values(
                id="parity-job",
                company_id="parity-company",
                requisition="REQ-PARITY-462",
                title="Synthetic Parity Role",
                description="Synthetic role description.",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=ROUTE_ID,
                job_id="parity-job",
                company_id="parity-company",
                provider="workday",
                tenant=TENANT_TEXT,
                requisition="REQ-PARITY-462",
                url="https://careers.parity.example/apply/REQ-PARITY-462",
            ))
            connection.execute(m.company_ats_tenants.insert().values(
                id="parity-workday-tenant-row",
                company_id="parity-company",
                provider="workday",
                tenant_identifier=TENANT_TEXT,
                organization_identifier="parity",
                board_identifier="careers",
                confidence=0.95,
                evidence=["SYNTHETIC_PARITY_BOARD_EVIDENCE"],
                first_seen_at="2026-12-20T00:00:00Z",
                last_seen_at="2026-12-20T00:00:00Z",
            ))
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id="parity-job",
                route_id=ROUTE_ID,
                profile_id="fixture",
                profile_version=profile_version,
                state="PREPARED",
                target="FIXTURE",
                fact_ids=[],
                trace={},
                document_version=1,
                confirmation=None,
                created_at="2026-12-20T00:00:00Z",
                submitted_at=None,
            ))
        self.client = TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def evaluate(self, **params):
        return self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "as_of": AS_OF,
                **params,
            },
        )

    def profiles(self):
        response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": AS_OF},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return {item["ats_profile_id"]: item for item in response.json()["profiles"]}

    def stored_rows(self):
        with self.store.engine.connect() as connection:
            return {
                "profiles": [dict(row) for row in connection.execute(
                    select(ats_compatibility_profiles).order_by(
                        ats_compatibility_profiles.c.id
                    )
                ).mappings()],
                "routes": [dict(row) for row in connection.execute(
                    select(m.routes).order_by(m.routes.c.id)
                ).mappings()],
                "applications": [dict(row) for row in connection.execute(
                    select(m.applications).order_by(m.applications.c.id)
                ).mappings()],
                "tenants": [dict(row) for row in connection.execute(
                    select(m.company_ats_tenants).order_by(m.company_ats_tenants.c.id)
                ).mappings()],
                "upload_bytes": self.resume_path.read_bytes(),
            }

    def test_requested_provider_conflicting_with_trusted_route_fails_closed_on_generic_fallback(self):
        before = self.stored_rows()
        response = self.evaluate(
            ats_provider="adp_recruiting",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH")
        self.assertEqual(body["profile_scope"], "GENERIC_FALLBACK")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["score"])
        self.assertIsNone(body["score_kind"])
        self.assertIsNone(body["score_label"])
        self.assertIsNone(body["scoring_explanation"])
        self.assertEqual(body["provider_applicability"], {
            "status": "VERIFIED",
            "basis": "VERIFIED_ATS_ROUTE",
            "application_id": APPLICATION_ID,
            "route_id": ROUTE_ID,
            "provider": "workday",
            "tenant_sha256": TENANT_SHA256,
        })
        self.assertTrue(any(
            "does not match the selected ATS provider" in limitation
            for limitation in body["limitations"]
        ))
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertNotIn(TENANT_TEXT, response.text)
        self.assertEqual(self.stored_rows(), before)

    def test_requested_provider_matching_trusted_route_without_provider_profile_stays_generic(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == ROUTE_ID
            ).values(provider="workable"))
            connection.execute(update(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == "parity-workday-tenant-row"
            ).values(provider="workable"))
        response = self.evaluate(
            ats_provider="workable",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["ats_profile_id"], BUILTIN_PROFILE_ID)
        self.assertEqual(body["profile_scope"], "GENERIC_FALLBACK")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["provider_applicability"]["provider"], "workable")
        self.assertEqual(body["score"], 100)
        self.assertEqual(body["score_label"], "Compatibility with MJobs' own parser")
        self.assertEqual([signal["scope"] for signal in body["signals"]],
                         ["GENERIC", "GENERIC"])
        self.assertTrue(any(
            "No provider-scoped compatibility profile is registered" in limitation
            for limitation in body["limitations"]
        ))
        self.assertNotIn(TENANT_TEXT, response.text)

    def test_stored_scope_key_mismatch_fails_closed_in_readback_and_evaluation(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(ats_compatibility_profiles).where(
                ats_compatibility_profiles.c.id == "workday-v1"
            ).values(scope_key="greenhouse"))
        before = self.stored_rows()

        listed = self.profiles()["workday-v1"]
        self.assertEqual(listed["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertEqual(listed["validity"], "INVALID_PROFILE")
        self.assertEqual(listed["applicability"], PROFILE_APPLICABILITY_INVALID)
        self.assertEqual(listed["rules"], [])
        self.assertEqual(listed["evidence"], [])

        explicit = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(explicit.status_code, 200, explicit.text)
        body = explicit.json()
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["score"])
        self.assertIsNone(body["score_kind"])
        self.assertIsNone(body["score_label"])
        self.assertIsNone(body["scoring_explanation"])
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["provider_applicability"]["provider"], "workday")
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertNotIn(TENANT_TEXT, explicit.text)

        selected = self.evaluate(
            ats_provider="greenhouse",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(selected.status_code, 200, selected.text)
        selected_body = selected.json()
        self.assertEqual(selected_body["status"], "UNKNOWN")
        self.assertEqual(selected_body["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertIsNone(selected_body["provider"])
        self.assertEqual(selected_body["signals"], [])
        self.assertIsNone(selected_body["score"])
        self.assertNotIn(TENANT_TEXT, selected.text)
        self.assertEqual(self.stored_rows(), before)


if __name__ == "__main__":
    unittest.main()
