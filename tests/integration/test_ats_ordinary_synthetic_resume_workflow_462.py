"""Ordinary synthetic resume workflow for trusted applicability and readback (#462).

Exercises the normal profile-owned workflow with local synthetic records only:
upload a synthetic base resume through the mounted upload route, register a
persisted verified employer/tenant ATS route, prepare an application through
the ordinary ``POST /applications`` operation path, then read back compatibility
profiles and evaluate the uploaded resume through the mounted compatibility
routes. Trusted applicability is bound to the prepared application's verified
route; provider-scoped rules remain UNKNOWN and are never converted into a
vendor or hiring score. No network, browser, real provider or submission action
is used.
"""
from copy import deepcopy
from pathlib import Path
import hashlib
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.sources import register_ats_tenant
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    PROFILE_APPLICABILITY_GENERIC,
    PROFILE_APPLICABILITY_PROVIDER,
    PROFILE_INTEGRITY_VERIFIED,
    register_ats_compatibility_profile,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


SYNTHETIC_RESUME = (
    b"Synthetic ordinary workflow resume for ATS compatibility readback.\n"
    b"Fictional candidate: Alex Fixture. Skills: Python, SQL.\n"
)
COMPANY_ID = identity("ordinary-workflow-462", "company")
JOB_ID = identity("ordinary-workflow-462", "job")
ROUTE_ID = identity("ordinary-workflow-462", "workday-route")
TENANT_TEXT = "ordinary-workflow-acme-tenant"
TENANT_SHA256 = hashlib.sha256(TENANT_TEXT.encode("utf-8")).hexdigest()
REQUEST_ID = "ordinary-synthetic-resume-workflow-462"
AS_OF = "2026-12-23"


def _compatibility_profile(provider):
    evidence_content = {
        "local-parser-contract": (
            b"MJobs local parser contract: PDF, DOCX and UTF-8 TXT are supported "
            b"for bounded local native text extraction.\n"
        ),
        "provider-evidence": (
            b"No verified provider-specific applicability or parsing rule is "
            b"registered for this synthetic profile.\n"
        ),
    }
    evidence = [
        {
            "id": "local-parser-contract",
            "source": "canonical://mjobs/local-parser-contract/v1",
            "sha256": hashlib.sha256(
                evidence_content["local-parser-contract"]
            ).hexdigest(),
        },
        {
            "id": "provider-evidence",
            "source": "canonical://mjobs/unverified-provider-rule-note/v1",
            "sha256": hashlib.sha256(
                evidence_content["provider-evidence"]
            ).hexdigest(),
        },
    ]
    rules = [
        {
            "id": "format",
            "scope": "GENERIC",
            "evaluator": "LOCAL_FORMAT_SUPPORTED",
            "confidence": 1.0,
            "explanation": "The local resume parser accepts this file format.",
            "evidence_refs": ["local-parser-contract"],
        },
        {
            "id": "text",
            "scope": "GENERIC",
            "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
            "confidence": 1.0,
            "explanation": (
                "The local parser reported readable text for these exact bytes."
            ),
            "evidence_refs": ["local-parser-contract"],
        },
    ]
    if provider is not None:
        rules.append({
            "id": "vendor-format",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.0,
            "explanation": "No verified provider rule is available.",
            "evidence_refs": ["provider-evidence"],
        })
    profile = {
        "schema_version": 1,
        "provider": provider,
        "version": "1.0.0",
        "effective_from": "2026-01-01",
        "expires_on": "2027-12-31",
        "evidence": evidence,
        "rules": rules,
    }
    return profile, evidence_content


