"""Mounted local-caller proof for trusted employer/tenant ATS applicability (#462).

Uses only synthetic SQLite rows: one profile-owned application whose exact
persisted route qualifies as VERIFIED_ATS from company/job/route/ATS-tenant
evidence, plus fail-closed variants for weak, missing, ambiguous, foreign and
unsupported route evidence. No document bytes, profile state or tenant rows are
mutated by the read-only compatibility evaluation route.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_ats_resume_compatibility_462_api import (
    SYNTHETIC_RESUME,
    compatibility_profile,
)
from tests.integration.test_spine import PROFILE


ROUTE_ID = "trusted-route-462"
APPLICATION_ID = "trusted-application-462"
FOREIGN_APPLICATION_ID = "foreign-application-462"
TENANT_TEXT = "acme-workday-tenant"
TENANT_SHA256 = hashlib.sha256(TENANT_TEXT.encode("utf-8")).hexdigest()


class AtsTrustedEmployerTenantApplicability462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-trusted-applicability-"
        )
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'trusted.sqlite').as_posix()}"
        )
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.store.save_profile({
            **PROFILE,
            "id": "other",
            "name": "Other Synthetic Profile",
            "email": "other@example.test",
            "facts": [],
        })
        self.resume = save_resume(
            self.store,
            self.root,
            "fixture",
            "resume.txt",
            "text/plain",
            SYNTHETIC_RESUME,
        )
        for provider, profile_id in (
            ("workday", "workday-v1"),
            ("greenhouse", "greenhouse-v1"),
        ):
            profile, content = compatibility_profile(provider=provider)
            register_ats_compatibility_profile(
                self.store,
                profile_id=profile_id,
                profile=profile,
                evidence_content=content,
            )
        profile_versions = {
            profile_id: self.store.profile(profile_id)["version"]
            for profile_id in ("fixture", "other")
        }
        self.resume_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="acme-company",
                name="Acme Synthetic Employer",
                domain="acme.example",
                parent_company_id=None,
                relationship_type=None,
            ))
            connection.execute(m.jobs.insert().values(
                id="acme-job",
                company_id="acme-company",
                requisition="REQ-462",
                title="Synthetic Compatibility Role",
                description="Synthetic role description.",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=ROUTE_ID,
                job_id="acme-job",
                company_id="acme-company",
                provider="workday",
                tenant=TENANT_TEXT,
                requisition="REQ-462",
                url="https://careers.acme.example/apply/REQ-462",
            ))
            connection.execute(m.company_ats_tenants.insert().values(
                id="acme-workday-tenant-row",
                company_id="acme-company",
                provider="workday",
                tenant_identifier=TENANT_TEXT,
                organization_identifier="acme",
                board_identifier="careers",
                confidence=0.95,
                evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"],
                first_seen_at="2026-12-20T00:00:00Z",
                last_seen_at="2026-12-20T00:00:00Z",
            ))
            for application_id, profile_id in (
                (APPLICATION_ID, "fixture"),
                (FOREIGN_APPLICATION_ID, "other"),
            ):
                connection.execute(m.applications.insert().values(
                    id=application_id,
                    job_id="acme-job",
                    route_id=ROUTE_ID,
                    profile_id=profile_id,
                    profile_version=profile_versions[profile_id],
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
                "as_of": "2026-12-18",
                **params,
            },
        )

    def snapshot(self):
        with self.store.engine.connect() as connection:
            return {
                "tenants": [dict(row) for row in connection.execute(
                    select(m.company_ats_tenants).order_by(m.company_ats_tenants.c.id)
                ).mappings()],
                "routes": [dict(row) for row in connection.execute(
                    select(m.routes).order_by(m.routes.c.id)
                ).mappings()],
                "applications": [dict(row) for row in connection.execute(
                    select(m.applications).order_by(m.applications.c.id)
                ).mappings()],
            }

    def test_verified_application_route_resolves_provider_applicability_through_mounted_api(self):
        workspace_before = self.store.workspace_status()
        upload_before = self.resume_path.read_bytes()
        data_before = self.snapshot()

        response = self.evaluate(
            ats_provider="workday",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["ats_profile_id"], "workday-v1")
        self.assertEqual(body["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(body["requested_ats_provider"], "workday")
        self.assertEqual(body["provider"], "workday")
        self.assertEqual(body["provider_applicability"], {
            "status": "VERIFIED",
            "basis": "VERIFIED_ATS_ROUTE",
            "application_id": APPLICATION_ID,
            "route_id": ROUTE_ID,
            "provider": "workday",
            "tenant_sha256": TENANT_SHA256,
        })
        self.assertEqual([signal["status"] for signal in body["signals"]],
                         ["OBSERVED", "OBSERVED", "UNKNOWN"])
        generic = body["signals"][:2]
        self.assertTrue(all(
            signal["scope"] == "GENERIC"
            and signal["applicability"] == "APPLICABLE"
            and signal["applicability_evidence"] == []
            for signal in generic
        ))
        vendor = body["signals"][2]
        self.assertEqual(vendor["id"], "vendor-format")
        self.assertEqual(vendor["status"], "UNKNOWN")
        self.assertEqual(vendor["applicability"], "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(vendor["reason"], "NO_VERIFIED_PROVIDER_RULE")
        self.assertEqual(vendor["applicability_evidence"], [{
            "basis": "VERIFIED_ATS_ROUTE",
            "route_id": ROUTE_ID,
            "tenant_sha256": TENANT_SHA256,
        }])
        self.assertEqual(body["score"], 100)
        self.assertEqual(body["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(body["score_label"], "Compatibility with MJobs' own parser")
        self.assertEqual(
            body["scoring_explanation"]["excluded_unknown_signal_ids"],
            ["vendor-format"],
        )
        self.assertIn(
            "verified persisted employer/tenant ATS route evidence",
            body["limitations"][-1],
        )
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertEqual(self.resume_path.read_bytes(), upload_before)
        self.assertEqual(
            hashlib.sha256(self.resume_path.read_bytes()).hexdigest(),
            self.resume["sha256"],
        )
        self.assertEqual(self.store.workspace_status(), workspace_before)
        self.assertEqual(self.snapshot(), data_before)
        self.assertNotIn("hiring_score", body)
        self.assertNotIn(TENANT_TEXT, str(body))
        self.assertNotIn("content", str(body))

    def test_explicit_matching_provider_profile_can_use_verified_application_route(self):
        response = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["provider"], "workday")
        self.assertEqual(body["ats_profile_id"], "workday-v1")
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["signals"][-1]["applicability"], "UNKNOWN_PROVIDER_RULE")

    def test_generic_profile_does_not_gain_provider_applicability_from_route(self):
        response = self.evaluate(
            ats_profile_id="mjobs-builtin-local-parser-1",
            application_id=APPLICATION_ID,
            as_of="2026-12-23",
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIsNone(body["provider"])
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["provider_applicability"]["provider"], "workday")
        self.assertEqual([signal["scope"] for signal in body["signals"]],
                         ["GENERIC", "GENERIC"])

    def test_provider_mismatch_with_trusted_application_route_fails_closed(self):
        response = self.evaluate(
            ats_provider="greenhouse",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["score"])
        self.assertIsNone(body["score_kind"])
        self.assertIsNone(body["scoring_explanation"])
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["provider_applicability"]["provider"], "workday")
        self.assertIn("does not match the selected compatibility profile",
                      body["limitations"][-1])
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])

    def test_weak_missing_ambiguous_and_unsupported_route_evidence_stay_unknown(self):
        variants = (
            (
                "low_confidence",
                lambda connection: connection.execute(
                    update(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.id == "acme-workday-tenant-row"
                    ).values(confidence=0.74)
                ),
                "UNVERIFIED_APPLICATION_ROUTE",
            ),
            (
                "missing_evidence",
                lambda connection: connection.execute(
                    update(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.id == "acme-workday-tenant-row"
                    ).values(evidence=[])
                ),
                "UNVERIFIED_APPLICATION_ROUTE",
            ),
            (
                "ambiguous_tenants",
                lambda connection: connection.execute(
                    m.company_ats_tenants.insert().values(
                        id="acme-workday-duplicate",
                        company_id="acme-company",
                        provider="workday",
                        tenant_identifier=TENANT_TEXT,
                        organization_identifier="acme-alt",
                        board_identifier="careers-alt",
                        confidence=0.95,
                        evidence=["SYNTHETIC_DUPLICATE_EVIDENCE"],
                        first_seen_at="2026-12-20T00:00:00Z",
                        last_seen_at="2026-12-20T00:00:00Z",
                    )
                ),
                "UNVERIFIED_APPLICATION_ROUTE",
            ),
            (
                "unsupported_provider",
                lambda connection: (
                    connection.execute(
                        update(m.routes).where(m.routes.c.id == ROUTE_ID).values(
                            provider="oracle"
                        )
                    ),
                    connection.execute(
                        update(m.company_ats_tenants).where(
                            m.company_ats_tenants.c.id == "acme-workday-tenant-row"
                        ).values(provider="oracle")
                    ),
                ),
                "UNSUPPORTED_PROVIDER_ROUTE",
            ),
        )
        upload_before = self.resume_path.read_bytes()
        for label, mutate, expected_basis in variants:
            with self.subTest(variant=label):
                with self.store.engine.begin() as connection:
                    connection.execute(delete(m.company_ats_tenants).where(
                        m.company_ats_tenants.c.id.in_([
                            "acme-workday-tenant-row",
                            "acme-workday-duplicate",
                        ])
                    ))
                    connection.execute(update(m.routes).where(
                        m.routes.c.id == ROUTE_ID
                    ).values(provider="workday"))
                    connection.execute(m.company_ats_tenants.insert().values(
                        id="acme-workday-tenant-row",
                        company_id="acme-company",
                        provider="workday",
                        tenant_identifier=TENANT_TEXT,
                        organization_identifier="acme",
                        board_identifier="careers",
                        confidence=0.95,
                        evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"],
                        first_seen_at="2026-12-20T00:00:00Z",
                        last_seen_at="2026-12-20T00:00:00Z",
                    ))
                    mutate(connection)
                response = self.evaluate(
                    ats_provider="workday",
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertIsNone(body["provider"])
                self.assertEqual(body["provider_applicability"]["status"], "UNKNOWN")
                self.assertEqual(body["provider_applicability"]["basis"], expected_basis)
                self.assertIsNone(body["provider_applicability"]["provider"])
                self.assertIsNone(body["provider_applicability"]["tenant_sha256"])
                self.assertEqual(body["signals"][-1]["applicability"],
                                 "UNKNOWN_PROVIDER_APPLICABILITY")
                self.assertEqual(
                    body["signals"][-1]["reason"],
                    "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
                )
                self.assertEqual(body["signals"][-1]["applicability_evidence"], [])
                self.assertIn(
                    "No verified employer/tenant ATS route evidence exists",
                    body["limitations"][-1],
                )
                self.assertEqual(body["document_sha256"], self.resume["sha256"])
                self.assertTrue(body["document_unchanged"])
                self.assertEqual(self.resume_path.read_bytes(), upload_before)

    def test_foreign_or_invalid_application_selection_is_refused_without_mutation(self):
        workspace_before = self.store.workspace_status()
        data_before = self.snapshot()
        upload_before = self.resume_path.read_bytes()

        foreign = self.evaluate(
            ats_provider="workday",
            application_id=FOREIGN_APPLICATION_ID,
        )
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(foreign.json()["detail"]["code"],
                         "ATS_COMPATIBILITY_APPLICATION_NOT_FOUND")

        invalid = self.evaluate(
            ats_provider="workday",
            application_id=" bad ",
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json()["detail"]["code"],
                         "ATS_COMPATIBILITY_APPLICATION_INVALID")

        missing_route = self.evaluate(
            ats_provider="workday",
            application_id="trusted-application-missing",
        )
        self.assertEqual(missing_route.status_code, 404, missing_route.text)

        self.assertEqual(self.store.workspace_status(), workspace_before)
        self.assertEqual(self.snapshot(), data_before)
        self.assertEqual(self.resume_path.read_bytes(), upload_before)

    def test_profile_readback_and_application_context_do_not_mutate_documents(self):
        listed = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": "2026-12-18"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        profiles = {
            item["ats_profile_id"]: item for item in listed.json()["profiles"]
        }
        self.assertEqual(profiles["workday-v1"]["applicability"],
                         "PROVIDER_SCOPED_UNVERIFIED")
        self.assertEqual(profiles["workday-v1"]["integrity"], "VERIFIED")
        self.assertEqual(profiles["mjobs-builtin-local-parser-1"]["applicability"],
                         "GENERIC_LOCAL_ONLY")


if __name__ == "__main__":
    unittest.main()
