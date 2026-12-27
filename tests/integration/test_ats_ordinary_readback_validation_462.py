"""Normal-caller readback validation for ordinary ATS compatibility (#462).

The mounted create_app profile readback must verify stored profile metadata
and canonical evidence before presenting a compatibility profile as usable.
Malformed stored metadata fails closed as INVALID_PROFILE without echoing the
untrusted rule/evidence shapes; a canonical evidence digest mismatch keeps the
stored metadata but reports EVIDENCE_MISMATCH and a limitation. Evaluation
already fails closed for the same corrupt states. Only synthetic data, local
SQLite and the normal mounted API are used.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import delete, update

from apps.api.main import create_app
from packages.persistence.ats_compatibility import (
    ats_compatibility_profile_evidence,
    ats_compatibility_profiles,
)
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    PROFILE_APPLICABILITY_INVALID,
    PROFILE_INTEGRITY_EVIDENCE_MISMATCH,
    PROFILE_INTEGRITY_INVALID,
    PROFILE_INTEGRITY_VERIFIED,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE


SYNTHETIC_RESUME = b"Synthetic resume text for ordinary readback validation\n"
GENERIC_ID = "ordinary-readback-generic-v1"
PROVIDER_ID = "ordinary-readback-provider-v1"
TAMPERED_EVIDENCE = b"tampered synthetic canonical evidence bytes\n"


def generic_profile():
    evidence = b"Synthetic canonical local parser contract evidence.\n"
    profile = {
        "schema_version": 1,
        "provider": None,
        "version": "1.0.0",
        "effective_from": "2026-01-01",
        "expires_on": "2027-12-31",
        "evidence": [{
            "id": "local-parser-contract",
            "source": "canonical://mjobs/synthetic-ordinary-contract/v1",
            "sha256": hashlib.sha256(evidence).hexdigest(),
        }],
        "rules": [
            {
                "id": "ordinary-format",
                "scope": "GENERIC",
                "evaluator": "LOCAL_FORMAT_SUPPORTED",
                "confidence": 1.0,
                "explanation": "The local resume parser accepts this file format.",
                "evidence_refs": ["local-parser-contract"],
            },
            {
                "id": "ordinary-text",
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


def provider_profile():
    evidence = b"Synthetic canonical unverified provider evidence.\n"
    profile = {
        "schema_version": 1,
        "provider": "greenhouse",
        "version": "1.0.0",
        "effective_from": "2026-01-01",
        "expires_on": "2027-12-31",
        "evidence": [{
            "id": "provider-evidence",
            "source": "canonical://mjobs/synthetic-unverified-provider/v1",
            "sha256": hashlib.sha256(evidence).hexdigest(),
        }],
        "rules": [{
            "id": "provider-rule",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.75,
            "explanation": "Synthetic unverified provider rule remains UNKNOWN.",
            "evidence_refs": ["provider-evidence"],
        }],
    }
    return profile, {"provider-evidence": evidence}


class AtsOrdinaryReadbackValidation462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-ordinary-readback-"
        )
        self.root = Path(self.directory.name)
        self.database_url = (
            f"sqlite:///{(self.root / 'readback.sqlite').as_posix()}"
        )
        self.store = Store(self.database_url)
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
        generic, generic_content = generic_profile()
        register_ats_compatibility_profile(
            self.store,
            profile_id=GENERIC_ID,
            profile=generic,
            evidence_content=generic_content,
        )
        provider, provider_content = provider_profile()
        register_ats_compatibility_profile(
            self.store,
            profile_id=PROVIDER_ID,
            profile=provider,
            evidence_content=provider_content,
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

    def get(self, route, **params):
        response = self.client.get(
            f"/profiles/fixture/ats-resume-compatibility/{route}",
            params=params,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def profiles(self):
        body = self.get("profiles", as_of="2026-12-23")
        return {
            item["ats_profile_id"]: item for item in body["profiles"]
        }

    def evaluate(self, profile_id, *, provider=None):
        params = {
            "revision_id": self.resume["revision_id"],
            "as_of": "2026-12-23",
        }
        if provider is not None:
            params["ats_provider"] = provider
        else:
            params["ats_profile_id"] = profile_id
        return self.get("evaluation", **params)

    def snapshot(self):
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        upload_bytes = upload_path.read_bytes()
        return (
            self.store.workspace_status(),
            self.store.count("ats_compatibility_profiles"),
            self.store.count("ats_compatibility_profile_evidence"),
            upload_bytes,
            hashlib.sha256(upload_bytes).hexdigest(),
        )

    def assert_state_unchanged(self, before):
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        self.assertEqual(
            (
                self.store.workspace_status(),
                self.store.count("ats_compatibility_profiles"),
                self.store.count("ats_compatibility_profile_evidence"),
                upload_path.read_bytes(),
                hashlib.sha256(upload_path.read_bytes()).hexdigest(),
            ),
            before,
        )

    def assert_unknown_invalid(self, body):
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(
            body["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID"
        )
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["provider"])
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

    def test_valid_profiles_read_back_as_verified_and_evaluate_unchanged(self):
        before = self.snapshot()
        profiles = self.profiles()
        self.assertEqual(
            set(profiles),
            {GENERIC_ID, PROVIDER_ID, BUILTIN_PROFILE_ID},
        )
        self.assertEqual(
            profiles[GENERIC_ID]["integrity"], PROFILE_INTEGRITY_VERIFIED
        )
        self.assertEqual(
            profiles[PROVIDER_ID]["integrity"], PROFILE_INTEGRITY_VERIFIED
        )
        self.assertEqual(
            profiles[BUILTIN_PROFILE_ID]["integrity"],
            PROFILE_INTEGRITY_VERIFIED,
        )
        result = self.evaluate(GENERIC_ID)
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["score"], 100)
        self.assertEqual(
            result["score_label"], "Compatibility with MJobs' own parser"
        )
        self.assertIsNone(result["provider"])
        self.assertEqual(result["document_sha256"], self.resume["sha256"])
        self.assertTrue(result["document_unchanged"])
        provider_result = self.evaluate(PROVIDER_ID, provider="greenhouse")
        self.assertEqual(provider_result["status"], "UNKNOWN")
        self.assertEqual(provider_result["reason"], "NO_EVALUABLE_SIGNALS")
        self.assertIsNone(provider_result["score"])
        self.assert_state_unchanged(before)

    def test_malformed_stored_rules_fail_closed_on_readback_and_evaluation(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profiles)
                .where(ats_compatibility_profiles.c.id == GENERIC_ID)
                .values(rules=[{"id": "malformed-rule-only"}])
            )
        before = self.snapshot()
        profiles = self.profiles()
        profile = profiles[GENERIC_ID]
        self.assertEqual(profile["validity"], "INVALID_PROFILE")
        self.assertEqual(profile["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertEqual(
            profile["applicability"], PROFILE_APPLICABILITY_INVALID
        )
        self.assertEqual(profile["rules"], [])
        self.assertEqual(profile["evidence"], [])
        self.assertIsNone(profile["provider"])
        self.assertNotIn("malformed-rule-only", str(profile))
        self.assertTrue(any(
            "failed readback validation" in limitation
            for limitation in profile["limitations"]
        ))
        self.assertNotIn("malformed-rule-only", str(self.profiles()))
        body = self.evaluate(GENERIC_ID)
        self.assert_unknown_invalid(body)
        self.assertEqual(body["ats_profile_id"], GENERIC_ID)
        self.assertEqual(body["profile_scope"], "EXPLICIT_PROFILE")
        self.assert_state_unchanged(before)

    def test_malformed_evidence_metadata_or_missing_evidence_fails_closed(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profile_evidence)
                .where(
                    ats_compatibility_profile_evidence.c.profile_id
                    == PROVIDER_ID
                )
                .values(
                    source="",
                    sha256="z" * 64,
                    content=TAMPERED_EVIDENCE,
                )
            )
        before_provider = self.snapshot()
        profile = self.profiles()[PROVIDER_ID]
        self.assertEqual(profile["validity"], "INVALID_PROFILE")
        self.assertEqual(profile["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertEqual(profile["rules"], [])
        self.assertEqual(profile["evidence"], [])
        self.assertNotIn("z" * 64, str(profile))
        self.assertNotIn("provider-rule", str(profile))
        self.assert_unknown_invalid(self.evaluate(PROVIDER_ID))
        self.assert_state_unchanged(before_provider)

        with self.store.engine.begin() as connection:
            connection.execute(
                delete(ats_compatibility_profile_evidence).where(
                    ats_compatibility_profile_evidence.c.profile_id
                    == GENERIC_ID
                )
            )
        before_generic = self.snapshot()
        profile = self.profiles()[GENERIC_ID]
        self.assertEqual(profile["validity"], "INVALID_PROFILE")
        self.assertEqual(profile["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertEqual(profile["evidence"], [])
        self.assertEqual(profile["rules"], [])
        self.assert_unknown_invalid(self.evaluate(GENERIC_ID))
        self.assert_state_unchanged(before_generic)

    def test_tampered_evidence_content_reports_mismatch_without_hiding_contract(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profile_evidence)
                .where(
                    ats_compatibility_profile_evidence.c.profile_id
                    == PROVIDER_ID
                )
                .values(content=TAMPERED_EVIDENCE)
            )
        before = self.snapshot()
        profile = self.profiles()[PROVIDER_ID]
        self.assertEqual(profile["validity"], "EFFECTIVE")
        self.assertEqual(
            profile["integrity"], PROFILE_INTEGRITY_EVIDENCE_MISMATCH
        )
        self.assertEqual(profile["provider"], "greenhouse")
        self.assertEqual(
            profile["applicability"], "PROVIDER_SCOPED_UNVERIFIED"
        )
        self.assertEqual(
            [rule["id"] for rule in profile["rules"]], ["provider-rule"]
        )
        self.assertEqual(len(profile["evidence"]), 1)
        self.assertIn(
            "Stored profile evidence bytes no longer match",
            " ".join(profile["limitations"]),
        )
        self.assertNotIn("ordinary-readback", str(profile["evidence"]))
        self.assert_unknown_invalid(self.evaluate(PROVIDER_ID))
        self.assert_state_unchanged(before)

    def test_unsupported_provider_row_fails_closed_without_echoing_vendor(self):
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profiles)
                .where(ats_compatibility_profiles.c.id == PROVIDER_ID)
                .values(
                    provider="synthetic_unknown_vendor",
                    scope_key="synthetic_unknown_vendor",
                )
            )
        before = self.snapshot()
        profile = self.profiles()[PROVIDER_ID]
        self.assertEqual(profile["validity"], "INVALID_PROFILE")
        self.assertEqual(profile["integrity"], PROFILE_INTEGRITY_INVALID)
        self.assertIsNone(profile["provider"])
        self.assertEqual(profile["rules"], [])
        self.assertEqual(profile["evidence"], [])
        self.assertNotIn("synthetic_unknown_vendor", str(profile))
        self.assert_unknown_invalid(self.evaluate(PROVIDER_ID))
        self.assert_state_unchanged(before)


if __name__ == "__main__":
    unittest.main()