class AtsOrdinarySyntheticResumeWorkflow462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-ordinary-workflow-"
        )
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'ordinary.sqlite').as_posix()}"
        )
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        for provider, profile_id in (
            ("workday", "workday-v1"),
            ("greenhouse", "greenhouse-v1"),
        ):
            profile, content = _compatibility_profile(provider=provider)
            register_ats_compatibility_profile(
                self.store,
                profile_id=profile_id,
                profile=profile,
                evidence_content=content,
            )
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": COMPANY_ID,
                "name": "Ordinary Workflow Synthetic Employer",
                "domain": "ordinary-workflow.example.test",
            })
            upsert(connection, m.jobs, {
                "id": JOB_ID,
                "company_id": COMPANY_ID,
                "requisition": "REQ-ORDINARY-462",
                "title": "Synthetic Compatibility Engineer",
                "description": "Synthetic role for ordinary compatibility readback.",
                "skills": ["Python", "SQL"],
                "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "ordinary-workflow-aggregator-route-462",
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "rss",
                "tenant": "synthetic-board",
                "requisition": "REQ-ORDINARY-462",
                "url": "https://board.example.test/jobs/REQ-ORDINARY-462",
            })
            upsert(connection, m.routes, {
                "id": ROUTE_ID,
                "job_id": JOB_ID,
                "company_id": COMPANY_ID,
                "provider": "workday",
                "tenant": TENANT_TEXT,
                "requisition": "REQ-ORDINARY-462",
                "url": "https://careers.ordinary-workflow.example.test/apply/REQ-ORDINARY-462",
            })
        register_ats_tenant(
            self.store,
            COMPANY_ID,
            provider="workday",
            tenant_identifier=TENANT_TEXT,
            organization_identifier="ordinary-workflow",
            board_identifier="careers",
            confidence=0.95,
            evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"],
        )
        self.client = TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="FIXTURE",
        ))
        self.upload = self._upload_resume()
        self.application_id = self._prepare_application()
        self.upload_path = (
            self.root / "uploads" / f"{self.upload['id']}.{self.upload['format']}"
        )

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _upload_resume(self):
        response = self.client.post(
            "/profiles/fixture/resumes",
            content=SYNTHETIC_RESUME,
            headers={
                "Content-Type": "text/plain",
                "X-Filename": "synthetic-ordinary-resume.txt",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        uploaded = response.json()
        self.assertEqual(uploaded["status"], "STORED_UNREVIEWED")
        self.assertEqual(uploaded["format"], "txt")
        self.assertEqual(
            uploaded["sha256"], hashlib.sha256(SYNTHETIC_RESUME).hexdigest()
        )
        self.assertRegex(uploaded["id"], r"^[0-9a-f]{64}$")
        self.assertRegex(uploaded["revision_id"], r"^[0-9a-f]{64}$")
        return uploaded

    def _prepare_application(self):
        profile_version = self.store.profile("fixture")["version"]
        environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        with environment:
            admitted = self.client.post("/applications", json={
                "profile_id": "fixture",
                "job_id": JOB_ID,
                "request_id": REQUEST_ID,
                "expected_profile_version": profile_version,
                "route_mode": "DEFAULT",
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)
            admitted_body = admitted.json()
            self.assertEqual(admitted_body["route_ids"], [ROUTE_ID])
            with patch(
                "workers.tasks.apply_mock",
                side_effect=AssertionError(
                    "Preparation must not launch a real or mock provider adapter"
                ),
            ):
                result = execute_operation(admitted_body["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        application = self.client.get(
            f"/profiles/fixture/applications/{admitted_body['application_id']}"
        )
        self.assertEqual(application.status_code, 200, application.text)
        body = application.json()
        self.assertEqual(body["state"], "PREPARED")
        self.assertEqual(body["route_id"], ROUTE_ID)
        self.assertIsNone(body["submitted_at"])
        # The verified workday route is a non-mock destination, so preparation
        # records target REAL while no submission action has occurred.
        self.assertEqual(body["target"], "REAL")
        return admitted_body["application_id"]

    def _profiles(self):
        response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": AS_OF},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        return body, {
            item["ats_profile_id"]: item for item in body["profiles"]
        }

    def _evaluate(self, **params):
        return self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.upload["revision_id"],
                "as_of": AS_OF,
                **params,
            },
        )

    def _snapshot(self):
        upload_bytes = self.upload_path.read_bytes()
        self.assertEqual(
            hashlib.sha256(upload_bytes).hexdigest(), self.upload["sha256"]
        )
        with self.store.engine.connect() as connection:
            snapshot = {
                "workspace": self.store.workspace_status(),
                "profile_facts": self.store.profile("fixture")["facts"],
                "profile_version": self.store.profile("fixture")["version"],
                "applications": [dict(row) for row in connection.execute(
                    select(m.applications).order_by(m.applications.c.id)
                ).mappings()],
                "routes": [dict(row) for row in connection.execute(
                    select(m.routes).order_by(m.routes.c.id)
                ).mappings()],
                "tenants": [dict(row) for row in connection.execute(
                    select(m.company_ats_tenants).order_by(
                        m.company_ats_tenants.c.id
                    )
                ).mappings()],
                "audit_events": self.store.count("audit_events"),
                "profiles": self.store.count("ats_compatibility_profiles"),
                "evidence": self.store.count("ats_compatibility_profile_evidence"),
                "upload_bytes": upload_bytes,
                "upload_sha256": hashlib.sha256(upload_bytes).hexdigest(),
            }
        return snapshot

    def test_ordinary_synthetic_resume_workflow_is_verified_and_explainable(self):
        before = self._snapshot()
        # The ordinary preparation created one PREPARED application bound to the
        # verified ATS route; no submission or provider action occurred.
        self.assertTrue(any(
            row["id"] == self.application_id
            and row["state"] == "PREPARED"
            and row["route_id"] == ROUTE_ID
            and row["submitted_at"] is None
            for row in before["applications"]
        ))

        listing, profiles = self._profiles()
        self.assertEqual(listing["owner_profile_id"], "fixture")
        self.assertEqual(listing["as_of"], AS_OF)
        self.assertTrue({
            "workday-v1", "greenhouse-v1", BUILTIN_PROFILE_ID,
        }.issubset(profiles))
        workday = profiles["workday-v1"]
        self.assertEqual(workday["provider"], "workday")
        self.assertEqual(workday["applicability"], PROFILE_APPLICABILITY_PROVIDER)
        self.assertEqual(workday["integrity"], PROFILE_INTEGRITY_VERIFIED)
        self.assertEqual(workday["validity"], "EFFECTIVE")
        self.assertEqual(workday["version"], "1.0.0")
        self.assertEqual(
            [rule["id"] for rule in workday["rules"]],
            ["format", "text", "vendor-format"],
        )
        self.assertTrue(all(
            rule["explanation"] and rule["evidence_refs"]
            for rule in workday["rules"]
        ))
        self.assertEqual(
            [item["id"] for item in workday["evidence"]],
            ["local-parser-contract", "provider-evidence"],
        )
        self.assertTrue(all(
            re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
            and item["source"]
            for item in workday["evidence"]
        ))
        self.assertEqual(
            profiles[BUILTIN_PROFILE_ID]["applicability"],
            PROFILE_APPLICABILITY_GENERIC,
        )
        self.assertEqual(
            profiles[BUILTIN_PROFILE_ID]["integrity"],
            PROFILE_INTEGRITY_VERIFIED,
        )
        self.assertNotIn("content", listing)

        response = self._evaluate(
            ats_provider="workday",
            application_id=self.application_id,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["reason"], "EVIDENCE_BOUND_OBSERVATIONS")
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], "workday-v1")
        self.assertEqual(body["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(body["requested_ats_provider"], "workday")
        self.assertEqual(body["provider"], "workday")
        self.assertEqual(body["provider_applicability"], {
            "status": "VERIFIED",
            "basis": "VERIFIED_ATS_ROUTE",
            "application_id": self.application_id,
            "route_id": ROUTE_ID,
            "provider": "workday",
            "tenant_sha256": TENANT_SHA256,
        })
        self.assertEqual(
            [signal["id"] for signal in body["signals"]],
            ["format", "text", "vendor-format"],
        )
        for signal in body["signals"][:2]:
            self.assertEqual(signal["scope"], "GENERIC")
            self.assertEqual(signal["status"], "OBSERVED")
            self.assertEqual(signal["applicability"], "APPLICABLE")
            self.assertEqual(signal["confidence"], 1.0)
            self.assertEqual(signal["evidence_refs"], ["local-parser-contract"])
            self.assertEqual(signal["applicability_evidence"], [])
            self.assertTrue(signal["explanation"])
        vendor = body["signals"][2]
        self.assertEqual(vendor["scope"], "PROVIDER")
        self.assertEqual(vendor["status"], "UNKNOWN")
        self.assertEqual(vendor["applicability"], "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(vendor["reason"], "NO_VERIFIED_PROVIDER_RULE")
        self.assertEqual(vendor["confidence"], 0.0)
        self.assertTrue(vendor["explanation"])
        self.assertEqual(vendor["applicability_evidence"], [{
            "basis": "VERIFIED_ATS_ROUTE",
            "route_id": ROUTE_ID,
            "tenant_sha256": TENANT_SHA256,
        }])
        self.assertEqual(body["score"], 100)
        self.assertEqual(body["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(
            body["score_label"], "Compatibility with MJobs' own parser"
        )
        explanation = body["scoring_explanation"]
        self.assertEqual(explanation["eligible_signal_ids"], ["format", "text"])
        self.assertEqual(explanation["excluded_unknown_signal_ids"], ["vendor-format"])
        self.assertEqual(explanation["denominator"], 2.0)
        self.assertIn("MJobs' own parser", explanation["basis"])
        self.assertIn("does not predict", explanation["basis"])
        self.assertEqual(body["profile"]["version"], "1.0.0")
        self.assertEqual(
            [item["id"] for item in body["profile"]["evidence"]],
            ["local-parser-contract", "provider-evidence"],
        )
        self.assertTrue(all(
            item["source"] and re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
            for item in body["profile"]["evidence"]
        ))
        for forbidden in ("hiring_score", "employer_score", "vendor_score"):
            self.assertNotIn(forbidden, body)
        self.assertTrue(any(
            "not an employer hiring score" in item
            for item in body["limitations"]
        ))
        self.assertIn(
            "verified persisted employer/tenant ATS route evidence",
            body["limitations"][-1],
        )
        self.assertEqual(body["document_sha256"], self.upload["sha256"])
        self.assertEqual(body["input_sha256_after"], self.upload["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertNotIn(TENANT_TEXT, response.text)
        self.assertNotIn("MJobs local parser contract", response.text)
        self.assertNotIn("No verified provider-specific", response.text)

        # The explicit profile selector binds to the same verified application
        # route without widening the provider claim.
        explicit = self._evaluate(
            ats_profile_id="workday-v1",
            application_id=self.application_id,
        )
        self.assertEqual(explicit.status_code, 200, explicit.text)
        explicit_body = explicit.json()
        self.assertEqual(explicit_body["status"], "AVAILABLE")
        self.assertEqual(explicit_body["provider"], "workday")
        self.assertEqual(
            explicit_body["provider_applicability"]["status"], "VERIFIED"
        )
        self.assertEqual(
            explicit_body["signals"][2]["applicability"], "UNKNOWN_PROVIDER_RULE"
        )

        # The uploaded base resume can also be selected by its ordinary resume
        # id; the readback stays identical and hash-bound.
        by_resume = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "resume_id": self.upload["id"],
                "ats_provider": "workday",
                "application_id": self.application_id,
                "as_of": AS_OF,
            },
        )
        self.assertEqual(by_resume.status_code, 200, by_resume.text)
        by_resume_body = by_resume.json()
        self.assertEqual(
            by_resume_body["provider_applicability"],
            body["provider_applicability"],
        )
        self.assertEqual(by_resume_body["score"], 100)
        self.assertEqual(by_resume_body["document_sha256"], self.upload["sha256"])
        self.assertTrue(by_resume_body["document_unchanged"])

        # A raw provider query without an application selector never establishes
        # trusted employer/tenant applicability.
        unverified = self._evaluate(ats_provider="workday")
        self.assertEqual(unverified.status_code, 200, unverified.text)
        unverified_body = unverified.json()
        self.assertNotIn("provider_applicability", unverified_body)
        self.assertIsNone(unverified_body["provider"])
        self.assertEqual(
            unverified_body["signals"][2]["applicability"],
            "UNKNOWN_PROVIDER_APPLICABILITY",
        )
        self.assertEqual(
            unverified_body["signals"][2]["reason"],
            "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
        )
        self.assertEqual(
            unverified_body["signals"][2]["applicability_evidence"], []
        )
        self.assertNotIn(TENANT_TEXT, unverified.text)

        # A verified workday route against a greenhouse compatibility profile
        # fails closed with no signals or score.
        mismatch = self._evaluate(
            ats_provider="greenhouse",
            application_id=self.application_id,
        )
        self.assertEqual(mismatch.status_code, 200, mismatch.text)
        mismatch_body = mismatch.json()
        self.assertEqual(mismatch_body["status"], "UNKNOWN")
        self.assertEqual(
            mismatch_body["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH"
        )
        self.assertIsNone(mismatch_body["provider"])
        self.assertEqual(mismatch_body["signals"], [])
        self.assertIsNone(mismatch_body["score"])
        self.assertIsNone(mismatch_body["score_kind"])
        self.assertIsNone(mismatch_body["scoring_explanation"])
        self.assertEqual(
            mismatch_body["provider_applicability"]["status"], "VERIFIED"
        )
        self.assertEqual(
            mismatch_body["provider_applicability"]["provider"], "workday"
        )
        self.assertIn(
            "does not match the selected compatibility profile",
            mismatch_body["limitations"][-1],
        )
        self.assertEqual(mismatch_body["document_sha256"], self.upload["sha256"])
        self.assertTrue(mismatch_body["document_unchanged"])
        self.assertNotIn(TENANT_TEXT, mismatch.text)

        # Every readback route is read-only: no workspace, profile, application,
        # route, tenant, profile, audit or upload state changed.
        self.assertEqual(self._snapshot(), before)

    def test_ordinary_workflow_revocation_stale_and_unknown_knowledge_fail_closed(self):
        before = self._snapshot()
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_ats_tenants)
                .where(m.company_ats_tenants.c.company_id == COMPANY_ID)
                .values(evidence=[])
            )
        revoked_snapshot = self._snapshot()
        revoked = self._evaluate(
            ats_provider="workday",
            application_id=self.application_id,
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        revoked_body = revoked.json()
        self.assertEqual(revoked_body["status"], "AVAILABLE")
        self.assertIsNone(revoked_body["provider"])
        self.assertEqual(revoked_body["provider_applicability"], {
            "status": "UNKNOWN",
            "basis": "UNVERIFIED_APPLICATION_ROUTE",
            "application_id": self.application_id,
            "route_id": ROUTE_ID,
            "provider": None,
            "tenant_sha256": None,
        })
        self.assertEqual(
            revoked_body["signals"][2]["applicability"],
            "UNKNOWN_PROVIDER_APPLICABILITY",
        )
        self.assertEqual(
            revoked_body["signals"][2]["reason"],
            "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
        )
        self.assertEqual(
            revoked_body["signals"][2]["applicability_evidence"], []
        )
        self.assertEqual(revoked_body["score"], 100)
        self.assertIn(
            "No verified employer/tenant ATS route evidence exists",
            revoked_body["limitations"][-1],
        )
        self.assertNotIn(TENANT_TEXT, revoked.text)
        self.assertEqual(revoked_body["document_sha256"], self.upload["sha256"])
        self.assertTrue(revoked_body["document_unchanged"])
        self.assertEqual(self._snapshot(), revoked_snapshot)

        # Restoring verified tenant evidence is re-read on the next request.
        with self.store.engine.begin() as connection:
            connection.execute(
                update(m.company_ats_tenants)
                .where(m.company_ats_tenants.c.company_id == COMPANY_ID)
                .values(evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"])
            )
        restored = self._evaluate(
            ats_provider="workday",
            application_id=self.application_id,
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["provider"], "workday")
        self.assertEqual(
            restored.json()["provider_applicability"]["status"], "VERIFIED"
        )

        # Stale knowledge beyond the profile expiry fails closed with no score.
        stale = self._evaluate(
            ats_provider="workday",
            application_id=self.application_id,
            as_of="2028-01-01",
        )
        self.assertEqual(stale.status_code, 200, stale.text)
        stale_body = stale.json()
        self.assertEqual(stale_body["status"], "UNKNOWN")
        self.assertEqual(stale_body["reason"], "PROFILE_STALE")
        self.assertEqual(stale_body["signals"], [])
        self.assertIsNone(stale_body["provider"])
        self.assertIsNone(stale_body["score"])
        self.assertIsNone(stale_body["scoring_explanation"])
        self.assertTrue(stale_body["document_unchanged"])
        self.assertNotIn(TENANT_TEXT, stale.text)

        # An unknown ATS provider remains unknown and never echoes tenant text.
        unknown = self._evaluate(
            ats_provider="synthetic_unknown_ats",
            application_id=self.application_id,
        )
        self.assertEqual(unknown.status_code, 200, unknown.text)
        unknown_body = unknown.json()
        self.assertEqual(unknown_body["status"], "UNKNOWN")
        self.assertEqual(
            unknown_body["reason"], "UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER"
        )
        self.assertEqual(unknown_body["signals"], [])
        self.assertIsNone(unknown_body["provider"])
        self.assertIsNone(unknown_body["score"])
        self.assertEqual(unknown_body["document_sha256"], self.upload["sha256"])
        self.assertTrue(unknown_body["document_unchanged"])
        self.assertNotIn(TENANT_TEXT, unknown.text)
        self.assertNotIn("provider_applicability", unknown_body)

        # The evaluation route accepts only read-only GET; no mutation verbs.
        self.assertEqual(
            self.client.post(
                "/profiles/fixture/ats-resume-compatibility/evaluation",
                json={"application_id": self.application_id},
            ).status_code,
            405,
        )
        # Only the restored tenant evidence differs from the post-preparation
        # baseline; the final snapshot remains stable across readbacks.
        final = self._snapshot()
        self.assertEqual(final["upload_bytes"], before["upload_bytes"])
        self.assertEqual(final["upload_sha256"], before["upload_sha256"])
        self.assertEqual(final["profile_facts"], before["profile_facts"])
        self.assertEqual(self.store.count("applications"), len(before["applications"]))


if __name__ == "__main__":
    unittest.main()
