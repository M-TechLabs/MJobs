"""Mounted provider evidence source/readback regression for MJ-REF-051 (#462).

Registers two versions of one provider-scoped synthetic profile in normal
SQLite persistence: an older effective profile and a newer stale profile whose
stored provider evidence uses a distinct canonical source and content. A
re-registration of the stored profile with a source-mismatched provider
evidence entry is refused, leaving both stored profiles and their readback
unchanged. After a fresh Store/create_app reopen, the mounted readback keeps
each version's own provenance, provider evaluation selects the older effective
profile, and explicit evaluation of the stale stored profile stays UNKNOWN.
Only synthetic data, local SQLite and the normal mounted API are used.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    AtsCompatibilityRegistry,
    AtsCompatibilityRegistryError,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE


SYNTHETIC_RESUME = b"Synthetic resume text for provider evidence readback\n"
PROVIDER = "workday"
OLDER_PROFILE_ID = "workday-evidence-v1"
NEWER_PROFILE_ID = "workday-evidence-v2"
OLDER_GENERIC_EVIDENCE = (
    b"Synthetic local parser contract evidence for the older profile version.\n"
)
OLDER_PROVIDER_EVIDENCE = (
    b"Synthetic unverified provider evidence for the older profile version.\n"
)
NEWER_GENERIC_EVIDENCE = (
    b"Synthetic local parser contract evidence for the newer profile version.\n"
)
NEWER_PROVIDER_EVIDENCE = (
    b"Synthetic unverified provider evidence for the newer profile version.\n"
)
CONFLICT_PROVIDER_SOURCE = (
    "canonical://mjobs/synthetic-source-mismatched/provider-evidence/v2"
)


def provider_profile(
    *,
    version,
    effective_from,
    expires_on,
    source_version,
    generic_evidence,
    provider_evidence,
):
    evidence = [
        {
            "id": "local-parser-contract",
            "source": (
                "canonical://mjobs/synthetic-local-parser-contract/"
                f"{source_version}"
            ),
            "sha256": hashlib.sha256(generic_evidence).hexdigest(),
        },
        {
            "id": "provider-evidence",
            "source": (
                "canonical://mjobs/synthetic-unverified-provider-evidence/"
                f"{source_version}"
            ),
            "sha256": hashlib.sha256(provider_evidence).hexdigest(),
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
        {
            "id": "vendor-rule",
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
        "provider": PROVIDER,
        "version": version,
        "effective_from": effective_from,
        "expires_on": expires_on,
        "evidence": evidence,
        "rules": rules,
    }
    content = {
        "local-parser-contract": generic_evidence,
        "provider-evidence": provider_evidence,
    }
    return profile, content


class AtsProviderEvidenceSourceReadback462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-provider-evidence-source-"
        )
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'readback.sqlite').as_posix()}"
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
        self.older_profile, self.older_content = provider_profile(
            version="1.0.0",
            effective_from="2026-01-01",
            expires_on="2027-12-31",
            source_version="v1",
            generic_evidence=OLDER_GENERIC_EVIDENCE,
            provider_evidence=OLDER_PROVIDER_EVIDENCE,
        )
        self.newer_profile, self.newer_content = provider_profile(
            version="2.0.0",
            effective_from="2026-06-01",
            expires_on="2026-12-13",
            source_version="v2",
            generic_evidence=NEWER_GENERIC_EVIDENCE,
            provider_evidence=NEWER_PROVIDER_EVIDENCE,
        )
        register_ats_compatibility_profile(
            self.store,
            profile_id=OLDER_PROFILE_ID,
            profile=self.older_profile,
            evidence_content=self.older_content,
        )
        self.registered_newer = register_ats_compatibility_profile(
            self.store,
            profile_id=NEWER_PROFILE_ID,
            profile=self.newer_profile,
            evidence_content=self.newer_content,
        )
        self.conflicting_profile, self.conflicting_content = provider_profile(
            version="2.0.0",
            effective_from="2026-06-01",
            expires_on="2026-12-13",
            source_version="v2",
            generic_evidence=NEWER_GENERIC_EVIDENCE,
            provider_evidence=NEWER_PROVIDER_EVIDENCE,
        )
        self.conflicting_profile["evidence"][1]["source"] = (
            CONFLICT_PROVIDER_SOURCE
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

    def path(self, route):
        return f"/profiles/fixture/ats-resume-compatibility/{route}"

    def get(self, route, **params):
        response = self.client.get(self.path(route), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def expected_evidence(self, profile):
        return [
            {
                "id": source["id"],
                "source": source["source"],
                "sha256": source["sha256"],
            }
            for source in sorted(
                profile["evidence"], key=lambda item: item["id"]
            )
        ]

    def assert_profiles_listing(self, response):
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["as_of"], "2026-12-18")
        self.assertIn(PROVIDER, body["supported_ats_providers"])
        profiles = {
            item["ats_profile_id"]: item for item in body["profiles"]
        }
        self.assertEqual(
            [item["ats_profile_id"] for item in body["profiles"]],
            [OLDER_PROFILE_ID, NEWER_PROFILE_ID, BUILTIN_PROFILE_ID],
        )
        older = profiles[OLDER_PROFILE_ID]
        self.assertEqual(older["provider"], PROVIDER)
        self.assertEqual(older["applicability"], "PROVIDER_SCOPED_UNVERIFIED")
        self.assertEqual(older["version"], "1.0.0")
        self.assertEqual(older["validity"], "EFFECTIVE")
        self.assertEqual(
            [rule["scope"] for rule in older["rules"]],
            ["GENERIC", "GENERIC", "PROVIDER"],
        )
        self.assertEqual(
            [rule["confidence"] for rule in older["rules"]],
            [1.0, 1.0, 0.75],
        )
        self.assertEqual(
            older["evidence"], self.expected_evidence(self.older_profile)
        )
        newer = profiles[NEWER_PROFILE_ID]
        self.assertEqual(newer["provider"], PROVIDER)
        self.assertEqual(newer["applicability"], "PROVIDER_SCOPED_UNVERIFIED")
        self.assertEqual(newer["version"], "2.0.0")
        self.assertEqual(newer["validity"], "STALE")
        self.assertEqual(
            newer["evidence"], self.expected_evidence(self.newer_profile)
        )
        self.assertEqual(newer["evidence"], self.registered_newer["evidence"])
        self.assertNotIn(
            CONFLICT_PROVIDER_SOURCE,
            [source["source"] for source in newer["evidence"]],
        )
        builtin = profiles[BUILTIN_PROFILE_ID]
        self.assertIsNone(builtin["provider"])
        self.assertEqual(builtin["applicability"], "GENERIC_LOCAL_ONLY")
        self.assertNotIn(
            OLDER_PROVIDER_EVIDENCE.decode().strip(), response.text
        )
        self.assertNotIn(
            NEWER_PROVIDER_EVIDENCE.decode().strip(), response.text
        )

    def test_source_mismatched_provider_reregistration_is_refused_and_older_readback_survives_reopen(self):
        registry = AtsCompatibilityRegistry(self.store)
        before_status = self.store.workspace_status()
        before_counts = (
            self.store.count("ats_compatibility_profiles"),
            self.store.count("ats_compatibility_profile_evidence"),
        )
        before_older = registry.resolve_profile(OLDER_PROFILE_ID)
        before_newer = registry.resolve_profile(NEWER_PROFILE_ID)
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        before_bytes = upload_path.read_bytes()
        before_sha256 = hashlib.sha256(before_bytes).hexdigest()
        self.assertEqual(before_sha256, self.resume["sha256"])

        with self.assertRaises(AtsCompatibilityRegistryError) as refused:
            register_ats_compatibility_profile(
                self.store,
                profile_id=NEWER_PROFILE_ID,
                profile=self.conflicting_profile,
                evidence_content=self.conflicting_content,
            )
        self.assertEqual(
            refused.exception.code, "ATS_COMPATIBILITY_PROFILE_CONFLICT"
        )
        self.assertEqual(refused.exception.status_code, 409)
        self.assertEqual(
            (
                self.store.count("ats_compatibility_profiles"),
                self.store.count("ats_compatibility_profile_evidence"),
            ),
            before_counts,
        )
        self.assertEqual(registry.resolve_profile(OLDER_PROFILE_ID), before_older)
        self.assertEqual(registry.resolve_profile(NEWER_PROFILE_ID), before_newer)
        self.assertEqual(self.store.workspace_status(), before_status)

        # Reopen the SQLite store and mounted app before readback/evaluation.
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="FIXTURE",
        ))

        self.assert_profiles_listing(
            self.get("profiles", as_of="2026-12-18")
        )

        # The older effective profile is selected over the newer stale profile.
        response = self.get(
            "evaluation",
            revision_id=self.resume["revision_id"],
            ats_provider=PROVIDER,
            as_of="2026-12-18",
        )
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], OLDER_PROFILE_ID)
        self.assertEqual(body["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(body["requested_ats_provider"], PROVIDER)
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["reason"], "EVIDENCE_BOUND_OBSERVATIONS")
        self.assertIsNone(body["provider"])
        self.assertEqual(body["profile"]["version"], "1.0.0")
        self.assertEqual(
            body["profile"]["evidence"],
            self.expected_evidence(self.older_profile),
        )
        self.assertEqual(body["score"], 100)
        self.assertEqual(
            body["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY"
        )
        self.assertEqual(
            body["score_label"], "Compatibility with MJobs' own parser"
        )
        self.assertEqual(
            [signal["status"] for signal in body["signals"]],
            ["OBSERVED", "OBSERVED", "UNKNOWN"],
        )
        vendor_signal = body["signals"][2]
        self.assertEqual(vendor_signal["id"], "vendor-rule")
        self.assertEqual(
            vendor_signal["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY"
        )
        self.assertEqual(
            vendor_signal["reason"],
            "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
        )
        self.assertEqual(
            body["scoring_explanation"]["eligible_signal_ids"],
            ["format", "text"],
        )
        self.assertEqual(
            body["scoring_explanation"]["excluded_unknown_signal_ids"],
            ["vendor-rule"],
        )
        self.assertEqual(body["scoring_explanation"]["denominator"], 2.0)
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        self.assertNotIn(
            "canonical://mjobs/synthetic-unverified-provider-evidence/v2",
            str(body["profile"]["evidence"]),
        )
        self.assertNotIn(
            NEWER_PROVIDER_EVIDENCE.decode().strip(), response.text
        )

        # The stored newer profile remains readable but fails closed by date.
        stale = self.get(
            "evaluation",
            revision_id=self.resume["revision_id"],
            ats_profile_id=NEWER_PROFILE_ID,
            as_of="2026-12-18",
        )
        stale_body = stale.json()
        self.assertEqual(stale_body["owner_profile_id"], "fixture")
        self.assertEqual(stale_body["ats_profile_id"], NEWER_PROFILE_ID)
        self.assertEqual(stale_body["profile_scope"], "EXPLICIT_PROFILE")
        self.assertIsNone(stale_body["requested_ats_provider"])
        self.assertEqual(stale_body["status"], "UNKNOWN")
        self.assertEqual(stale_body["reason"], "PROFILE_STALE")
        self.assertIsNone(stale_body["provider"])
        self.assertEqual(stale_body["signals"], [])
        self.assertIsNone(stale_body["score"])
        self.assertIsNone(stale_body["score_kind"])
        self.assertIsNone(stale_body["score_label"])
        self.assertIsNone(stale_body["scoring_explanation"])
        self.assertNotIn("profile", stale_body)
        self.assertEqual(stale_body["document_sha256"], self.resume["sha256"])
        self.assertEqual(
            stale_body["input_sha256_after"], self.resume["sha256"]
        )
        self.assertTrue(stale_body["document_unchanged"])
        self.assertTrue(stale_body["read_only"])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            stale_body["limitations"][0],
        )

        # All reads left durable profiles, workspace metadata and bytes intact.
        self.assertEqual(
            (
                self.store.count("ats_compatibility_profiles"),
                self.store.count("ats_compatibility_profile_evidence"),
            ),
            before_counts,
        )
        self.assertEqual(self.store.workspace_status(), before_status)
        registry = AtsCompatibilityRegistry(self.store)
        self.assertEqual(registry.resolve_profile(OLDER_PROFILE_ID), before_older)
        self.assertEqual(registry.resolve_profile(NEWER_PROFILE_ID), before_newer)
        self.assertEqual(upload_path.read_bytes(), before_bytes)
        self.assertEqual(
            hashlib.sha256(upload_path.read_bytes()).hexdigest(),
            before_sha256,
        )


if __name__ == "__main__":
    unittest.main()
