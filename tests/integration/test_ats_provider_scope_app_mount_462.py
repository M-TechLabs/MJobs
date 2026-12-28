"""Mounted create_app proof for provider-scoped local parser rules (MJ-REF-051).

Reuses the normal mounted synthetic create_app fixture from the ATS
compatibility app-mount tests. A provider profile whose local format/text
rules are declared PROVIDER scope must fail closed through the mounted
evaluation route: no local parser observation may establish provider
applicability, and document bytes and profile provenance must remain unchanged.
"""
from pathlib import Path
import hashlib
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    AtsCompatibilityRegistry,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_ats_resume_compatibility_462_api import (
    SYNTHETIC_RESUME,
    compatibility_profile,
)
from tests.integration.test_spine import PROFILE


class AtsProviderScopeAppMount462Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-ats-provider-scope-mount-"
        )
        self.root = Path(self.directory.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'mount.sqlite').as_posix()}"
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
        profile, evidence_content = compatibility_profile(
            provider="greenhouse", version="2.0.0"
        )
        profile["rules"] = [
            {**rule, "scope": "PROVIDER"}
            for rule in profile["rules"]
            if rule["scope"] == "GENERIC"
        ]
        register_ats_compatibility_profile(
            self.store,
            profile_id="greenhouse-scope-v1",
            profile=profile,
            evidence_content=evidence_content,
        )
        self.profile = profile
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

    def test_provider_scoped_local_parser_rules_are_unknown_through_create_app(self):
        before_status = self.store.workspace_status()
        before_resolved = AtsCompatibilityRegistry(self.store).resolve_profile(
            "greenhouse-scope-v1"
        )
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        before_bytes = upload_path.read_bytes()
        before_sha256 = hashlib.sha256(before_bytes).hexdigest()
        self.assertEqual(before_sha256, self.resume["sha256"])

        response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "greenhouse",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], "greenhouse-scope-v1")
        self.assertEqual(body["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(body["requested_ats_provider"], "greenhouse")
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], "NO_EVALUABLE_SIGNALS")
        self.assertIsNone(body["provider"])
        self.assertIsNone(body["score"])
        self.assertIsNone(body["score_kind"])
        self.assertIsNone(body["score_label"])
        self.assertIsNone(body["scoring_explanation"])
        self.assertEqual([item["id"] for item in body["signals"]], ["format", "text"])
        for signal in body["signals"]:
            self.assertEqual(signal["scope"], "PROVIDER")
            self.assertEqual(signal["status"], "UNKNOWN")
            self.assertEqual(signal["reason"], "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE")
            self.assertEqual(signal["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")

        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertTrue(body["read_only"])
        local_source = next(
            source for source in self.profile["evidence"]
            if source["id"] == "local-parser-contract"
        )
        self.assertEqual(body["profile"]["evidence"], [{
            "id": "local-parser-contract",
            "source": local_source["source"],
            "sha256": local_source["sha256"],
        }])
        self.assertEqual(self.store.workspace_status(), before_status)
        self.assertEqual(
            AtsCompatibilityRegistry(self.store).resolve_profile(
                "greenhouse-scope-v1"
            ),
            before_resolved,
        )
        self.assertEqual(upload_path.read_bytes(), before_bytes)
        self.assertEqual(
            hashlib.sha256(upload_path.read_bytes()).hexdigest(),
            before_sha256,
        )

    def test_persisted_scoped_rules_stay_unknown_after_sqlite_store_and_app_reopen(self):
        generic_profile, generic_content = compatibility_profile(version="1.0.0")
        register_ats_compatibility_profile(
            self.store,
            profile_id="generic-reopen-control-v1",
            profile=generic_profile,
            evidence_content=generic_content,
        )
        database_url = f"sqlite:///{(self.root / 'mount.sqlite').as_posix()}"
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        before_bytes = upload_path.read_bytes()
        before_provider = AtsCompatibilityRegistry(self.store).resolve_profile(
            "greenhouse-scope-v1"
        )
        before_generic = AtsCompatibilityRegistry(self.store).resolve_profile(
            "generic-reopen-control-v1"
        )

        self.client.close()
        self.store.engine.dispose()
        self.store = Store(database_url)
        self.client = TestClient(create_app(
            self.store,
            "http://127.0.0.1:1",
            self.root,
            operation_mode="FIXTURE",
        ))

        listed = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": "2026-12-18"},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        listed_profiles = {
            item["ats_profile_id"]: item for item in listed.json()["profiles"]
        }
        self.assertEqual(
            [rule["scope"] for rule in listed_profiles["greenhouse-scope-v1"]["rules"]],
            ["PROVIDER", "PROVIDER"],
        )
        self.assertEqual(
            listed_profiles["greenhouse-scope-v1"]["applicability"],
            "PROVIDER_SCOPED_UNVERIFIED",
        )
        self.assertEqual(
            [rule["scope"] for rule in listed_profiles["generic-reopen-control-v1"]["rules"]],
            ["GENERIC", "GENERIC"],
        )
        self.assertEqual(
            listed_profiles["generic-reopen-control-v1"]["applicability"],
            "GENERIC_LOCAL_ONLY",
        )
        self.assertEqual(
            AtsCompatibilityRegistry(self.store).resolve_profile("greenhouse-scope-v1"),
            before_provider,
        )
        self.assertEqual(
            AtsCompatibilityRegistry(self.store).resolve_profile(
                "generic-reopen-control-v1"
            ),
            before_generic,
        )

        provider_response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "greenhouse",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(provider_response.status_code, 200, provider_response.text)
        provider_body = provider_response.json()
        self.assertEqual(provider_body["ats_profile_id"], "greenhouse-scope-v1")
        self.assertEqual(provider_body["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(provider_body["status"], "UNKNOWN")
        self.assertEqual(provider_body["reason"], "NO_EVALUABLE_SIGNALS")
        self.assertIsNone(provider_body["provider"])
        self.assertIsNone(provider_body["score"])
        self.assertIsNone(provider_body["score_kind"])
        self.assertIsNone(provider_body["score_label"])
        self.assertIsNone(provider_body["scoring_explanation"])
        self.assertEqual(
            [item["id"] for item in provider_body["signals"]],
            ["format", "text"],
        )
        for signal in provider_body["signals"]:
            self.assertEqual(signal["scope"], "PROVIDER")
            self.assertEqual(signal["status"], "UNKNOWN")
            self.assertEqual(
                signal["reason"],
                "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
            )
            self.assertEqual(
                signal["applicability"],
                "UNKNOWN_PROVIDER_APPLICABILITY",
            )
        self.assertEqual(provider_body["document_sha256"], self.resume["sha256"])
        self.assertEqual(provider_body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(provider_body["document_unchanged"])
        self.assertTrue(provider_body["read_only"])

        generic_response = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "lever",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(generic_response.status_code, 200, generic_response.text)
        generic_body = generic_response.json()
        self.assertEqual(generic_body["ats_profile_id"], "generic-reopen-control-v1")
        self.assertEqual(generic_body["profile_scope"], "GENERIC_FALLBACK")
        self.assertEqual(generic_body["requested_ats_provider"], "lever")
        self.assertEqual(generic_body["status"], "AVAILABLE")
        self.assertEqual(generic_body["reason"], "EVIDENCE_BOUND_OBSERVATIONS")
        self.assertIsNone(generic_body["provider"])
        self.assertEqual(generic_body["score"], 100)
        self.assertEqual(
            generic_body["score_kind"],
            "LOCAL_FORMAT_PARSE_COMPATIBILITY",
        )
        self.assertEqual(
            generic_body["score_label"],
            "Compatibility with MJobs' own parser",
        )
        self.assertEqual(
            [item["id"] for item in generic_body["signals"]],
            ["format", "text"],
        )
        for signal in generic_body["signals"]:
            self.assertEqual(signal["scope"], "GENERIC")
            self.assertEqual(signal["status"], "OBSERVED")
            self.assertEqual(signal["applicability"], "APPLICABLE")
        self.assertEqual(generic_body["document_sha256"], self.resume["sha256"])
        self.assertEqual(generic_body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(generic_body["document_unchanged"])
        self.assertTrue(generic_body["read_only"])
        self.assertEqual(upload_path.read_bytes(), before_bytes)


if __name__ == "__main__":
    unittest.main()
