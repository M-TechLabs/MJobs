"""Durable registry, read-only API and negative controls for MJ-REF-051."""
import hashlib
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.ats_resume_compatibility import create_ats_resume_compatibility_router
from packages.persistence.ats_compatibility import (
    ats_compatibility_profile_evidence,
    ats_compatibility_profiles,
)
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    BUILTIN_PROFILE_VERSION,
    AtsCompatibilityRegistry,
    AtsCompatibilityRegistryError,
    register_ats_compatibility_profile,
)
from services.documents.ats_resume_compatibility import (
    _FORMATS,
    _PROVIDERS,
    MAX_DOCUMENT_BYTES,
)
from services.documents.uploads import read_resume, save_resume
from tests.integration.test_spine import PROFILE


SYNTHETIC_RESUME = b"Synthetic resume text for compatibility observations\n"
EMPTY_RESUME = b"   \n"
OTHER_RESUME = b"Other profile private synthetic resume\n"


def compatibility_profile(
    *,
    provider=None,
    version="1.0.0",
    effective_from="2026-01-01",
    expires_on="2027-12-31",
    extra_rules=(),
):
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
            "sha256": hashlib.sha256(evidence_content["local-parser-contract"]).hexdigest(),
        },
        {
            "id": "provider-evidence",
            "source": "canonical://mjobs/unverified-provider-rule-note/v1",
            "sha256": hashlib.sha256(evidence_content["provider-evidence"]).hexdigest(),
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
            "explanation": "The local parser reported readable text for these exact bytes.",
            "evidence_refs": ["local-parser-contract"],
        },
    ]
    if provider:
        rules.append({
            "id": "vendor-format",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.0,
            "explanation": "No verified provider rule is available.",
            "evidence_refs": ["provider-evidence"],
        })
    rules.extend(extra_rules)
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


def synthetic_docx(text):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return stream.getvalue()


def synthetic_pdf(text):
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(data)
    data += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    data += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, xref)
    return bytes(data)


