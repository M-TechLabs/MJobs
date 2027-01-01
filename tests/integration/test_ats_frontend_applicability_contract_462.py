"""Mounted frontend-caller contract assertions for #462 applicability readback.

Verifies the exact ordinary HTTP shapes that apps/web consumes (or will consume)
from the mounted create_app routes for profile-owned application_id selection
and provider_applicability display, without modifying held web candidate
e8d03384 or any shared/locked frontend file. Only synthetic SQLite records and
local read-only routes are used; unknown provider rules and vendor evidence
gates remain fail-closed.
"""
from pathlib import Path
import hashlib
import re
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.ats_compatibility import (
    ats_compatibility_profile_evidence,
    ats_compatibility_profiles,
)
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    PROFILE_APPLICABILITY_INVALID,
    PROFILE_APPLICABILITY_PROVIDER,
    PROFILE_INTEGRITY_EVIDENCE_MISMATCH,
    PROFILE_INTEGRITY_INVALID,
    PROFILE_INTEGRITY_VERIFIED,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_ats_resume_compatibility_462_api import (
    SYNTHETIC_RESUME,
    compatibility_profile,
)
from tests.integration.test_spine import PROFILE


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
ROUTE_ID = "fe-contract-route-462"
OTHER_ROUTE_ID = "fe-contract-other-route-462"
APPLICATION_ID = "fe-contract-app-462"
CROSS_JOB_APPLICATION_ID = "fe-contract-cross-job-app-462"
TENANT_TEXT = "synthetic-fe-workday-tenant"
TENANT_SHA256 = hashlib.sha256(TENANT_TEXT.encode("utf-8")).hexdigest()


def _valid_evidence_entry(item: object) -> bool:
    return (
        type(item) is dict
        and isinstance(item.get("id"), str)
        and len(item["id"]) > 0
        and isinstance(item.get("source"), str)
        and len(item["source"]) > 0
        and isinstance(item.get("sha256"), str)
        and _SHA256.fullmatch(item["sha256"]) is not None
    )


