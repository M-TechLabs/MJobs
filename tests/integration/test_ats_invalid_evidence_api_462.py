"""Mounted normal-API fail-closed proof for invalid compatibility evidence (#462).

Current protected main and the ready #2305 candidate already have router-level
API tests for stale/not-yet-effective dates and tampered or malformed persisted
profiles. This fixture-only integration test covers the remaining normal
``create_app`` API gap for expired and integrity-mismatched synthetic
compatibility evidence: profile readback preserves rule confidence and
applicability, evaluation returns UNKNOWN without observations or a score,
and original upload/document bytes plus persisted profile state stay unchanged.
Generic and provider profile distinctions are asserted without changing product
source, policy, held references, or vendor scope.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from packages.persistence.ats_compatibility import ats_compatibility_profile_evidence
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    AtsCompatibilityRegistry,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE


SYNTHETIC_RESUME = b"Synthetic resume text for invalid compatibility evidence\n"
GENERIC_PROFILE_ID = "generic-active-control-v1"
STALE_PROFILE_ID = "greenhouse-expired-v1"
FUTURE_PROFILE_ID = "lever-future-v1"
TAMPERED_PROFILE_ID = "ashby-tampered-v1"
TAMPERED_EVIDENCE = b"tampered synthetic provider evidence bytes"
PROFILE_IDS = (
    GENERIC_PROFILE_ID,
    STALE_PROFILE_ID,
    FUTURE_PROFILE_ID,
    TAMPERED_PROFILE_ID,
)


def generic_profile():
    evidence = b"Synthetic generic local parser contract evidence.\n"
    profile = {
        "schema_version": 1,
        "provider": None,
        "version": "1.0.0",
        "effective_from": "2026-01-01",
        "expires_on": "2027-12-31",
        "evidence": [{
            "id": "local-parser-contract",
            "source": "canonical://mjobs/local-parser-contract/v1",
            "sha256": hashlib.sha256(evidence).hexdigest(),
        }],
        "rules": [
            {
                "id": "generic-format",
                "scope": "GENERIC",
                "evaluator": "LOCAL_FORMAT_SUPPORTED",
                "confidence": 1.0,
                "explanation": "The local resume parser accepts this file format.",
                "evidence_refs": ["local-parser-contract"],
            },
            {
                "id": "generic-text",
                "scope": "GENERIC",
                "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
                "confidence": 1.0,
                "explanation": (
                    "The local parser reported readable text for these exact bytes."
                ),
                "evidence_refs": ["local-parser-contract"],
            },
        ],
    }
    return profile, {"local-parser-contract": evidence}


def provider_profile(
    provider,
    *,
    version="1.0.0",
    effective_from="2026-01-01",
    expires_on="2027-12-31",
):
    evidence_content = {
        "local-parser-contract": (
            b"Synthetic generic local parser contract evidence.\n"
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
            "source": "canonical://mjobs/provider-evidence/v1",
            "sha256": hashlib.sha256(
                evidence_content["provider-evidence"]
            ).hexdigest(),
        },
    ]
    rules = [
        {
            "id": "generic-format",
            "scope": "GENERIC",
            "evaluator": "LOCAL_FORMAT_SUPPORTED",
            "confidence": 1.0,
            "explanation": "The local resume parser accepts this file format.",
            "evidence_refs": ["local-parser-contract"],
        },
        {
            "id": "generic-text",
            "scope": "GENERIC",
            "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
            "confidence": 1.0,
            "explanation": (
                "The local parser reported readable text for these exact bytes."
            ),
            "evidence_refs": ["local-parser-contract"],
        },
        {
            "id": "provider-unavailable",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.75,
            "explanation": (
                "Synthetic unverified provider rule; no verified applicability."
            ),
            "evidence_refs": ["provider-evidence"],
        },
    ]
    profile = {
        "schema_version": 1,
        "provider": provider,
        "version": version,
        "effective_from": effective_from,
        "expires_on": expires_on,
        "evidence": evidence,
        "rules": rules,
    }
    return profile, evidence_content


class AtsInvalidEvidenceApi462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-invalid-evidence-"
        )
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'evidence.sqlite').as_posix()}"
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
        self.generic_profile, self.generic_content = generic_profile()
        register_ats_compatibility_profile(
            self.store,
            profile_id=GENERIC_PROFILE_ID,
            profile=self.generic_profile,
            evidence_content=self.generic_content,
        )
        self.stale_profile, self.stale_content = provider_profile(
            "greenhouse", expires_on="2026-12-13"
        )
        register_ats_compatibility_profile(
            self.store,
            profile_id=STALE_PROFILE_ID,
            profile=self.stale_profile,
            evidence_content=self.stale_content,
        )
        self.future_profile, self.future_content = provider_profile(
            "lever", effective_from="2027-01-01"
        )
        register_ats_compatibility_profile(
            self.store,
            profile_id=FUTURE_PROFILE_ID,
            profile=self.future_profile,
            evidence_content=self.future_content,
        )
        self.tampered_profile, self.tampered_content = provider_profile("ashby")
        register_ats_compatibility_profile(
            self.store,
            profile_id=TAMPERED_PROFILE_ID,
            profile=self.tampered_profile,
            evidence_content=self.tampered_content,
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profile_evidence)
                .where(
                    ats_compatibility_profile_evidence.c.profile_id
                    == TAMPERED_PROFILE_ID,
                    ats_compatibility_profile_evidence.c.evidence_id
                    == "provider-evidence",
                )
                .values(content=TAMPERED_EVIDENCE)
            )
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

    def snapshot(self):
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        upload_bytes = upload_path.read_bytes()
        registry = AtsCompatibilityRegistry(self.store)
        return {
            "workspace_status": self.store.workspace_status(),
            "counts": (
                self.store.count("ats_compatibility_profiles"),
                self.store.count("ats_compatibility_profile_evidence"),
            ),
            "resolved": {
                profile_id: registry.resolve_profile(profile_id)
                for profile_id in PROFILE_IDS
            },
            "upload_bytes": upload_bytes,
            "upload_sha256": hashlib.sha256(upload_bytes).hexdigest(),
        }

    def assert_state_unchanged(self, before):
        self.assertEqual(self.store.workspace_status(), before["workspace_status"])
        self.assertEqual(
            (
                self.store.count("ats_compatibility_profiles"),
                self.store.count("ats_compatibility_profile_evidence"),
            ),
            before["counts"],
        )
        registry = AtsCompatibilityRegistry(self.store)
        for profile_id, expected in before["resolved"].items():
            self.assertEqual(
                registry.resolve_profile(profile_id), expected
            )
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        self.assertEqual(upload_path.read_bytes(), before["upload_bytes"])
        self.assertEqual(
            hashlib.sha256(upload_path.read_bytes()).hexdigest(),
            before["upload_sha256"],
        )
        self.assertEqual(before["upload_sha256"], self.resume["sha256"])

    def assert_unknown_read_only(
        self,
        body,
        *,
        ats_profile_id,
        profile_scope,
        requested_provider,
        reason,
    ):
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], ats_profile_id)
        self.assertEqual(body["profile_scope"], profile_scope)
        self.assertEqual(body["requested_ats_provider"], requested_provider)
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], reason)
        self.assertIsNone(body["provider"])
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["score"])
        self.assertIsNone(body["score_kind"])
        self.assertIsNone(body["score_label"])
        self.assertIsNone(body["scoring_explanation"])
        self.assertNotIn("profile", body)
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            body["limitations"][0],
        )

    def assert_profiles_listing(self):
        listed = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": "2026-12-18"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        by_id = {
            item["ats_profile_id"]: item
            for item in listed.json()["profiles"]
        }
        generic = by_id[GENERIC_PROFILE_ID]
        self.assertIsNone(generic["provider"])
        self.assertEqual(generic["applicability"], "GENERIC_LOCAL_ONLY")
        self.assertEqual(generic["validity"], "EFFECTIVE")
        self.assertEqual(
            [rule["scope"] for rule in generic["rules"]],
            ["GENERIC", "GENERIC"],
        )
        self.assertEqual(
            [rule["confidence"] for rule in generic["rules"]],
            [1.0, 1.0],
        )
        self.assertEqual(generic["evidence"], [{
            "id": "local-parser-contract",
            "source": "canonical://mjobs/local-parser-contract/v1",
            "sha256": hashlib.sha256(
                self.generic_content["local-parser-contract"]
            ).hexdigest(),
        }])

        expected_provider_evidence = [
            {
                "id": "local-parser-contract",
                "source": "canonical://mjobs/local-parser-contract/v1",
                "sha256": hashlib.sha256(
                    self.stale_content["local-parser-contract"]
                ).hexdigest(),
            },
            {
                "id": "provider-evidence",
                "source": "canonical://mjobs/provider-evidence/v1",
                "sha256": hashlib.sha256(
                    self.stale_content["provider-evidence"]
                ).hexdigest(),
            },
        ]
        for profile_id, expected_provider, expected_validity in (
            (STALE_PROFILE_ID, "greenhouse", "STALE"),
            (FUTURE_PROFILE_ID, "lever", "NOT_YET_EFFECTIVE"),
            (TAMPERED_PROFILE_ID, "ashby", "EFFECTIVE"),
        ):
            item = by_id[profile_id]
            self.assertEqual(item["provider"], expected_provider)
            self.assertEqual(
                item["applicability"], "PROVIDER_SCOPED_UNVERIFIED"
            )
            self.assertEqual(item["validity"], expected_validity)
            self.assertEqual(
                [rule["scope"] for rule in item["rules"]],
                ["GENERIC", "GENERIC", "PROVIDER"],
            )
            self.assertEqual(
                [rule["confidence"] for rule in item["rules"]],
                [1.0, 1.0, 0.75],
            )
            self.assertEqual(
                item["rules"][2]["evaluator"], "PROVIDER_RULE_UNAVAILABLE"
            )
            self.assertEqual(item["evidence"], expected_provider_evidence)
            self.assertTrue(any(
                "Provider-scoped rules without verified evidence remain UNKNOWN"
                in limitation
                for limitation in item["limitations"]
            ))
        self.assertNotEqual(
            expected_provider_evidence[1]["sha256"],
            hashlib.sha256(TAMPERED_EVIDENCE).hexdigest(),
        )

    def assert_generic_control_available(self):
        response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "workable",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], GENERIC_PROFILE_ID)
        self.assertEqual(body["profile_scope"], "GENERIC_FALLBACK")
        self.assertEqual(body["requested_ats_provider"], "workable")
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["reason"], "EVIDENCE_BOUND_OBSERVATIONS")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["score"], 100)
        self.assertEqual(
            body["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY"
        )
        self.assertEqual(
            body["score_label"], "Compatibility with MJobs' own parser"
        )
        self.assertEqual(
            [signal["status"] for signal in body["signals"]],
            ["OBSERVED", "OBSERVED"],
        )
        self.assertEqual(
            [signal["applicability"] for signal in body["signals"]],
            ["APPLICABLE", "APPLICABLE"],
        )
        self.assertEqual(
            [signal["confidence"] for signal in body["signals"]],
            [1.0, 1.0],
        )
        self.assertEqual(
            body["scoring_explanation"]["eligible_signal_ids"],
            ["generic-format", "generic-text"],
        )
        self.assertEqual(
            body["scoring_explanation"]["excluded_unknown_signal_ids"], []
        )
        self.assertEqual(body["scoring_explanation"]["denominator"], 2.0)
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])

    def test_expired_and_future_profiles_fail_closed_through_create_app(self):
        before = self.snapshot()
        self.assert_profiles_listing()

        stale = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "greenhouse",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assert_unknown_read_only(
            stale.json(),
            ats_profile_id=STALE_PROFILE_ID,
            profile_scope="PROVIDER_PROFILE",
            requested_provider="greenhouse",
            reason="PROFILE_STALE",
        )

        future = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "lever",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(future.status_code, 200, future.text)
        self.assert_unknown_read_only(
            future.json(),
            ats_profile_id=FUTURE_PROFILE_ID,
            profile_scope="PROVIDER_PROFILE",
            requested_provider="lever",
            reason="PROFILE_NOT_YET_EFFECTIVE",
        )

        self.assert_generic_control_available()
        self.assert_state_unchanged(before)

    def test_integrity_mismatched_evidence_fails_closed_through_create_app(self):
        before = self.snapshot()
        self.assert_profiles_listing()

        tampered = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "ashby",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(tampered.status_code, 200, tampered.text)
        self.assert_unknown_read_only(
            tampered.json(),
            ats_profile_id=TAMPERED_PROFILE_ID,
            profile_scope="PROVIDER_PROFILE",
            requested_provider="ashby",
            reason="PROFILE_EVIDENCE_MISMATCH_OR_INVALID",
        )
        resolved = AtsCompatibilityRegistry(self.store).resolve_profile(
            TAMPERED_PROFILE_ID
        )
        self.assertEqual(
            resolved["evidence_content"]["provider-evidence"],
            TAMPERED_EVIDENCE,
        )
        self.assert_generic_control_available()
        self.assert_state_unchanged(before)


if __name__ == "__main__":
    unittest.main()