class AtsCompatibilityBuiltInProfileTests(unittest.TestCase):
    """A workspace where nothing was registered, as in a real installation."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-ats-builtin-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'builtin.sqlite').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        app = FastAPI()
        app.include_router(create_ats_resume_compatibility_router(self.store, self.root))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def get(self, route, **params):
        response = self.client.get(
            f"/profiles/fixture/ats-resume-compatibility/{route}", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_builtin_profile_is_listed_with_evidence_without_writing_rows(self):
        before = self.store.workspace_status()
        listed = self.get("profiles", as_of="2026-12-23")["profiles"]
        self.assertEqual([item["ats_profile_id"] for item in listed], [BUILTIN_PROFILE_ID])
        profile = listed[0]
        self.assertIsNone(profile["provider"])
        self.assertEqual(profile["applicability"], "GENERIC_LOCAL_ONLY")
        self.assertEqual(profile["version"], BUILTIN_PROFILE_VERSION)
        self.assertEqual(profile["validity"], "EFFECTIVE")
        self.assertEqual({rule["scope"] for rule in profile["rules"]}, {"GENERIC"})
        resolved = AtsCompatibilityRegistry(self.store).resolve_profile(BUILTIN_PROFILE_ID)
        contract = resolved["evidence_content"]["mjobs-local-parser-contract"]
        self.assertEqual(profile["evidence"][0]["sha256"], hashlib.sha256(contract).hexdigest())
        # The contract text must stay true of the parser it describes.
        self.assertEqual(_FORMATS, {"pdf", "docx", "txt"})
        self.assertEqual(MAX_DOCUMENT_BYTES, 10 * 1024 * 1024)
        self.assertIn(b"PDF, DOCX and UTF-8 TXT files of at most 10 MiB", contract)
        self.assertIn(
            b"does not predict how any employer or vendor system reads a resume",
            contract,
        )
        for vendor in _PROVIDERS:
            self.assertNotIn(vendor.encode("ascii"), contract.lower())
        self.assertEqual(self.store.workspace_status(), before)

    def test_synthetic_documents_are_scored_and_left_unchanged(self):
        cases = (
            ("resume.txt", "text/plain", b"Synthetic resume text\n", 100),
            ("resume.pdf", "application/pdf", synthetic_pdf("Synthetic resume text"), 100),
            ("resume.docx",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
             synthetic_docx("Synthetic resume text"), 100),
            ("blank.pdf", "application/pdf", synthetic_pdf(""), 50),
        )
        for filename, media_type, content, score in cases:
            with self.subTest(filename=filename):
                stored = save_resume(
                    self.store, self.root, "fixture", filename, media_type, content)
                result = self.get(
                    "evaluation", resume_id=stored["id"],
                    ats_profile_id=BUILTIN_PROFILE_ID, as_of="2026-12-23")
                self.assertEqual(result["score"], score, result["signals"])
                self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
                self.assertIsNone(result["provider"])
                self.assertEqual(result["profile"]["evidence"][0]["id"],
                                 "mjobs-local-parser-contract")
                self.assertEqual(result["profile"]["evidence"][0]["source"],
                                 "mjobs://built-in/local-parser-contract/1")
                self.assertRegex(result["profile"]["evidence"][0]["sha256"],
                                 r"^[0-9a-f]{64}$")
                self.assertEqual(result["document_sha256"], hashlib.sha256(content).hexdigest())
                self.assertTrue(result["document_unchanged"])
                _, after = read_resume(self.store, self.root, "fixture", stored["id"])
                self.assertEqual(after, content)

    def test_parser_timeout_or_start_failure_is_unknown_and_withholds_score(self):
        content = synthetic_pdf("Synthetic resume text")
        stored = save_resume(
            self.store, self.root, "fixture", "resume.pdf", "application/pdf", content)
        outcomes = (
            ("timeout", subprocess.TimeoutExpired("parser", 15)),
            ("start_failure", OSError("synthetic launch failure")),
        )
        for label, outcome in outcomes:
            with self.subTest(outcome=label), patch(
                "services.career_profile.extraction._run_parser_process",
                side_effect=outcome,
            ):
                result = self.get(
                    "evaluation", resume_id=stored["id"], ats_provider="greenhouse",
                    as_of="2026-12-23")
            self.assertEqual(result["status"], "AVAILABLE")
            self.assertEqual(result["profile_scope"], "GENERIC_FALLBACK")
            self.assertEqual(result["ats_profile_id"], BUILTIN_PROFILE_ID)
            self.assertEqual(result["requested_ats_provider"], "greenhouse")
            self.assertIsNone(result["provider"])
            self.assertEqual([item["status"] for item in result["signals"]],
                             ["OBSERVED", "UNKNOWN"])
            self.assertEqual(result["signals"][1]["reason"],
                             "LOCAL_PARSER_OBSERVATION_UNKNOWN")
            self.assertIsNone(result["score"])
            self.assertIsNone(result["score_kind"])
            self.assertIsNone(result["score_label"])
            self.assertIsNone(result["scoring_explanation"])
            self.assertEqual(result["document_sha256"], stored["sha256"])
            self.assertEqual(result["input_sha256_after"], stored["sha256"])
            self.assertTrue(result["document_unchanged"])
            _, after = read_resume(self.store, self.root, "fixture", stored["id"])
            self.assertEqual(after, content)

    def test_unreadable_pdf_is_not_observed_rather_than_parser_unknown(self):
        content = b"%PDF-1.4\nnot a readable pdf\n%%EOF\n"
        stored = save_resume(
            self.store, self.root, "fixture", "broken.pdf", "application/pdf", content)
        result = self.get(
            "evaluation", resume_id=stored["id"], ats_profile_id=BUILTIN_PROFILE_ID,
            as_of="2026-12-23")
        self.assertEqual([item["status"] for item in result["signals"]],
                         ["OBSERVED", "NOT_OBSERVED"])
        self.assertEqual(result["signals"][1]["reason"],
                         "LOCAL_TEXT_EXTRACTION_NOT_READY")
        self.assertEqual(result["score"], 50)
        self.assertEqual(result["document_sha256"], stored["sha256"])
        self.assertTrue(result["document_unchanged"])

    def test_builtin_profile_before_its_effective_date_reports_no_score(self):
        stored = save_resume(
            self.store, self.root, "fixture", "resume.txt", "text/plain", SYNTHETIC_RESUME)
        result = self.get(
            "evaluation", resume_id=stored["id"], ats_provider="greenhouse",
            as_of="2026-12-21")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "PROFILE_NOT_YET_EFFECTIVE")
        self.assertEqual(result["signals"], [])
        self.assertIsNone(result["score"])

    def test_builtin_identity_cannot_be_registered_over(self):
        profile, content = compatibility_profile(version=BUILTIN_PROFILE_VERSION)
        with self.assertRaises(AtsCompatibilityRegistryError) as version_taken:
            register_ats_compatibility_profile(
                self.store, profile_id="shadow", profile=profile, evidence_content=content)
        profile, content = compatibility_profile()
        with self.assertRaises(AtsCompatibilityRegistryError) as id_taken:
            register_ats_compatibility_profile(
                self.store, profile_id=BUILTIN_PROFILE_ID, profile=profile,
                evidence_content=content)
        self.assertEqual(version_taken.exception.status_code, 409)
        self.assertEqual(id_taken.exception.status_code, 409)
        self.assertEqual(self.store.count("ats_compatibility_profiles"), 0)

    def test_versions_with_equal_effective_date_are_ordered_numerically(self):
        for version in ("1.10.0", "1.9.0"):
            profile, content = compatibility_profile(provider="ashby", version=version)
            register_ats_compatibility_profile(
                self.store, profile_id=f"ashby-{version}", profile=profile,
                evidence_content=content)
        stored = save_resume(
            self.store, self.root, "fixture", "resume.txt", "text/plain", SYNTHETIC_RESUME)
        result = self.get(
            "evaluation", resume_id=stored["id"], ats_provider="ashby", as_of="2026-12-23")
        self.assertEqual(result["profile"]["version"], "1.10.0")


class AtsCompatibilityApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-ats-compat-")
        self.root = Path(self.directory.name)
        self.url = f"sqlite:///{(self.root / 'ats-compat.sqlite').as_posix()}"
        self.store = Store(self.url)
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
        self.txt_resume = save_resume(
            self.store, self.root, "fixture", "resume.txt", "text/plain", SYNTHETIC_RESUME
        )
        self.empty_resume = save_resume(
            self.store, self.root, "fixture", "empty.txt", "text/plain", EMPTY_RESUME
        )
        self.other_resume = save_resume(
            self.store, self.root, "other", "other.txt", "text/plain", OTHER_RESUME
        )
        generic_profile, generic_content = compatibility_profile()
        register_ats_compatibility_profile(
            self.store,
            profile_id="generic-v1",
            profile=generic_profile,
            evidence_content=generic_content,
        )
        provider_profile, provider_content = compatibility_profile(provider="greenhouse")
        register_ats_compatibility_profile(
            self.store,
            profile_id="greenhouse-v1",
            profile=provider_profile,
            evidence_content=provider_content,
        )
        app = FastAPI()
        app.include_router(create_ats_resume_compatibility_router(self.store, self.root))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def evaluation_url(self, profile_id="fixture"):
        return f"/profiles/{profile_id}/ats-resume-compatibility/evaluation"

    def profiles_url(self, profile_id="fixture"):
        return f"/profiles/{profile_id}/ats-resume-compatibility/profiles"

    def evaluate(self, **params):
        return self.client.get(self.evaluation_url(), params=params)

    def test_provider_scoped_local_checks_cannot_establish_ats_observations(self):
        profile, content = compatibility_profile(provider="greenhouse", version="2.0.0")
        profile["rules"] = [
            {**rule, "scope": "PROVIDER"} for rule in profile["rules"] if rule["scope"] == "GENERIC"
        ]
        register_ats_compatibility_profile(
            self.store, profile_id="greenhouse-v2", profile=profile, evidence_content=content
        )
        for resume in (self.txt_resume, self.empty_resume):
            with self.subTest(resume_id=resume["id"]):
                response = self.evaluate(
                    resume_id=resume["id"], ats_provider="greenhouse", as_of="2026-12-18"
                )
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                self.assertEqual(result["ats_profile_id"], "greenhouse-v2")
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["reason"], "NO_EVALUABLE_SIGNALS")
                self.assertIsNone(result["score"])
                self.assertEqual([signal["id"] for signal in result["signals"]], ["format", "text"])
                for signal in result["signals"]:
                    self.assertEqual(signal["status"], "UNKNOWN")
                    self.assertEqual(signal["reason"], "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE")
                    self.assertEqual(signal["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")
                self.assertEqual(result["input_sha256_after"], resume["sha256"])

    def test_registered_profile_readback_and_versions_are_durable(self):
        v2_profile, v2_content = compatibility_profile(
            provider="ashby", version="1.1.0", effective_from="2026-06-01"
        )
        v1_profile, v1_content = compatibility_profile(provider="ashby", version="1.0.0")
        registered_v1 = register_ats_compatibility_profile(
            self.store, profile_id="ashby-v1", profile=v1_profile, evidence_content=v1_content
        )
        registered_v2 = register_ats_compatibility_profile(
            self.store, profile_id="ashby-v2", profile=v2_profile, evidence_content=v2_content
        )
        self.assertEqual(registered_v1["version"], "1.0.0")
        self.assertEqual(registered_v2["version"], "1.1.0")
        self.assertEqual(registered_v2["applicability"], "PROVIDER_SCOPED_UNVERIFIED")
        self.assertEqual({item["id"] for item in registered_v2["evidence"]},
                         {"local-parser-contract", "provider-evidence"})
        self.assertTrue(all(item["sha256"] for item in registered_v2["evidence"]))
        self.assertNotIn("content", registered_v2)
        # Replaying the exact immutable registration is idempotent.
        replay = register_ats_compatibility_profile(
            self.store, profile_id="ashby-v2", profile=v2_profile, evidence_content=v2_content
        )
        self.assertEqual(replay, registered_v2)

        # Readback survives a fresh store/app handle and is ordered deterministically.
        reopened = Store(self.url)
        try:
            app = FastAPI()
            app.include_router(create_ats_resume_compatibility_router(reopened, self.root))
            with TestClient(app) as client:
                response = client.get(self.profiles_url(), params={"as_of": "2026-12-18"})
        finally:
            reopened.engine.dispose()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["as_of"], "2026-12-18")
        self.assertEqual(body["supported_ats_providers"], sorted(_PROVIDERS))
        self.assertIn("greenhouse", body["supported_ats_providers"])
        self.assertIn("workday", body["supported_ats_providers"])
        ids = [item["ats_profile_id"] for item in body["profiles"]]
        self.assertEqual(
            ids, ["generic-v1", "ashby-v1", "ashby-v2", "greenhouse-v1", BUILTIN_PROFILE_ID])
        ashby_v2 = next(item for item in body["profiles"] if item["ats_profile_id"] == "ashby-v2")
        self.assertEqual(ashby_v2["validity"], "EFFECTIVE")
        self.assertEqual(ashby_v2["version"], "1.1.0")
        self.assertEqual(ashby_v2["effective_from"], "2026-06-01")
        self.assertEqual(ashby_v2["expires_on"], "2027-12-31")
        self.assertEqual(
            [rule["id"] for rule in ashby_v2["rules"]],
            ["format", "text", "vendor-format"],
        )
        self.assertEqual(ashby_v2["rules"][2]["scope"], "PROVIDER")
        self.assertEqual(ashby_v2["rules"][2]["confidence"], 0.0)
        self.assertTrue(ashby_v2["limitations"])

        # Newest effective version is selected; an earlier as_of selects v1.
        latest = self.evaluate(resume_id=self.txt_resume["id"], ats_provider="ashby",
                               as_of="2026-12-18")
        earlier = self.evaluate(resume_id=self.txt_resume["id"], ats_provider="ashby",
                                as_of="2026-03-01")
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(earlier.status_code, 200, earlier.text)
        self.assertEqual(latest.json()["ats_profile_id"], "ashby-v2")
        self.assertEqual(latest.json()["profile"]["version"], "1.1.0")
        self.assertEqual(earlier.json()["ats_profile_id"], "ashby-v1")
        self.assertEqual(earlier.json()["profile"]["version"], "1.0.0")

    def test_local_observations_expose_evidence_limitations_and_unchanged_hash(self):
        before = self.store.workspace_status()
        audit_before = self.store.count("audit_events")
        response = self.evaluate(resume_id=self.txt_resume["id"], ats_profile_id="generic-v1",
                                 as_of="2026-12-18")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["reason"], "EVIDENCE_BOUND_OBSERVATIONS")
        self.assertEqual(result["owner_profile_id"], "fixture")
        self.assertEqual(result["ats_profile_id"], "generic-v1")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
        self.assertEqual(result["scoring_explanation"]["eligible_signal_ids"], ["format", "text"])
        self.assertEqual(result["document_sha256"], self.txt_resume["sha256"])
        self.assertEqual(result["input_sha256_after"], self.txt_resume["sha256"])
        self.assertTrue(result["document_unchanged"])
        self.assertTrue(result["read_only"])
        self.assertEqual([item["status"] for item in result["signals"]],
                         ["OBSERVED", "OBSERVED"])
        for signal in result["signals"]:
            self.assertTrue(signal["evidence_refs"])
            self.assertTrue(signal["explanation"])
            self.assertEqual(signal["applicability"], "APPLICABLE")
            self.assertEqual(signal["confidence"], 1.0)
        self.assertTrue(result["limitations"])
        self.assertIn("compatibility with MJobs' own parser", result["limitations"][0])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            result["limitations"][0],
        )
        self.assertIn("not an employer hiring score", result["limitations"][0])
        self.assertNotIn("hiring_score", result)
        self.assertNotIn("employer_score", result)
        self.assertNotIn("vendor_score", result)
        self.assertNotIn("content", str(result))
        # Read-only checks: workspace, audit, profile and stored document bytes unchanged.
        self.assertEqual(self.store.workspace_status(), before)
        self.assertEqual(self.store.count("audit_events"), audit_before)
        _, stored = read_resume(self.store, self.root, "fixture", self.txt_resume["id"])
        self.assertEqual(stored, SYNTHETIC_RESUME)
        self.assertEqual(hashlib.sha256(stored).hexdigest(), self.txt_resume["sha256"])

    def test_mixed_observed_not_observed_and_unknown_provider_rule(self):
        response = self.evaluate(
            resume_id=self.empty_resume["id"],
            ats_provider="greenhouse",
            as_of="2026-12-18",
        )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["ats_profile_id"], "greenhouse-v1")
        self.assertEqual(result["profile_scope"], "PROVIDER_PROFILE")
        self.assertEqual(result["requested_ats_provider"], "greenhouse")
        self.assertEqual([item["status"] for item in result["signals"]],
                         ["OBSERVED", "NOT_OBSERVED", "UNKNOWN"])
        self.assertEqual(result["signals"][1]["reason"],
                         "LOCAL_TEXT_EXTRACTION_NOT_READY")
        self.assertEqual(result["signals"][2]["applicability"],
                         "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertEqual(result["signals"][2]["reason"],
                         "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["score"], 50)
        self.assertEqual(result["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(result["scoring_explanation"]["excluded_unknown_signal_ids"], ["vendor-format"])
        self.assertEqual(result["document_sha256"], self.empty_resume["sha256"])
        self.assertEqual(result["input_sha256_after"], self.empty_resume["sha256"])

    def test_provider_fallback_prefers_registered_generic_then_builtin(self):
        fallback = self.evaluate(
            resume_id=self.txt_resume["id"], ats_provider="lever", as_of="2026-12-18"
        )
        self.assertEqual(fallback.status_code, 200, fallback.text)
        body = fallback.json()
        self.assertEqual(body["ats_profile_id"], "generic-v1")
        self.assertEqual(body["profile_scope"], "GENERIC_FALLBACK")
        self.assertEqual(body["requested_ats_provider"], "lever")
        self.assertIn("Vendor-specific resume profiles are moved to after 1.0", body["limitations"][-1])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            body["limitations"][-1],
        )
        self.assertEqual([item["scope"] for item in body["signals"]],
                         ["GENERIC", "GENERIC"])

        # With no generic profile registered, only the built-in local parser profile
        # applies. The requested provider stays UNKNOWN.
        with self.store.engine.begin() as connection:
            connection.execute(ats_compatibility_profiles.delete().where(
                ats_compatibility_profiles.c.id == "generic-v1"))
        builtin = self.evaluate(
            resume_id=self.txt_resume["id"], ats_provider="lever", as_of="2026-12-23"
        )
        self.assertEqual(builtin.status_code, 200, builtin.text)
        self.assertEqual(builtin.json()["ats_profile_id"], BUILTIN_PROFILE_ID)
        self.assertEqual(builtin.json()["profile_scope"], "GENERIC_FALLBACK")
        self.assertIsNone(builtin.json()["provider"])
        self.assertIn("Vendor-specific resume profiles are moved to after 1.0",
                      builtin.json()["limitations"][-1])
        self.assertEqual(builtin.json()["document_sha256"], self.txt_resume["sha256"])

    def test_unknown_provider_and_missing_explicit_profile_are_unknown(self):
        unknown = self.evaluate(
            resume_id=self.txt_resume["id"], ats_provider="imaginary_ats", as_of="2026-12-18"
        )
        self.assertEqual(unknown.status_code, 200, unknown.text)
        body = unknown.json()
        self.assertEqual(body["status"], "UNKNOWN")
        self.assertEqual(body["reason"], "UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER")
        self.assertEqual(body["signals"], [])
        self.assertIsNone(body["provider"])
        self.assertIsNone(body["score"])
        self.assertEqual(body["document_sha256"], self.txt_resume["sha256"])
        self.assertTrue(body["document_unchanged"])

        missing = self.evaluate(
            resume_id=self.txt_resume["id"], ats_profile_id="not-registered",
            as_of="2026-12-18",
        )
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json()["status"], "UNKNOWN")
        self.assertEqual(missing.json()["reason"], "TRUSTED_PROFILE_UNAVAILABLE")
        self.assertEqual(missing.json()["ats_profile_id"], "not-registered")
        self.assertEqual(missing.json()["document_sha256"], self.txt_resume["sha256"])
        self.assertIn("scoring_explanation", missing.json())
        self.assertIsNone(missing.json()["scoring_explanation"])

    def test_stale_not_yet_effective_and_invalid_date_are_unknown(self):
        stale_profile, stale_content = compatibility_profile(
            provider="workday", version="1.0.0", expires_on="2026-12-13"
        )
        register_ats_compatibility_profile(
            self.store, profile_id="workday-stale-v1",
            profile=stale_profile, evidence_content=stale_content,
        )
        future_profile, future_content = compatibility_profile(
            provider="icims", version="1.0.0", effective_from="2027-01-01"
        )
        register_ats_compatibility_profile(
            self.store, profile_id="icims-future-v1",
            profile=future_profile, evidence_content=future_content,
        )
        listed = self.client.get(self.profiles_url(), params={"as_of": "2026-12-18"})
        self.assertEqual(listed.status_code, 200, listed.text)
        validity = {item["ats_profile_id"]: item["validity"]
                    for item in listed.json()["profiles"]}
        self.assertEqual(validity["workday-stale-v1"], "STALE")
        self.assertEqual(validity["icims-future-v1"], "NOT_YET_EFFECTIVE")
        self.assertEqual(validity["generic-v1"], "EFFECTIVE")
        stale = self.evaluate(
            resume_id=self.txt_resume["id"], ats_provider="workday", as_of="2026-12-18"
        )
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertEqual(stale.json()["status"], "UNKNOWN")
        self.assertEqual(stale.json()["reason"], "PROFILE_STALE")
        self.assertEqual(stale.json()["signals"], [])
        self.assertEqual(stale.json()["document_sha256"], self.txt_resume["sha256"])
        self.assertTrue(stale.json()["document_unchanged"])
        self.assertIn("scoring_explanation", stale.json())
        self.assertIsNone(stale.json()["scoring_explanation"])

        future = self.evaluate(
            resume_id=self.txt_resume["id"], ats_provider="icims", as_of="2026-12-18"
        )
        self.assertEqual(future.json()["status"], "UNKNOWN")
        self.assertEqual(future.json()["reason"], "PROFILE_NOT_YET_EFFECTIVE")
        self.assertIn("scoring_explanation", future.json())
        self.assertIsNone(future.json()["scoring_explanation"])

        explicit_stale = self.evaluate(
            resume_id=self.txt_resume["id"], ats_profile_id="workday-stale-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(explicit_stale.status_code, 200, explicit_stale.text)
        self.assertEqual(explicit_stale.json()["status"], "UNKNOWN")
        self.assertEqual(explicit_stale.json()["reason"], "PROFILE_STALE")
        self.assertIn("scoring_explanation", explicit_stale.json())
        self.assertIsNone(explicit_stale.json()["scoring_explanation"])

        explicit_future = self.evaluate(
            resume_id=self.txt_resume["id"], ats_profile_id="icims-future-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(explicit_future.status_code, 200, explicit_future.text)
        self.assertEqual(explicit_future.json()["status"], "UNKNOWN")
        self.assertEqual(explicit_future.json()["reason"], "PROFILE_NOT_YET_EFFECTIVE")
        self.assertIn("scoring_explanation", explicit_future.json())
        self.assertIsNone(explicit_future.json()["scoring_explanation"])

        invalid_date = self.evaluate(
            resume_id=self.txt_resume["id"], ats_profile_id="generic-v1", as_of="2026-13-40"
        )
        self.assertEqual(invalid_date.status_code, 200, invalid_date.text)
        self.assertEqual(invalid_date.json()["status"], "UNKNOWN")
        self.assertEqual(invalid_date.json()["reason"], "EVALUATION_DATE_INVALID")
        self.assertEqual(invalid_date.json()["document_sha256"], self.txt_resume["sha256"])

    def test_tampered_or_malformed_persisted_profile_evidence_is_rejected_unknown(self):
        tampered_profile, tampered_content = compatibility_profile(provider="bamboohr")
        register_ats_compatibility_profile(
            self.store, profile_id="bamboohr-tampered-v1",
            profile=tampered_profile, evidence_content=tampered_content,
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profile_evidence)
                .where(ats_compatibility_profile_evidence.c.profile_id == "bamboohr-tampered-v1",
                       ats_compatibility_profile_evidence.c.evidence_id == "local-parser-contract")
                .values(content=b"tampered canonical evidence bytes")
            )
        tampered = self.evaluate(
            resume_id=self.txt_resume["id"],
            ats_profile_id="bamboohr-tampered-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(tampered.status_code, 200, tampered.text)
        self.assertEqual(tampered.json()["status"], "UNKNOWN")
        self.assertEqual(tampered.json()["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertEqual(tampered.json()["signals"], [])
        self.assertIn("scoring_explanation", tampered.json())
        self.assertIsNone(tampered.json()["scoring_explanation"])

        malformed_profile, malformed_content = compatibility_profile(provider="breezy")
        register_ats_compatibility_profile(
            self.store, profile_id="breezy-malformed-v1",
            profile=malformed_profile, evidence_content=malformed_content,
        )
        with self.store.engine.begin() as connection:
            connection.execute(
                update(ats_compatibility_profiles)
                .where(ats_compatibility_profiles.c.id == "breezy-malformed-v1")
                .values(rules=[{"id": "only-an-id"}])
            )
        malformed = self.evaluate(
            resume_id=self.txt_resume["id"],
            ats_profile_id="breezy-malformed-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(malformed.status_code, 200, malformed.text)
        self.assertEqual(malformed.json()["status"], "UNKNOWN")
        self.assertEqual(malformed.json()["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertEqual(malformed.json()["signals"], [])
        self.assertIn("scoring_explanation", malformed.json())
        self.assertIsNone(malformed.json()["scoring_explanation"])

    def test_malformed_registration_is_rejected_without_persisting(self):
        bad_hash_profile, bad_hash_content = compatibility_profile(provider="jobvite")
        bad_hash_profile["evidence"][0]["sha256"] = hashlib.sha256(
            b"plausible but different evidence"
        ).hexdigest()
        before_profiles = self.store.count("ats_compatibility_profiles")
        before_evidence = self.store.count("ats_compatibility_profile_evidence")
        with self.assertRaises(AtsCompatibilityRegistryError) as raised:
            register_ats_compatibility_profile(
                self.store, profile_id="jobvite-bad-v1",
                profile=bad_hash_profile, evidence_content=bad_hash_content,
            )
        self.assertEqual(raised.exception.code, "ATS_COMPATIBILITY_PROFILE_INVALID")
        self.assertEqual(self.store.count("ats_compatibility_profiles"), before_profiles)
        self.assertEqual(self.store.count("ats_compatibility_profile_evidence"), before_evidence)

        missing_content = compatibility_profile(provider="jobvite")
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="jobvite-missing-v1",
                profile=missing_content[0], evidence_content={},
            )
        extra_content = compatibility_profile(provider="jobvite")
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="jobvite-extra-v1",
                profile=extra_content[0],
                evidence_content={**extra_content[1], "unexpected": b"extra bytes"},
            )
        unsupported = compatibility_profile(provider="unknown_vendor")
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="unknown-vendor-v1",
                profile=unsupported[0], evidence_content=unsupported[1],
            )
        provider_rule_without_provider = compatibility_profile()
        provider_rule_without_provider[0]["rules"].append({
            "id": "invalid-scope",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.0,
            "explanation": "Not allowed without a provider.",
            "evidence_refs": ["provider-evidence"],
        })
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="scope-invalid-v1",
                profile=provider_rule_without_provider[0],
                evidence_content=provider_rule_without_provider[1],
            )
        bad_confidence = compatibility_profile()
        bad_confidence[0]["rules"][0]["confidence"] = 1.5
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="confidence-invalid-v1",
                profile=bad_confidence[0], evidence_content=bad_confidence[1],
            )
        bad_evidence_list = compatibility_profile()
        bad_evidence_list[0]["evidence"] = "not-a-list"
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="evidence-list-invalid-v1",
                profile=bad_evidence_list[0], evidence_content=bad_evidence_list[1],
            )
        bad_date_range = compatibility_profile(effective_from="2026-12-31", expires_on="2026-01-01")
        with self.assertRaises(AtsCompatibilityRegistryError):
            register_ats_compatibility_profile(
                self.store, profile_id="date-range-invalid-v1",
                profile=bad_date_range[0], evidence_content=bad_date_range[1],
            )
        # Defensive: none of the rejected registrations leaked rows or evidence.
        self.assertEqual(self.store.count("ats_compatibility_profiles"), before_profiles)
        self.assertEqual(self.store.count("ats_compatibility_profile_evidence"), before_evidence)

        # Conflicting ID or version for different content is rejected.
        conflict_profile, conflict_content = compatibility_profile()
        conflict_profile["rules"][0]["explanation"] = "Changed explanatory wording."
        with self.assertRaises(AtsCompatibilityRegistryError) as conflict:
            register_ats_compatibility_profile(
                self.store, profile_id="generic-v1",
                profile=conflict_profile, evidence_content=conflict_content,
            )
        self.assertEqual(conflict.exception.code, "ATS_COMPATIBILITY_PROFILE_CONFLICT")
        version_profile, version_content = compatibility_profile()
        with self.assertRaises(AtsCompatibilityRegistryError) as version_conflict:
            register_ats_compatibility_profile(
                self.store, profile_id="generic-other-id",
                profile=version_profile, evidence_content=version_content,
            )
        self.assertEqual(version_conflict.exception.code,
                         "ATS_COMPATIBILITY_PROFILE_VERSION_EXISTS")

    def test_profile_isolation_and_read_only_route_contract(self):
        cross_profile = self.evaluate(
            resume_id=self.other_resume["id"], ats_profile_id="generic-v1", as_of="2026-12-18"
        )
        self.assertEqual(cross_profile.status_code, 404, cross_profile.text)
        self.assertEqual(cross_profile.json()["detail"]["code"],
                         "ATS_COMPATIBILITY_DOCUMENT_NOT_FOUND")
        self.assertNotIn(self.other_resume["sha256"], cross_profile.text)
        cross_revision = self.evaluate(
            revision_id=self.other_resume["revision_id"], ats_profile_id="generic-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(cross_revision.status_code, 404, cross_revision.text)
        self.assertNotIn(self.other_resume["sha256"], cross_revision.text)
        own_other = self.client.get(self.evaluation_url("other"), params={
            "resume_id": self.other_resume["id"],
            "ats_profile_id": "generic-v1",
            "as_of": "2026-12-18",
        }
        )
        self.assertEqual(own_other.status_code, 200, own_other.text)
        self.assertEqual(own_other.json()["owner_profile_id"], "other")
        self.assertEqual(own_other.json()["document_sha256"], self.other_resume["sha256"])

        missing_profile = self.client.get(self.profiles_url("missing-profile"))
        self.assertEqual(missing_profile.status_code, 404, missing_profile.text)
        self.assertEqual(missing_profile.json()["detail"]["code"],
                         "ATS_COMPATIBILITY_PROFILE_NOT_FOUND")
        missing_eval = self.client.get(self.evaluation_url("missing-profile"), params={
            "resume_id": self.txt_resume["id"],
            "ats_profile_id": "generic-v1",
            "as_of": "2026-12-18",
        })
        self.assertEqual(missing_eval.status_code, 404, missing_eval.text)
        self.assertEqual(missing_eval.json()["detail"]["code"],
                         "ATS_COMPATIBILITY_PROFILE_NOT_FOUND")

        missing_document = self.evaluate(
            ats_profile_id="generic-v1", as_of="2026-12-18"
        )
        self.assertEqual(missing_document.status_code, 422, missing_document.text)
        both_documents = self.evaluate(
            resume_id=self.txt_resume["id"],
            revision_id=self.txt_resume["revision_id"],
            ats_profile_id="generic-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(both_documents.status_code, 422, both_documents.text)
        missing_ats = self.evaluate(
            resume_id=self.txt_resume["id"], as_of="2026-12-18"
        )
        self.assertEqual(missing_ats.status_code, 422, missing_ats.text)
        both_ats = self.evaluate(
            resume_id=self.txt_resume["id"],
            ats_provider="greenhouse",
            ats_profile_id="greenhouse-v1",
            as_of="2026-12-18",
        )
        self.assertEqual(both_ats.status_code, 422, both_ats.text)

        # The API exposes no mutation verbs for compatibility profiles/evaluation.
        post_response = self.client.post(self.profiles_url(), json={})
        self.assertEqual(post_response.status_code, 405, post_response.text)
        post_eval = self.client.post(self.evaluation_url(), json={})
        self.assertEqual(post_eval.status_code, 405, post_eval.text)
        self.assertEqual(self.client.get(self.profiles_url()).json()["profiles"][0]["ats_profile_id"],
                         "generic-v1")
if __name__ == "__main__":
    unittest.main()