class AtsFrontendApplicabilityContract462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-fe-contract-"
        )
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'fe_contract.sqlite').as_posix()}"
        )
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
        profile_version = self.store.profile("fixture")["version"]
        self.resume_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="fe-acme-company",
                name="Acme Frontend Contract Employer",
                domain="acme-fe.example",
                parent_company_id=None,
                relationship_type=None,
            ))
            connection.execute(m.jobs.insert().values(
                id="fe-acme-job",
                company_id="fe-acme-company",
                requisition="REQ-FE-462",
                title="Synthetic Frontend Contract Role",
                description="Synthetic role description.",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.jobs.insert().values(
                id="fe-other-job",
                company_id="fe-acme-company",
                requisition="REQ-FE-OTHER",
                title="Other Synthetic Role",
                description="Synthetic other role.",
                skills=[],
                location="Remote",
                remote_type="REMOTE",
                attributes={},
            ))
            connection.execute(m.routes.insert().values(
                id=ROUTE_ID,
                job_id="fe-acme-job",
                company_id="fe-acme-company",
                provider="workday",
                tenant=TENANT_TEXT,
                requisition="REQ-FE-462",
                url="https://careers.acme-fe.example/apply/REQ-FE-462",
            ))
            connection.execute(m.routes.insert().values(
                id=OTHER_ROUTE_ID,
                job_id="fe-other-job",
                company_id="fe-acme-company",
                provider="workday",
                tenant=TENANT_TEXT,
                requisition="REQ-FE-OTHER",
                url="https://careers.acme-fe.example/apply/REQ-FE-OTHER",
            ))
            connection.execute(m.company_ats_tenants.insert().values(
                id="fe-acme-workday-tenant-row",
                company_id="fe-acme-company",
                provider="workday",
                tenant_identifier=TENANT_TEXT,
                organization_identifier="acme-fe",
                board_identifier="careers",
                confidence=0.95,
                evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"],
                first_seen_at="2026-12-20T00:00:00Z",
                last_seen_at="2026-12-20T00:00:00Z",
            ))
            connection.execute(m.applications.insert().values(
                id=APPLICATION_ID,
                job_id="fe-acme-job",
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
            connection.execute(m.applications.insert().values(
                id=CROSS_JOB_APPLICATION_ID,
                job_id="fe-acme-job",
                route_id=OTHER_ROUTE_ID,
                profile_id="fixture",
                profile_version=profile_version,
                state="PREPARED",
                target="FIXTURE",
                fact_ids=[],
                trace={},
                document_version=1,
                confirmation=None,
                created_at="2026-12-21T00:00:00Z",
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
                "as_of": "2026-12-23",
                **params,
            },
        )

    def profiles(self):
        response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": "2026-12-23"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        return {item["ats_profile_id"]: item for item in body["profiles"]}

    def snapshot(self):
        with self.store.engine.connect() as connection:
            return {
                "workspace": self.store.workspace_status(),
                "applications": [dict(row) for row in connection.execute(
                    select(m.applications).order_by(m.applications.c.id)
                ).mappings()],
                "routes": [dict(row) for row in connection.execute(
                    select(m.routes).order_by(m.routes.c.id)
                ).mappings()],
                "tenants": [dict(row) for row in connection.execute(
                    select(m.company_ats_tenants).order_by(m.company_ats_tenants.c.id)
                ).mappings()],
                "upload_bytes": self.resume_path.read_bytes(),
                "upload_sha256": hashlib.sha256(
                    self.resume_path.read_bytes()
                ).hexdigest(),
            }

    def test_default_frontend_request_omits_application_id_and_provider_applicability(self):
        before = self.snapshot()
        listed = self.profiles()
        workday = listed["workday-v1"]
        self.assertEqual(workday["integrity"], PROFILE_INTEGRITY_VERIFIED)
        self.assertEqual(workday["applicability"], PROFILE_APPLICABILITY_PROVIDER)
        self.assertTrue(all(_valid_evidence_entry(item) for item in workday["evidence"]))

        response = self.evaluate(ats_profile_id="workday-v1")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn("provider_applicability", body)
        self.assertIsNone(body["provider"])
        self.assertIsNone(body["requested_ats_provider"])
        self.assertEqual(body["profile_scope"], "EXPLICIT_PROFILE")
        self.assertTrue(all(
            _valid_evidence_entry(item) for item in body["profile"]["evidence"]
        ))
        vendor = body["signals"][-1]
        self.assertEqual(vendor["scope"], "PROVIDER")
        self.assertEqual(vendor["status"], "UNKNOWN")
        self.assertEqual(vendor["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertEqual(vendor["reason"], "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE")
        self.assertEqual(vendor["applicability_evidence"], [])
        self.assertEqual(body["score_label"], "Compatibility with MJobs' own parser")
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertEqual(self.snapshot(), before)

    def test_applications_feed_raw_route_fields_are_not_echoed_or_trusted_by_evaluation(self):
        before = self.snapshot()
        apps_response = self.client.get("/applications", params={"profile_id": "fixture"})
        self.assertEqual(apps_response.status_code, 200, apps_response.text)
        apps_by_id = {row["id"]: row for row in apps_response.json()["applications"]}
        app_row = apps_by_id[APPLICATION_ID]
        self.assertEqual(app_row["profile_id"], "fixture")
        self.assertEqual(app_row["route_id"], ROUTE_ID)
        # Raw feed exposes unqualified route fields; evaluation must never echo tenant text.
        self.assertEqual(app_row["route_provider"], "workday")
        self.assertEqual(app_row["route_tenant"], TENANT_TEXT)

        eval_response = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(eval_response.status_code, 200, eval_response.text)
        body = eval_response.json()
        self.assertEqual(
            set(body["provider_applicability"]),
            {"status", "basis", "application_id", "route_id", "provider", "tenant_sha256"},
        )
        self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(body["provider_applicability"]["basis"], "VERIFIED_ATS_ROUTE")
        self.assertEqual(body["provider_applicability"]["tenant_sha256"], TENANT_SHA256)
        self.assertIsNotNone(
            _SHA256.fullmatch(body["provider_applicability"]["tenant_sha256"])
        )
        self.assertNotIn(TENANT_TEXT, str(body))
        self.assertNotIn("hiring_score", body)
        vendor = body["signals"][-1]
        self.assertEqual(vendor["status"], "UNKNOWN")
        self.assertEqual(vendor["applicability"], "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(vendor["reason"], "NO_VERIFIED_PROVIDER_RULE")
        self.assertEqual(vendor["applicability_evidence"], [{
            "basis": "VERIFIED_ATS_ROUTE",
            "route_id": ROUTE_ID,
            "tenant_sha256": TENANT_SHA256,
        }])
        self.assertEqual(self.snapshot(), before)

    def test_frontend_display_divergence_across_matching_generic_and_mismatched_profiles(self):
        cases = (
            ("matching_provider", "workday-v1", "AVAILABLE", "workday", True, "UNKNOWN_PROVIDER_RULE"),
            ("generic_builtin", BUILTIN_PROFILE_ID, "AVAILABLE", None, True, None),
            ("mismatched_provider", "greenhouse-v1", "UNKNOWN", None, False, None),
        )
        for label, profile_id, expected_status, expected_provider, expect_profile, vendor_app in cases:
            with self.subTest(case=label):
                response = self.evaluate(
                    ats_profile_id=profile_id,
                    application_id=APPLICATION_ID,
                )
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["status"], expected_status)
                self.assertEqual(body["provider"], expected_provider)
                self.assertEqual(body["provider_applicability"]["status"], "VERIFIED")
                self.assertEqual(body["provider_applicability"]["provider"], "workday")
                self.assertEqual(body["provider_applicability"]["tenant_sha256"], TENANT_SHA256)
                self.assertEqual("profile" in body, expect_profile)
                if label == "mismatched_provider":
                    self.assertEqual(body["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH")
                    self.assertEqual(body["signals"], [])
                    self.assertIsNone(body["score"])
                    self.assertIsNone(body["score_kind"])
                    self.assertIsNone(body["score_label"])
                    self.assertIsNone(body["scoring_explanation"])
                elif label == "generic_builtin":
                    self.assertEqual(
                        [signal["scope"] for signal in body["signals"]],
                        ["GENERIC", "GENERIC"],
                    )
                    self.assertEqual(body["score_label"], "Compatibility with MJobs' own parser")
                else:
                    self.assertEqual(body["signals"][-1]["applicability"], vendor_app)
                    self.assertEqual(body["signals"][-1]["status"], "UNKNOWN")

    def test_blank_application_id_is_rejected_and_cross_job_route_returns_no_application_route(self):
        before = self.snapshot()
        blank = self.evaluate(ats_profile_id="workday-v1", application_id="")
        self.assertEqual(blank.status_code, 422, blank.text)
        self.assertEqual(
            blank.json()["detail"],
            {"code": "ATS_COMPATIBILITY_APPLICATION_INVALID"},
        )

        cross_job = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=CROSS_JOB_APPLICATION_ID,
        )
        self.assertEqual(cross_job.status_code, 200, cross_job.text)
        body = cross_job.json()
        self.assertIsNone(body["provider"])
        self.assertEqual(body["provider_applicability"], {
            "status": "UNKNOWN",
            "basis": "NO_APPLICATION_ROUTE",
            "application_id": CROSS_JOB_APPLICATION_ID,
            "route_id": None,
            "provider": None,
            "tenant_sha256": None,
        })
        self.assertEqual(body["signals"][-1]["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertEqual(body["signals"][-1]["applicability_evidence"], [])
        self.assertNotIn(TENANT_TEXT, str(body))
        self.assertEqual(self.snapshot(), before)

    def test_invalid_and_tampered_profile_readback_contract_with_verified_application_id(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profile_evidence)
                .where(ats_compatibility_profile_evidence.c.profile_id == "workday-v1")
                .values(content=b"tampered synthetic bytes\n")
            )
        before_mismatch = self.snapshot()
        mismatch_profile = self.profiles()["workday-v1"]
        self.assertEqual(mismatch_profile["integrity"], PROFILE_INTEGRITY_EVIDENCE_MISMATCH)
        self.assertEqual(mismatch_profile["validity"], "EFFECTIVE")
        self.assertTrue(mismatch_profile["evidence"])
        self.assertTrue(all(_valid_evidence_entry(item) for item in mismatch_profile["evidence"]))
        mismatch_eval = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(mismatch_eval.status_code, 200, mismatch_eval.text)
        mismatch_body = mismatch_eval.json()
        self.assertEqual(mismatch_body["status"], "UNKNOWN")
        self.assertEqual(mismatch_body["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertIsNone(mismatch_body["provider"])
        self.assertEqual(mismatch_body["signals"], [])
        self.assertIsNone(mismatch_body["score"])
        self.assertNotIn("profile", mismatch_body)
        self.assertEqual(mismatch_body["provider_applicability"]["status"], "VERIFIED")
        self.assertEqual(mismatch_body["provider_applicability"]["provider"], "workday")
        self.assertNotIn(TENANT_TEXT, str(mismatch_body))
        self.assertEqual(self.snapshot(), before_mismatch)

        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profiles)
                .where(ats_compatibility_profiles.c.id == "workday-v1")
                .values(rules=[{"id": "corrupt-rule"}])
            )
        before_invalid = self.snapshot()
        invalid_profile = self.profiles()["workday-v1"]
        self.assertEqual(invalid_profile["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertEqual(invalid_profile["validity"], "INVALID_PROFILE")
        self.assertEqual(invalid_profile["applicability"], PROFILE_APPLICABILITY_INVALID)
        self.assertEqual(invalid_profile["evidence"], [])
        self.assertNotIn("corrupt-rule", str(invalid_profile))
        invalid_eval = self.evaluate(
            ats_profile_id="workday-v1",
            application_id=APPLICATION_ID,
        )
        self.assertEqual(invalid_eval.status_code, 200, invalid_eval.text)
        invalid_body = invalid_eval.json()
        self.assertEqual(invalid_body["status"], "UNKNOWN")
        self.assertEqual(invalid_body["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertIsNone(invalid_body["provider"])
        self.assertEqual(invalid_body["signals"], [])
        self.assertIsNone(invalid_body["score"])
        self.assertNotIn("profile", invalid_body)
        self.assertEqual(invalid_body["provider_applicability"]["status"], "VERIFIED")
        self.assertNotIn(TENANT_TEXT, str(invalid_body))
        self.assertEqual(self.snapshot(), before_invalid)


if __name__ == "__main__":
    unittest.main()
