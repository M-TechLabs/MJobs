"""Deterministic match explanations preserve requirement uncertainty."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from tests.integration.test_spine import PROFILE


class ExplainableMatchingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'matching.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = copy.deepcopy(PROFILE)
        profile["facts"].append({
            "id": "approved-ad", "kind": "skill", "text": "Administered Active Directory in enterprise environments",
            "source": "user-confirmed test fact", "confidence": 100,
            "verified": True, "user_approved": True,
        })
        profile["facts"].append({
            "id": "pending-server", "kind": "skill", "text": "Windows Server",
            "source": "imported, not reviewed", "confidence": 100,
            "verified": False, "user_approved": False,
        })
        self.store.save_profile(profile)
        self.profile = profile

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_manual_capture_persists_skill_mentions_and_explains_unknown_strength(self):
        description = "Maintain Windows Server and Active Directory."
        captured = capture_manual_job(self.store, {
            "request_id": "matching-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": description,
            "reference_url": "https://jobs.example.invalid/role/1",
            "application_url": "https://apply.example.invalid/role/1",
            "source_details": {"level": "unspecified"},
        })["job"]
        self.assertEqual(captured["description"], description)
        self.assertEqual(captured["skills"], ["Windows Server", "Active Directory"])
        self.assertEqual(captured["attributes"]["skill_evidence"], "description_mentions")

        recalculate(self.store, "fixture")
        match = self.store.job(captured["id"], profile_id="fixture")["match"]
        self.assertEqual(match["score"], 50.0)
        requirements = match["components"]["requirements"]
        self.assertEqual([row["strength"] for row in requirements], ["UNKNOWN", "UNKNOWN"])
        self.assertEqual(requirements[0]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(requirements[1]["profile_evidence"], "APPROVED")
        self.assertIn("does not state", requirements[0]["explanation"].lower())
        self.assertEqual(match["missing"], ["Windows Server"])

    def test_explainable_match_reports_the_weighted_skill_coverage_math(self):
        from services.discovery.matching import build_explanation

        result = build_explanation({
            "skills": ["Windows Server", "Active Directory", "Python"],
            "attributes": {
                "required_skills": ["Windows Server"],
                "preferred_skills": ["Active Directory"],
                "nice_to_have_skills": ["Python"],
                "skill_evidence": "structured_required_skills",
            },
        }, self.profile)

        self.assertEqual(result["score"], 42.86)
        self.assertIn("skill_evidence_coverage", result["components"])
        breakdown = result["components"]["skill_evidence_coverage"]
        self.assertEqual(breakdown, {
            "covered_weight": 0.75,
            "possible_weight": 1.75,
            "percentage": 42.86,
        })
        contributions = {row["skill"]: row for row in result["components"]["requirements"]}
        self.assertEqual(contributions["Windows Server"]["covered_weight"], 0.0)
        self.assertEqual(contributions["Active Directory"]["covered_weight"], 0.5)
        self.assertEqual(contributions["Python"]["covered_weight"], 0.25)

    def test_manual_capture_section_strengths_survive_reopen_and_explain_match(self):
        description = (
            "Required Qualifications:\nWindows Server\n"
            "Preferred Qualifications:\nActive Directory"
        )
        captured = capture_manual_job(self.store, {
            "request_id": "qualification-section-reopen-test",
            "title": "Systems Administrator", "company": "Example Infrastructure",
            "description": description,
            "reference_url": "https://jobs.example.invalid/qualification-sections/1",
            "profile_id": "fixture",
        })["job"]
        recalculate(self.store, "fixture")
        self.store.engine.dispose()

        reopened = Store(self.store.url)
        try:
            job = reopened.job(captured["id"], profile_id="fixture")
            self.assertEqual(
                job["attributes"]["required_skills"], ["Windows Server"]
            )
            self.assertEqual(job["attributes"]["preferred_skills"], ["Active Directory"])
            requirements = {row["skill"]: row for row in job["match"]["components"]["requirements"]}
            self.assertEqual(requirements["Windows Server"]["strength"], "REQUIRED")
            self.assertEqual(requirements["Active Directory"]["strength"], "PREFERRED")
            self.assertIn("approved career fact", requirements["Active Directory"]["explanation"].lower())
            self.assertIn("no approved career fact", requirements["Windows Server"]["explanation"].lower())
        finally:
            reopened.engine.dispose()

    def test_manual_capture_persists_certification_strengths_for_reloaded_job(self):
        captured = capture_manual_job(self.store, {
            "request_id": "certification-strength-test", "title": "Systems Administrator",
            "company": "Example Infrastructure",
            "description": "CCNA. Security+ required. AZ-104 preferred. ITIL is a bonus.",
            "reference_url": "https://jobs.example.invalid/certifications/1",
        })["job"]

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            requirements = reopened.job(captured["id"])["attributes"]["certifications"]
        finally:
            reopened.engine.dispose()

        self.assertEqual(
            {row["id"]: row["strength"] for row in requirements},
            {"CCNA": "UNKNOWN", "COMPTIA_SECURITY_PLUS": "REQUIRED",
             "AZ_104": "PREFERRED", "ITIL": "NICE_TO_HAVE"},
        )

    def test_manual_capture_preserves_negated_must_have_as_unknown_after_reload(self):
        captured = capture_manual_job(self.store, {
            "request_id": "negated-must-have-test", "title": "Systems Administrator",
            "company": "Example Infrastructure",
            "description": "CCNA is not a must-have. Security+ is a must-have.",
            "reference_url": "https://jobs.example.invalid/certifications/negated-must-have",
        })["job"]

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            requirements = reopened.job(captured["id"])["attributes"]["certifications"]
        finally:
            reopened.engine.dispose()

        self.assertEqual(
            {row["id"]: row["strength"] for row in requirements},
            {"CCNA": "UNKNOWN", "COMPTIA_SECURITY_PLUS": "REQUIRED"},
        )

    def test_certification_fit_factors_use_approved_canonical_facts_and_preserve_strength(self):
        profile = copy.deepcopy(self.profile)
        profile["facts"].extend([
            {
                "id": "approved-ccna", "kind": "certification", "text": "CCNA",
                "source": "user-confirmed certification record", "confidence": 90,
                "verified": True, "user_approved": True,
            },
            {
                "id": "pending-security-plus", "kind": "certification",
                "text": "CompTIA Security+", "source": "imported record", "confidence": 100,
                "verified": False, "user_approved": False,
            },
            {
                "id": "skill-az104", "kind": "skill", "text": "AZ-104",
                "source": "user-confirmed skill fact", "confidence": 100,
                "verified": True, "user_approved": True,
            },
            {
                "id": "low-confidence-itil", "kind": "certification", "text": "ITIL",
                "source": "user-confirmed certification record", "confidence": 79,
                "verified": True, "user_approved": True,
            },
            {
                "id": "negative-mcsa", "kind": "certification", "text": "I don't hold MCSA",
                "source": "user-confirmed certification record", "confidence": 100,
                "verified": True, "user_approved": True,
            },
        ])
        self.store.save_profile(profile)
        captured = capture_manual_job(self.store, {
            "request_id": "certification-fit-factor-test", "title": "Systems Administrator",
            "company": "Example Infrastructure",
            "description": (
                "CCNA is required. Security+ preferred. AZ-104 is not required. ITIL. MCSA is not required."
            ),
            "reference_url": "https://jobs.example.invalid/certifications/match",
            "profile_id": "fixture",
        })["job"]

        recalculate(self.store, "fixture")
        result = self.store.job(captured["id"], profile_id="fixture")["match"]
        factors = {
            row["id"]: row
            for row in result["components"]["fit_factors"]
            if row["id"].startswith("certification:")
        }

        self.assertIsNone(result["score"])
        self.assertEqual(
            {row["id"]: row["strength"] for row in captured["attributes"]["certifications"]},
            {"CCNA": "REQUIRED", "COMPTIA_SECURITY_PLUS": "PREFERRED",
             "AZ_104": "UNKNOWN", "ITIL": "UNKNOWN", "MCSA": "UNKNOWN"},
        )
        self.assertEqual(factors["certification:CCNA"]["status"], "ALIGNS")
        self.assertIn("approved", factors["certification:CCNA"]["explanation"].lower())
        self.assertEqual(factors["certification:COMPTIA_SECURITY_PLUS"]["status"], "NO_DIRECT_MATCH")
        self.assertEqual(factors["certification:AZ_104"]["status"], "NO_DIRECT_MATCH")
        self.assertEqual(factors["certification:ITIL"]["status"], "NO_DIRECT_MATCH")
        self.assertEqual(factors["certification:MCSA"]["status"], "NO_DIRECT_MATCH")
        for certification_id, strength in (
            ("CCNA", "REQUIRED"),
            ("COMPTIA_SECURITY_PLUS", "PREFERRED"),
            ("AZ_104", "UNKNOWN"),
            ("ITIL", "UNKNOWN"),
            ("MCSA", "UNKNOWN"),
        ):
            factor = factors[f"certification:{certification_id}"]
            self.assertIn(strength, factor["label"])
            self.assertEqual(factor["score_effect"], "NONE")
        for certification_id in ("COMPTIA_SECURITY_PLUS", "AZ_104", "ITIL", "MCSA"):
            self.assertIn("no approved evidence", factors[f"certification:{certification_id}"]["explanation"].lower())
            self.assertIn("does not establish", factors[f"certification:{certification_id}"]["explanation"].lower())

    def test_education_fit_requires_supported_job_classification_and_approved_evidence(self):
        from services.discovery.matching import build_explanation

        def factor(classification, facts):
            result = build_explanation({
                "skills": [],
                "attributes": {"education_requirement": classification},
            }, {"facts": facts})
            rows = [row for row in result["components"]["fit_factors"]
                    if row["id"].startswith("education:")]
            return result, rows[0] if rows else None

        approved_bachelors = {
            "kind": "education", "text": "Bachelor of Science, North Valley University, 2018.",
            "source": "user-approved education record", "confidence": 95,
            "verified": True, "user_approved": True,
        }
        result, required = factor("BACHELORS_REQUIRED", [approved_bachelors])
        self.assertEqual(required["status"], "ALIGNS")
        self.assertIn("REQUIRED", required["label"])
        self.assertEqual(required["score_effect"], "NONE")
        self.assertIsNone(result["score"])

        _, preferred = factor("BACHELORS_PREFERRED", [approved_bachelors])
        self.assertEqual(preferred["status"], "ALIGNS")
        self.assertIn("PREFERRED", preferred["label"])

        for unapproved in (
            {**approved_bachelors, "user_approved": False},
            {**approved_bachelors, "verified": False},
            {**approved_bachelors, "confidence": 79},
            {**approved_bachelors, "source": ""},
        ):
            with self.subTest(fact=unapproved):
                _, row = factor("BACHELORS_REQUIRED", [unapproved])
                self.assertEqual(row["status"], "UNKNOWN")
                self.assertEqual(row["score_effect"], "NONE")

        _, no_evidence = factor("BACHELORS_REQUIRED", [])
        self.assertEqual(no_evidence["status"], "UNKNOWN")
        self.assertIn("does not establish", no_evidence["explanation"].lower())
        explicitly_no_bachelors = {
            **approved_bachelors, "text": "I do not have a bachelor's degree.",
        }
        _, explicit_mismatch = factor("BACHELORS_REQUIRED", [explicitly_no_bachelors])
        self.assertEqual(explicit_mismatch["status"], "NO_DIRECT_MATCH")
        self.assertIn("explicitly states", explicit_mismatch["explanation"].lower())
        for text in (
            "Bachelor's degree not completed.",
            "Bachelor's degree never completed.",
            "Bachelor's degree not finished.",
            "Bachelor's degree not earned.",
            "Bachelor's degree incomplete.",
            "Bachelor's degree unfinished.",
        ):
            with self.subTest(noncompletion=text):
                _, incomplete = factor("BACHELORS_REQUIRED", [{**approved_bachelors, "text": text}])
                self.assertEqual(incomplete["status"], "NO_DIRECT_MATCH")
                self.assertEqual(incomplete["score_effect"], "NONE")
                self.assertIn("explicitly states", incomplete["explanation"].lower())
        in_progress = {
            **approved_bachelors, "text": "Bachelor's degree in progress.",
        }
        _, ambiguous = factor("BACHELORS_REQUIRED", [in_progress])
        self.assertEqual(ambiguous["status"], "UNKNOWN")
        for text in (
            "Bachelor's degree not yet completed.",
            "Bachelor's degree not yet earned.",
        ):
            with self.subTest(not_yet=text):
                _, uncertain_completion = factor("BACHELORS_REQUIRED", [
                    {**approved_bachelors, "text": text},
                ])
                self.assertEqual(uncertain_completion["status"], "UNKNOWN")
                self.assertEqual(uncertain_completion["score_effect"], "NONE")
        _, generic_degree = factor("DEGREE_PREFERRED", [approved_bachelors])
        self.assertEqual(generic_degree["status"], "UNKNOWN")
        _, equivalent_experience = factor("BACHELORS_OR_EQUIVALENT_EXPERIENCE", [approved_bachelors])
        self.assertEqual(equivalent_experience["status"], "UNKNOWN")
        _, unsupported_job = factor("DOCTORATE_REQUIRED", [approved_bachelors])
        self.assertEqual(unsupported_job["status"], "UNKNOWN")
        self.assertEqual(unsupported_job["score_effect"], "NONE")

    def test_education_fit_conflicting_facts_are_unknown_and_do_not_change_score(self):
        from services.discovery.matching import build_explanation

        positive = {
            "kind": "education", "text": "Bachelor of Science in Computer Science.",
            "source": "approved transcript", "confidence": 100,
            "verified": True, "user_approved": True,
        }
        explicit_negative = {
            **positive, "id": "no-bachelors", "text": "I do not have a bachelor's degree.",
        }
        result = build_explanation({"skills": [], "attributes": {
            "education_requirement": "BACHELORS_REQUIRED",
        }}, {"facts": [positive, explicit_negative]})
        factor = next(row for row in result["components"]["fit_factors"]
                      if row["id"] == "education:bachelors")
        self.assertEqual(factor["status"], "UNKNOWN")
        self.assertIn("conflict", factor["explanation"].lower())
        self.assertEqual(factor["score_effect"], "NONE")
        self.assertIsNone(result["score"])

    def test_education_fit_is_durably_rescored_and_isolated_by_profile(self):
        from services.discovery.matching import recalculate

        education = {
            "id": "approved-bachelors", "kind": "education",
            "text": "Bachelor of Science, North Valley University, 2018.",
            "source": "user-approved education record", "confidence": 95,
            "verified": True, "user_approved": True,
        }
        profile = copy.deepcopy(self.profile)
        profile["facts"].append(education)
        self.store.save_profile(profile)
        other = copy.deepcopy(profile)
        other.update(id="other-profile", name="Other Profile", email="other@example.invalid")
        other["facts"] = []
        self.store.save_profile(other)
        captured = capture_manual_job(self.store, {
            "request_id": "education-fit-readback", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "Bachelor's degree required.",
            "reference_url": "https://jobs.example.invalid/education/required",
            "profile_id": "fixture",
        })["job"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == captured["id"]).values(
                attributes={**captured["attributes"],
                            "education_requirement": "BACHELORS_REQUIRED",
                            "education_requirement_raw": "Bachelor's degree required."}))

        recalculate(self.store, "fixture")
        recalculate(self.store, "other-profile")
        approved_match = self.store.job(captured["id"], profile_id="fixture")["match"]
        other_match = self.store.job(captured["id"], profile_id="other-profile")["match"]
        approved_factor = next(row for row in approved_match["components"]["fit_factors"]
                               if row["id"] == "education:bachelors")
        other_factor = next(row for row in other_match["components"]["fit_factors"]
                            if row["id"] == "education:bachelors")
        self.assertEqual(approved_factor["status"], "ALIGNS")
        self.assertEqual(other_factor["status"], "UNKNOWN")
        self.assertEqual(approved_match["score"], other_match["score"])

        changed = copy.deepcopy(profile)
        changed["facts"] = [{**fact, "user_approved": False, "verified": False}
                             if fact["id"] == "approved-bachelors" else fact
                             for fact in changed["facts"]]
        current_version = self.store.save_profile(changed)
        recalculate(self.store, "fixture")
        database_url = self.store.url
        self.store.engine.dispose()
        reopened = Store(database_url)
        try:
            stored = reopened.job(captured["id"], profile_id="fixture")["match"]
            after = next(row for row in stored["components"]["fit_factors"]
                         if row["id"] == "education:bachelors")
            self.assertEqual(stored["profile_version"], current_version)
            self.assertEqual(stored["score"], approved_match["score"])
            self.assertEqual(after["status"], "UNKNOWN")
            self.assertEqual(after["score_effect"], "NONE")
        finally:
            reopened.engine.dispose()

    def test_certification_factor_is_durably_rescored_after_approval_is_revoked(self):
        profile = copy.deepcopy(self.profile)
        profile["facts"].append({
            "id": "rescore-ccna", "kind": "certification", "text": "Cisco Certified Network Associate (CCNA)",
            "source": "user-confirmed certification record", "confidence": 100,
            "verified": True, "user_approved": True,
        })
        self.store.save_profile(profile)
        captured = capture_manual_job(self.store, {
            "request_id": "certification-rescore-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "CCNA preferred.",
            "reference_url": "https://jobs.example.invalid/certifications/rescore",
            "profile_id": "fixture",
        })["job"]

        recalculate(self.store, "fixture")
        before = self.store.job(captured["id"], profile_id="fixture")["match"]
        before_factor = next(
            row for row in before["components"]["fit_factors"]
            if row["id"] == "certification:CCNA"
        )
        self.assertEqual(before_factor["status"], "ALIGNS")
        self.assertEqual(before_factor["score_effect"], "NONE")

        profile["facts"] = [
            {**fact, "verified": False, "user_approved": False}
            if fact["id"] == "rescore-ccna" else fact
            for fact in profile["facts"]
        ]
        current_version = self.store.save_profile(profile)
        recalculate(self.store, "fixture")

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            after = reopened.job(captured["id"], profile_id="fixture")["match"]
        finally:
            reopened.engine.dispose()

        after_factor = next(
            row for row in after["components"]["fit_factors"]
            if row["id"] == "certification:CCNA"
        )
        self.assertEqual(after["profile_version"], current_version)
        self.assertEqual(after["score"], before["score"])
        self.assertEqual(after_factor["status"], "NO_DIRECT_MATCH")
        self.assertIn("no approved evidence", after_factor["explanation"].lower())
        self.assertIn("does not establish", after_factor["explanation"].lower())
        self.assertEqual(after_factor["score_effect"], "NONE")

    def test_versioned_itil_certifications_only_match_the_same_version(self):
        from services.discovery.matching import build_explanation
        from services.discovery.requirement_parsers import parse_certifications

        for fact_text, job_text, expected_status in (
            ("ITIL v3", "ITIL v4 required.", "NO_DIRECT_MATCH"),
            ("ITIL v4", "ITIL v3 preferred.", "NO_DIRECT_MATCH"),
            ("ITIL v3", "ITIL v3 preferred.", "ALIGNS"),
        ):
            with self.subTest(fact=fact_text, job=job_text):
                result = build_explanation({
                    "skills": [],
                    "attributes": {"certifications": parse_certifications(job_text)},
                }, {"facts": [{
                    "kind": "certification", "text": fact_text,
                    "source": "user-confirmed certification record", "confidence": 100,
                    "verified": True, "user_approved": True,
                }]})
                factor = next(
                    row for row in result["components"]["fit_factors"]
                    if row["id"].startswith("certification:")
                )

                self.assertEqual(factor["status"], expected_status)
                self.assertIn(job_text.split()[0] + " " + job_text.split()[1], factor["label"])
                self.assertEqual(factor["score_effect"], "NONE")

    def test_historical_certification_facts_do_not_claim_current_certification(self):
        from services.discovery.matching import build_explanation
        from services.discovery.requirement_parsers import parse_certifications

        for fact_text, job_text in (
            ("I no longer hold CCNA.", "CCNA required."),
            ("I formerly held AZ-104.", "AZ-104 preferred."),
        ):
            with self.subTest(fact=fact_text, job=job_text):
                result = build_explanation({
                    "skills": [],
                    "attributes": {"certifications": parse_certifications(job_text)},
                }, {"facts": [{
                    "kind": "certification", "text": fact_text,
                    "source": "user-confirmed certification history", "confidence": 100,
                    "verified": True, "user_approved": True,
                }]})
                factor = next(
                    row for row in result["components"]["fit_factors"]
                    if row["id"].startswith("certification:")
                )

                self.assertEqual(factor["status"], "NO_DIRECT_MATCH")
                self.assertIn("no approved evidence", factor["explanation"].lower())

    def test_no_longer_certified_or_current_facts_do_not_align(self):
        from services.discovery.matching import build_explanation
        from services.discovery.requirement_parsers import parse_certifications

        for fact_text, job_text in (
            ("I am no longer certified in CCNA.", "CCNA required."),
            ("My AZ-104 certification is no longer current.", "AZ-104 preferred."),
        ):
            with self.subTest(fact=fact_text, job=job_text):
                result = build_explanation({
                    "skills": [],
                    "attributes": {"certifications": parse_certifications(job_text)},
                }, {"facts": [{
                    "kind": "certification", "text": fact_text,
                    "source": "user-confirmed certification history", "confidence": 100,
                    "verified": True, "user_approved": True,
                }]})
                factor = next(
                    row for row in result["components"]["fit_factors"]
                    if row["id"].startswith("certification:")
                )

                self.assertEqual(factor["status"], "NO_DIRECT_MATCH")
                self.assertIn("no approved evidence", factor["explanation"].lower())

    def test_manual_skill_strengths_survive_reopen_and_weight_explainable_match(self):
        description = (
            "Windows Server is required. Active Directory is preferred. "
            "PowerShell is a nice to have. Linux."
        )
        captured = capture_manual_job(self.store, {
            "request_id": "skill-strength-reopen-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": description,
            "reference_url": "https://jobs.example.invalid/skill-strength/1",
            "profile_id": "fixture",
        })["job"]

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            stored = reopened.job(captured["id"])
            self.assertEqual(stored["attributes"]["required_skills"], ["Windows Server"])
            self.assertEqual(stored["attributes"]["preferred_skills"], ["Active Directory"])
            self.assertEqual(stored["attributes"]["nice_to_have_skills"], ["PowerShell"])

            recalculate(reopened, "fixture")
            match = reopened.job(captured["id"], profile_id="fixture")["match"]
        finally:
            reopened.engine.dispose()

        self.assertEqual(match["score"], 25.0)
        rows = {row["skill"]: row for row in match["components"]["requirements"]}
        self.assertEqual(
            {skill: row["strength"] for skill, row in rows.items()},
            {"Windows Server": "REQUIRED", "Active Directory": "PREFERRED",
             "PowerShell": "NICE_TO_HAVE", "Linux": "UNKNOWN"},
        )
        self.assertLess(rows["Active Directory"]["weight"], rows["Windows Server"]["weight"])
        self.assertLess(rows["PowerShell"]["weight"], rows["Windows Server"]["weight"])
        self.assertEqual(rows["Windows Server"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(rows["Active Directory"]["profile_evidence"], "APPROVED")
        self.assertEqual(rows["PowerShell"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(rows["Linux"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertIn("does not state", rows["Linux"]["explanation"])
        self.assertIn("not qualification", match["components"]["limitation"])

    def test_explicit_preferred_requirement_has_lower_weight_than_required(self):
        from services.discovery.matching import build_explanation

        job = {
            "skills": ["Windows Server", "Active Directory"],
            "attributes": {
                "skill_evidence": "structured_requirements",
                "required_skills": ["Active Directory"],
                "preferred_skills": ["Windows Server"],
            },
        }
        profile = {"facts": [{
            "kind": "skill", "text": "Active Directory", "source": "approved",
            "confidence": 100, "verified": True, "user_approved": True,
        }]}
        result = build_explanation(job, profile)
        self.assertEqual(result["score"], 66.67)
        by_skill = {row["skill"]: row for row in result["components"]["requirements"]}
        self.assertEqual(by_skill["Active Directory"]["strength"], "REQUIRED")
        self.assertEqual(by_skill["Windows Server"]["strength"], "PREFERRED")
        self.assertLess(by_skill["Windows Server"]["weight"], by_skill["Active Directory"]["weight"])
        preferred_only = build_explanation(job, {"facts": [{
            "kind": "skill", "text": "Windows Server", "source": "approved",
            "confidence": 100, "verified": True, "user_approved": True,
        }]})
        self.assertEqual(preferred_only["score"], 33.33)

    def test_detected_skill_alias_matches_canonical_approved_fact(self):
        from services.discovery.matching import build_explanation

        result = build_explanation({
            "skills": ["AD"],
            "attributes": {"skill_evidence": "description_mentions"},
        }, {"facts": [{
            "kind": "skill", "text": "Active Directory", "source": "approved",
            "confidence": 100, "verified": True, "user_approved": True,
        }]})
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["components"]["matched"], ["Active Directory"])

    def test_title_and_work_arrangement_fit_are_explained_without_changing_skill_score(self):
        from services.discovery.matching import build_explanation

        result = build_explanation({
            "title": "Senior Windows Sysadmin",
            "remote_type": "UNKNOWN",
            "skills": ["Active Directory"],
            "attributes": {"skill_evidence": "description_mentions", "remote_indicated": True,
                           "employment_type": "FULL_TIME"},
        }, {
            "facts": [{
                "kind": "skill", "text": "Active Directory", "source": "approved",
                "confidence": 100, "verified": True, "user_approved": True,
            }],
            "preferences": {
                "desired_roles": ["Systems Administrator"],
                "work_arrangements": ["REMOTE"],
                "employment_types": ["FULL_TIME"],
            },
        })

        self.assertEqual(result["score"], 100)
        self.assertIn("fit_factors", result["components"])
        factors = {row["id"]: row for row in result["components"]["fit_factors"]}
        self.assertEqual(factors["title"]["status"], "ALIGNS")
        self.assertIn("Systems Administrator", factors["title"]["explanation"])
        self.assertEqual(factors["work_arrangement"]["status"], "ALIGNS")
        self.assertEqual(factors["employment_type"]["status"], "ALIGNS")

    def test_relevant_experience_fit_requires_approved_experience_evidence(self):
        from services.discovery.matching import build_explanation

        job = {
            "title": "Systems Administrator",
            "skills": ["Windows Server", "Active Directory"],
            "attributes": {"skill_evidence": "description_mentions"},
        }
        profile = {"facts": [
            {"kind": "technology_experience",
             "text": "Administered Active Directory and Windows Server for enterprise users",
             "source": "approved resume revision", "confidence": 95,
             "verified": True, "user_approved": True},
            {"kind": "responsibility", "text": "Managed VMware clusters",
             "source": "approved resume revision", "confidence": 95,
             "verified": True, "user_approved": True},
            {"kind": "experience", "text": "Used Active Directory",
             "source": "pending import", "confidence": 100,
             "verified": False, "user_approved": False},
        ]}

        result = build_explanation(job, profile)
        factors = {row["id"]: row for row in result["components"]["fit_factors"]}
        experience = factors.get("relevant_experience")

        self.assertEqual(result["score"], 0)
        self.assertIsNotNone(experience, "matching should explain relevant approved experience")
        self.assertEqual(experience["status"], "ALIGNS")
        self.assertEqual(experience["score_effect"], "NONE")
        self.assertIn("Active Directory", experience["explanation"])
        self.assertIn("locally recognized", experience["explanation"])
        self.assertNotIn("Used Active Directory", experience["explanation"])

    def test_relevant_experience_fit_stays_unknown_without_supported_evidence(self):
        from services.discovery.matching import build_explanation

        job = {"skills": ["Windows Server"], "attributes": {}}
        profiles = [
            {"facts": []},
            {"facts": [{"kind": "technology_experience", "text": "Windows Server",
                        "source": "import", "confidence": 100,
                        "verified": True, "user_approved": False}]},
            {"facts": [{"kind": "skill", "text": "Windows Server", "source": "approved",
                        "confidence": 100, "verified": True, "user_approved": True}]},
        ]

        for profile in profiles:
            with self.subTest(profile=profile):
                result = build_explanation(job, profile)
                factor = next((row for row in result["components"]["fit_factors"]
                               if row["id"] == "relevant_experience"), None)
                self.assertIsNotNone(factor, "matching should include the relevant-experience factor")
                self.assertEqual(factor["status"], "UNKNOWN")
                self.assertEqual(factor["score_effect"], "NONE")
        no_job_skills = build_explanation({"skills": [], "attributes": {}}, profiles[0])
        factor = next((row for row in no_job_skills["components"]["fit_factors"]
                       if row["id"] == "relevant_experience"), None)
        self.assertIsNotNone(factor, "matching should retain the factor when job evidence is missing")
        self.assertEqual(factor["status"], "UNKNOWN")

        unsupported_job_skill = build_explanation({"skills": ["Unrecognized private technology"],
                                                   "attributes": {}}, profiles[0])
        factor = next(row for row in unsupported_job_skill["components"]["fit_factors"]
                      if row["id"] == "relevant_experience")
        self.assertEqual(factor["status"], "UNKNOWN")

    def test_relevant_experience_no_direct_match_does_not_claim_missing_qualification(self):
        from services.discovery.matching import build_explanation

        result = build_explanation({"skills": ["Windows Server"], "attributes": {}}, {"facts": [{
            "kind": "technology_experience", "text": "Managed VMware clusters",
            "source": "approved resume", "confidence": 95,
            "verified": True, "user_approved": True,
        }]})
        factor = next(row for row in result["components"]["fit_factors"]
                      if row["id"] == "relevant_experience")

        self.assertEqual(factor["status"], "NO_DIRECT_MATCH")
        self.assertIn("other relevant experience may not be represented", factor["explanation"])
        self.assertEqual(factor["score_effect"], "NONE")

    def test_unavailable_fit_inputs_are_unknown_and_never_penalize_score(self):
        from services.discovery.matching import build_explanation

        result = build_explanation({
            "title": "Systems Administrator", "remote_type": "UNKNOWN",
            "skills": ["Active Directory"],
            "attributes": {"skill_evidence": "description_mentions"},
        }, {"facts": [], "preferences": {}})

        self.assertEqual(result["score"], 0)
        self.assertIn("fit_factors", result["components"])
        factors = {row["id"]: row for row in result["components"]["fit_factors"]}
        self.assertEqual(factors["title"]["status"], "UNKNOWN")
        self.assertEqual(factors["work_arrangement"]["status"], "UNKNOWN")
        self.assertTrue(all(row["score_effect"] == "NONE" for row in factors.values()))

    def test_salary_factor_uses_only_explicit_annual_usd_interval_overlap(self):
        from services.discovery.matching import build_explanation

        def factor(preference, *, low=100000, high=120000, period="YEAR", currency="USD",
                   source="EMPLOYER_PROVIDED"):
            result = build_explanation({"attributes": {
                "salary_min": low, "salary_max": high,
                "salary_period": period, "salary_currency": currency,
                "salary_source": source,
            }}, {"facts": [], "preferences": {"salary_expectations": preference}})
            return next(row for row in result["components"]["fit_factors"]
                        if row["id"] == "salary")

        overlap = factor("USD 90000-110000 annually")
        self.assertEqual(overlap["status"], "ALIGNS")
        self.assertIn("overlap", overlap["explanation"].lower())
        self.assertEqual(overlap["score_effect"], "NONE")
        self.assertEqual(factor("USD 125000-140000 annually")["status"], "NO_DIRECT_MATCH")
        self.assertEqual(factor("USD 110000 annually")["status"], "ALIGNS")
        self.assertEqual(factor("USD 90k-110k annually")["status"], "ALIGNS")
        self.assertEqual(factor("USD 90000-100000 annually")["status"], "ALIGNS",
                         "Closed range endpoints that touch count as overlap.")

        unknown_inputs = (
            ("USD 90000+ annually", 100000, 120000, "YEAR", "USD"),
            ("USD 90000-110000 annually", None, 120000, "YEAR", "USD"),
            ("USD 90-110k annually", 80000, 89000, "YEAR", "USD"),
            ("USD 90k-110000 annually", 80000, 89000, "YEAR", "USD"),
            ("CAD 90000-110000 annually", 100000, 120000, "YEAR", "USD"),
            ("USD 90000-110000 hourly", 100000, 120000, "YEAR", "USD"),
            ("USD 90000-110000 annually", 100000, 120000, "HOUR", "USD"),
            ("USD 90000-110000 annually", 100000, 120000, "YEAR", "CAD"),
            ("$90000-110000", 100000, 120000, "YEAR", "USD"),
            ("90000-110000 annually", 100000, 120000, "YEAR", "USD"),
            ("USD 90000-110000 annually", 100000, 120000, "YEAR", "USD", "ESTIMATED"),
            ("USD 90000-110000 annually", -1, 120000, "YEAR", "USD"),
        )
        for row in unknown_inputs:
            preference, low, high, period, currency, *source = row
            with self.subTest(preference=preference, low=low, period=period, currency=currency):
                result = factor(preference, low=low, high=high, period=period,
                                currency=currency, source=source[0] if source else "EMPLOYER_PROVIDED")
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["score_effect"], "NONE")

    def test_salary_explanation_recomputes_from_profile_api_and_survives_readback(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app

        job = capture_manual_job(self.store, {
            "request_id": "salary-fit-readback", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "Administers servers",
            "reference_url": "https://jobs.example.invalid/role/salary",
            "application_url": "https://apply.example.invalid/role/salary",
        })["job"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.jobs).where(m.jobs.c.id == job["id"]).values(attributes={
                **job["attributes"], "salary_min": 100000, "salary_max": 120000,
                "salary_currency": "USD", "salary_period": "YEAR",
                "salary_source": "EMPLOYER_PROVIDED",
            }))

        client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.temp.name,
                                       operation_mode="FIXTURE"))
        try:
            profile = self.store.profile("fixture")
            preferences = {**profile["preferences"],
                           "salary_expectations": "USD 90000-110000 annually"}
            response = client.put("/profiles", json={
                "id": profile["id"], "name": profile["name"], "email": profile["email"],
                "facts": [{key: fact[key] for key in
                           ("id", "kind", "text", "source", "verified", "user_approved", "confidence")}
                          for fact in profile["facts"]], "preferences": preferences,
                "expected_version": profile["version"],
            })
            self.assertEqual(response.status_code, 200, response.text)
            current_version = response.json()["version"]
            self.assertEqual(client.get("/profiles/fixture").json()["preferences"]["salary_expectations"],
                             "USD 90000-110000 annually")
            recalculate(self.store, "fixture")
            api_match = client.get(f"/jobs/{job['id']}?profile_id=fixture")
            self.assertEqual(api_match.status_code, 200, api_match.text)
            api_factors = {row["id"]: row for row in api_match.json()["match"]["components"]["fit_factors"]}
            self.assertEqual(api_factors["salary"]["status"], "ALIGNS")
            database_url = self.store.url
            self.store.engine.dispose()
            reopened = Store(database_url)
            try:
                match = reopened.job(job["id"], profile_id="fixture")["match"]
                factors = {row["id"]: row for row in match["components"]["fit_factors"]}
                self.assertEqual(match["profile_version"], current_version)
                self.assertEqual(factors["salary"]["status"], "ALIGNS")
                self.assertEqual(factors["salary"]["score_effect"], "NONE")
            finally:
                reopened.engine.dispose()
        finally:
            client.close()

    def test_queued_rescore_uses_latest_profile_version_after_approval_changes(self):
        job = capture_manual_job(self.store, {
            "request_id": "stale-rescore-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "Active Directory",
            "reference_url": "https://jobs.example.invalid/role/2",
            "application_url": "https://apply.example.invalid/role/2",
        })["job"]
        old_version = self.store.profile("fixture")["version"]
        operation_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "profile_version": old_version, "rescore_only": True, "request_id": "stale-rescore-test",
        })
        changed = copy.deepcopy(self.profile)
        changed["facts"] = [{
            **fact,
            "verified": False if fact["id"] == "approved-ad" else fact["verified"],
            "user_approved": False if fact["id"] == "approved-ad" else fact["user_approved"],
        } for fact in changed["facts"]]
        current_version = self.store.save_profile(changed)
        self.assertNotEqual(old_version, current_version)

        with patch.dict("os.environ", MJOBS_DATABASE_URL=self.store.url,
                        MJOBS_OPERATION_MODE="FIXTURE", MJOBS_MOCK_ORIGIN="http://127.0.0.1:1",
                        MJOBS_OUTPUT_DIR=self.temp.name):
            result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        match = self.store.job(job["id"], profile_id="fixture")["match"]
        self.assertEqual(match["profile_version"], current_version)
        self.assertEqual(match["score"], 0)

    def test_recalculate_reads_profile_after_entering_serialized_write(self):
        job = capture_manual_job(self.store, {
            "request_id": "profile-race-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "Active Directory",
            "reference_url": "https://jobs.example.invalid/role/race",
            "application_url": "https://apply.example.invalid/role/race",
        })["job"]
        current = copy.deepcopy(self.profile)
        current["facts"] = [{
            **fact,
            "verified": False if fact["id"] == "approved-ad" else fact["verified"],
            "user_approved": False if fact["id"] == "approved-ad" else fact["user_approved"],
        } for fact in current["facts"]]
        original_begin = self.store.engine.begin
        changed_between_read_and_write = False

        def interleaved_begin(*args, **kwargs):
            nonlocal changed_between_read_and_write
            if not changed_between_read_and_write:
                changed_between_read_and_write = True
                self.store.save_profile(current)
            return original_begin(*args, **kwargs)

        with patch.object(self.store.engine, "begin", side_effect=interleaved_begin):
            recalculate(self.store, "fixture")

        match = self.store.job(job["id"], profile_id="fixture")["match"]
        self.assertEqual(match["profile_version"], self.store.profile("fixture")["version"])
        self.assertEqual(match["score"], 0)

    def test_generic_fixture_skills_do_not_become_required(self):
        from services.discovery.pipeline import mock_skill_evidence
        from services.discovery.matching import build_explanation

        skill_data, evidence = mock_skill_evidence({"skills": ["Python"]}, "Engineer", "Uses Azure")
        self.assertEqual(set(skill_data["labels"]), {"Python", "Azure"})
        self.assertEqual(evidence["skill_evidence"], "structured_requirements")
        self.assertEqual(evidence["required_skills"], ["Python"])
        explanation = build_explanation({
            "skills": skill_data["labels"], "attributes": evidence,
        }, {"facts": []})
        strengths = {row["skill"]: row["strength"] for row in explanation["components"]["requirements"]}
        self.assertEqual(strengths, {"Python": "REQUIRED", "Azure": "UNKNOWN"})

        skill_data, evidence = mock_skill_evidence({"required_skills": ["Python"]}, "Engineer", "Uses Azure")
        explanation = build_explanation({"skills": skill_data["labels"], "attributes": evidence}, {"facts": []})
        strengths = {row["skill"]: row["strength"] for row in explanation["components"]["requirements"]}
        self.assertEqual(strengths, {"Python": "REQUIRED", "Azure": "UNKNOWN"})

    def test_remote_location_fit_uses_supported_profile_and_job_regions_without_changing_score(self):
        from services.discovery.matching import build_explanation

        def factor(remote_type, regions, contact):
            result = build_explanation({
                "skills": ["Python"], "remote_type": remote_type,
                "attributes": {"skill_evidence": "description_mentions", "remote_regions": regions},
            }, {"facts": [{"kind": "skill", "text": "Python", "source": "approved",
                           "confidence": 100, "verified": True, "user_approved": True}],
                "contact": contact})
            row = next((item for item in result["components"]["fit_factors"]
                        if item["id"] == "remote_location"), None)
            return result["score"], row

        aligned_state = factor(
            "REMOTE_SPECIFIC_STATES", ["OK", "TX"],
            {"country": "United States", "state": "Oklahoma"},
        )
        self.assertIsNotNone(aligned_state[1], "matching should explain remote-region eligibility")
        self.assertEqual(aligned_state[0], 100)
        self.assertEqual(aligned_state[1]["status"], "ALIGNS")
        self.assertEqual(aligned_state[1]["score_effect"], "NONE")
        self.assertNotIn("Oklahoma", aligned_state[1]["explanation"])

        country_match = factor(
            "REMOTE_US", ["US"], {"country": "USA", "state": "Oklahoma"},
        )[1]
        self.assertEqual(country_match["status"], "ALIGNS")
        worldwide = factor(
            "REMOTE_WORLDWIDE", ["WORLDWIDE"], {"country": "Canada", "state": "Ontario"},
        )[1]
        self.assertEqual(worldwide["status"], "ALIGNS")

        outside_score, outside_region = factor(
            "REMOTE_SPECIFIC_STATES", ["TX"],
            {"country": "US", "state": "Oklahoma"},
        )
        self.assertEqual(outside_score, 100)
        self.assertEqual(outside_region["status"], "NO_DIRECT_MATCH")
        self.assertIn("does not reduce the score", outside_region["explanation"])

        for remote_type, regions, contact in (
            ("REMOTE_COUNTRY", [], {"country": "US"}),
            ("REMOTE_COUNTRY", ["US"], {}),
            ("REMOTE_COUNTRY", ["UNKNOWN_REGION"], {"country": "US"}),
            ("REMOTE_SPECIFIC_STATES", ["OK"], {"country": "US"}),
            ("ONSITE", [], {"country": "US", "state": "OK"}),
        ):
            with self.subTest(remote_type=remote_type, regions=regions, contact=contact):
                unknown = factor(remote_type, regions, contact)[1]
                self.assertEqual(unknown["status"], "UNKNOWN")
                self.assertEqual(unknown["score_effect"], "NONE")

    def test_profile_fact_evidence_reasons_distinguish_approved_conflicting_negative_and_missing(self):
        from services.discovery.matching import build_explanation

        profile = {
            "facts": [
                {
                    "id": "approved-ad", "kind": "skill", "text": "Active Directory",
                    "source": "user-confirmed", "confidence": 95,
                    "verified": True, "user_approved": True,
                },
                {
                    "id": "conflict-pos", "kind": "skill", "text": "PowerShell",
                    "source": "user-confirmed", "confidence": 90,
                    "verified": True, "user_approved": True,
                },
                {
                    "id": "conflict-neg", "kind": "skill", "text": "No PowerShell experience",
                    "source": "user-confirmed", "confidence": 90,
                    "verified": True, "user_approved": True,
                },
                {
                    "id": "aspirational-azure", "kind": "skill", "text": "Learning Azure",
                    "source": "user-confirmed", "confidence": 90,
                    "verified": True, "user_approved": True,
                },
                {
                    "id": "unapproved-vmware", "kind": "skill", "text": "VMware",
                    "source": "imported", "confidence": 100,
                    "verified": False, "user_approved": False,
                },
            ],
        }
        job = {
            "skills": ["Active Directory", "PowerShell", "Azure", "VMware"],
            "attributes": {
                "required_skills": ["Active Directory", "PowerShell"],
                "preferred_skills": ["Azure", "VMware"],
                "skill_evidence": "structured_requirements",
            },
        }
        result = build_explanation(job, profile)
        by_skill = {row["skill"]: row for row in result["components"]["requirements"]}

        self.assertEqual(result["components"]["matched"], ["Active Directory"])
        self.assertEqual(result["missing"], ["Azure", "PowerShell", "VMware"])
        self.assertEqual(by_skill["Active Directory"]["profile_evidence"], "APPROVED")
        self.assertEqual(by_skill["Active Directory"]["evidence_reason"], "APPROVED_POSITIVE_EVIDENCE")
        self.assertEqual(by_skill["Active Directory"]["covered_weight"], 1.0)

        self.assertEqual(by_skill["PowerShell"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(by_skill["PowerShell"]["evidence_reason"], "CONFLICTING_APPROVED_EVIDENCE")
        self.assertEqual(by_skill["PowerShell"]["covered_weight"], 0.0)

        self.assertEqual(by_skill["Azure"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(by_skill["Azure"]["evidence_reason"], "EXPLICIT_NEGATIVE_OR_UNCERTAIN_EVIDENCE")
        self.assertEqual(by_skill["Azure"]["covered_weight"], 0.0)

        self.assertEqual(by_skill["VMware"]["profile_evidence"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(by_skill["VMware"]["evidence_reason"], "NO_APPROVED_EVIDENCE")
        self.assertEqual(by_skill["VMware"]["covered_weight"], 0.0)

    def test_missing_skills_and_stale_profile_version_withhold_stale_match_until_recalculated(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app
        from services.discovery.matching import build_explanation

        empty_job = build_explanation({"skills": [], "attributes": {}}, self.profile)
        self.assertIsNone(empty_job["score"])
        self.assertEqual(empty_job["missing"], [])
        self.assertEqual(empty_job["components"]["matched"], [])
        self.assertEqual(empty_job["components"]["detected"], [])
        self.assertEqual(empty_job["components"]["requirements"], [])
        self.assertEqual(empty_job["components"]["skill_evidence_coverage"], {
            "covered_weight": 0.0,
            "possible_weight": 0.0,
            "percentage": None,
        })
        self.assertTrue(all(row["score_effect"] == "NONE" for row in empty_job["components"]["fit_factors"]))

        captured = capture_manual_job(self.store, {
            "request_id": "stale-readback-test", "title": "Systems Administrator",
            "company": "Example Infrastructure", "description": "Active Directory",
            "reference_url": "https://jobs.example.invalid/role/stale-readback",
            "application_url": "https://apply.example.invalid/role/stale-readback",
            "profile_id": "fixture",
        })["job"]
        recalculate(self.store, "fixture")
        initial_match = self.store.job(captured["id"], profile_id="fixture")["match"]
        self.assertIsNotNone(initial_match)
        self.assertEqual(initial_match["score"], 100.0)

        changed = copy.deepcopy(self.profile)
        changed["facts"] = [{
            **fact,
            "verified": False if fact["id"] == "approved-ad" else fact["verified"],
            "user_approved": False if fact["id"] == "approved-ad" else fact["user_approved"],
        } for fact in changed["facts"]]
        new_version = self.store.save_profile(changed)
        self.assertNotEqual(initial_match["profile_version"], new_version)

        # Stale match for the prior profile_version must not be projected as current.
        self.assertIsNone(self.store.job(captured["id"], profile_id="fixture")["match"])
        client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.temp.name,
                                       operation_mode="FIXTURE"))
        try:
            api_stale = client.get(f"/jobs/{captured['id']}?profile_id=fixture")
            self.assertEqual(api_stale.status_code, 200, api_stale.text)
            self.assertIsNone(api_stale.json()["match"])

            recalculate(self.store, "fixture")
            api_fresh = client.get(f"/jobs/{captured['id']}?profile_id=fixture")
            self.assertEqual(api_fresh.status_code, 200, api_fresh.text)
            fresh_match = api_fresh.json()["match"]
            self.assertEqual(fresh_match["profile_version"], new_version)
            self.assertEqual(fresh_match["score"], 0.0)
        finally:
            client.close()

    def test_zero_denominator_is_unknown_after_reopen_and_not_a_measured_zero(self):
        from fastapi.testclient import TestClient
        from apps.api.main import create_app

        unknown_job = capture_manual_job(self.store, {
            "request_id": "zero-denominator-unknown-test",
            "title": "General Position", "company": "Synthetic Example",
            "description": "Role details are not available in this fixture.",
            "reference_url": "https://jobs.example.invalid/unknown-score",
            "profile_id": "fixture",
        })["job"]
        measured_zero_job = capture_manual_job(self.store, {
            "request_id": "positive-denominator-zero-test",
            "title": "Systems Administrator", "company": "Synthetic Example",
            "description": "Windows Server is used in this synthetic role.",
            "reference_url": "https://jobs.example.invalid/measured-zero",
            "profile_id": "fixture",
        })["job"]
        self.assertEqual(unknown_job["skills"], [])
        self.assertEqual(measured_zero_job["skills"], ["Windows Server"])
        recalculate(self.store, "fixture")

        unknown_id, measured_zero_id = unknown_job["id"], measured_zero_job["id"]
        self.store.engine.dispose()
        reopened = Store(self.store.url)
        client = TestClient(create_app(reopened, "http://127.0.0.1:1", self.temp.name,
                                       operation_mode="FIXTURE"))
        try:
            unknown = reopened.job(unknown_id, profile_id="fixture")["match"]
            measured_zero = reopened.job(measured_zero_id, profile_id="fixture")["match"]
            self.assertIsNotNone(unknown)
            self.assertIsNone(unknown["score"])
            self.assertEqual(unknown["missing"], [])
            self.assertEqual(unknown["components"]["detected"], [])
            self.assertEqual(unknown["components"]["requirements"], [])
            self.assertEqual(unknown["components"]["skill_evidence_coverage"], {
                "covered_weight": 0.0, "possible_weight": 0.0, "percentage": None,
            })
            self.assertIn("not qualification", unknown["components"]["limitation"].lower())

            self.assertIsNotNone(measured_zero)
            self.assertEqual(measured_zero["score"], 0.0)
            self.assertEqual(measured_zero["components"]["skill_evidence_coverage"], {
                "covered_weight": 0.0, "possible_weight": 0.25, "percentage": 0.0,
            })

            unknown_detail = client.get(f"/jobs/{unknown_id}?profile_id=fixture")
            self.assertEqual(unknown_detail.status_code, 200, unknown_detail.text)
            self.assertIsNone(unknown_detail.json()["match"]["score"])
            self.assertEqual(
                unknown_detail.json()["match"]["components"]["skill_evidence_coverage"]["percentage"],
                None,
            )
            measured_zero_detail = client.get(f"/jobs/{measured_zero_id}?profile_id=fixture")
            self.assertEqual(measured_zero_detail.status_code, 200, measured_zero_detail.text)
            self.assertEqual(measured_zero_detail.json()["match"]["score"], 0.0)

            all_jobs = client.get("/jobs", params={"profile_id": "fixture"})
            self.assertEqual(all_jobs.status_code, 200, all_jobs.text)
            by_id = {row["id"]: row for row in all_jobs.json()["jobs"]}
            self.assertIsNone(by_id[unknown_id]["match_score"])
            self.assertEqual(by_id[measured_zero_id]["match_score"], 0.0)

            scored_only = client.get("/jobs", params={
                "profile_id": "fixture", "min_match_score": 0,
            })
            self.assertEqual(scored_only.status_code, 200, scored_only.text)
            scored_ids = {row["id"] for row in scored_only.json()["jobs"]}
            self.assertNotIn(unknown_id, scored_ids)
            self.assertIn(measured_zero_id, scored_ids)

            with reopened.engine.connect() as connection:
                audit_rows = list(connection.execute(select(
                    m.audit.c.action, m.audit.c.payload,
                ).where(m.audit.c.entity_id == "fixture",
                        m.audit.c.action == "MATCH_SCORED")).mappings())
            scored_job_ids = {row["payload"].get("job_id") for row in audit_rows}
            self.assertNotIn(unknown_id, scored_job_ids)
            self.assertIn(measured_zero_id, scored_job_ids)
        finally:
            client.close()
            reopened.engine.dispose()

    def test_zero_coverage_and_preferred_penalty_contract_against_current_explanation(self):
        from services.discovery.matching import build_explanation

        zero_result = build_explanation({
            "title": "Systems Administrator",
            "skills": ["Windows Server", "PowerShell"],
            "attributes": {
                "required_skills": ["Windows Server"],
                "preferred_skills": ["PowerShell"],
                "skill_evidence": "structured_requirements",
            },
        }, {"facts": []})
        self.assertEqual(zero_result["score"], 0.0)
        self.assertEqual(zero_result["components"]["skill_evidence_coverage"], {
            "covered_weight": 0.0,
            "possible_weight": 1.5,
            "percentage": 0.0,
        })
        self.assertTrue(all(row["covered_weight"] == 0.0 for row in zero_result["components"]["requirements"]))

        # Literal #115 / MJ-REQ-114 contract checks preferred-item gaps (bachelor's preferred,
        # Azure certification preferred). Current explanation production uses weighted skill
        # coverage plus score-neutral fit_factors (score_effect == "NONE"), without signed
        # point deductions (-5 / -3) or a formatted Score: N line-item block.
        preferred_gap_result = build_explanation({
            "title": "Systems Administrator",
            "skills": ["Active Directory", "Microsoft Azure"],
            "attributes": {
                "required_skills": ["Active Directory"],
                "preferred_skills": ["Microsoft Azure"],
                "skill_evidence": "structured_requirements",
                "education_requirement": "BACHELORS_PREFERRED",
                "certifications": [{"id": "AZ_104", "name": "Azure Administrator", "strength": "PREFERRED"}],
            },
        }, {
            "facts": [
                {
                    "id": "approved-ad", "kind": "skill", "text": "Active Directory",
                    "source": "user-confirmed", "confidence": 100,
                    "verified": True, "user_approved": True,
                },
                {
                    "id": "no-bachelors", "kind": "education",
                    "text": "Did not complete a bachelor's degree.",
                    "source": "user-confirmed", "confidence": 100,
                    "verified": True, "user_approved": True,
                },
            ],
            "preferences": {"desired_roles": ["Systems Administrator"]},
        })

        self.assertEqual(preferred_gap_result["score"], 66.67)
        self.assertEqual(preferred_gap_result["components"]["skill_evidence_coverage"], {
            "covered_weight": 1.0,
            "possible_weight": 1.5,
            "percentage": 66.67,
        })
        factors = {row["id"]: row for row in preferred_gap_result["components"]["fit_factors"]}
        self.assertEqual(factors["title"]["status"], "ALIGNS")
        self.assertEqual(factors["education:bachelors"]["status"], "NO_DIRECT_MATCH")
        self.assertEqual(factors["certification:AZ_104"]["status"], "NO_DIRECT_MATCH")
        self.assertTrue(all(row["score_effect"] == "NONE" for row in factors.values()))
        self.assertNotIn("formatted_text", preferred_gap_result["components"])

    def test_preferred_denial_isolated_from_unknown_conflict_aspiration_and_unapproved_facts(self):
        from services.discovery.matching import (
            SCORING_METHOD_VERSION,
            build_explanation,
        )
        from services.matching.skill_evidence import collect_positive_skill_evidence

        def fact(fact_id, text, *, approved=True):
            return {
                "id": fact_id, "kind": "skill", "text": text,
                "source": "synthetic approved profile fact",
                "confidence": 100, "verified": True, "user_approved": approved,
            }

        profile = {"facts": [
            fact("active-directory", "Administered Active Directory"),
            fact("kubernetes-denial", "No experience with Kubernetes"),
            fact("terraform-positive", "Used Terraform in production"),
            fact("terraform-denial", "No experience with Terraform"),
            fact("aws-aspiration", "Learning AWS"),
            fact("azure-unapproved", "No experience with Azure", approved=False),
            fact("powershell-denial", "No experience with PowerShell"),
            fact("python-ambiguous", "Not learning Python"),
        ]}
        job = {
            "skills": ["Active Directory", "Kubernetes", "Terraform", "AWS", "Azure", "PowerShell"],
            "attributes": {
                "required_skills": ["Active Directory", "PowerShell"],
                "preferred_skills": ["Kubernetes", "Terraform", "AWS", "Azure"],
                "skill_evidence": "structured_requirements",
            },
        }

        result = build_explanation(
            job, profile, scoring_method_version=SCORING_METHOD_VERSION,
        )

        self.assertEqual(result["score"], 22.0)
        self.assertEqual(result["components"]["score_before_preferred_denial"], 25.0)
        self.assertEqual(result["components"]["preferred_skill_deduction_points"], 3.0)
        self.assertEqual(
            result["components"]["preferred_skill_deductions"], [{
                "canonical_id": "KUBERNETES", "skill": "Kubernetes",
                "evidence_reason": "EXPLICIT_APPROVED_DENIAL",
                "requested_points": 3.0, "applied_points": 3.0,
            }],
        )
        unknown = build_explanation({
            "skills": ["Linux"],
            "attributes": {"preferred_skills": ["Linux"]},
        }, {"facts": []}, scoring_method_version=SCORING_METHOD_VERSION)
        self.assertEqual(unknown["components"]["preferred_skill_deductions"], [])
        self.assertEqual(unknown["components"]["preferred_skill_deduction_points"], 0.0)
        self.assertNotIn(
            "PYTHON",
            collect_positive_skill_evidence(profile["facts"], {"skill"})["explicit_denial_ids"],
        )

    def test_preferred_denial_aliases_cap_partial_floor_and_zero_controls(self):
        from services.discovery.matching import (
            SCORING_METHOD_VERSION,
            build_explanation,
        )

        positive = {
            "id": "active-directory", "kind": "skill",
            "text": "Administered Active Directory", "source": "synthetic profile fact",
            "confidence": 100, "verified": True, "user_approved": True,
        }
        denial_facts = [
            {"id": name, "kind": "skill", "text": f"No experience with {name}",
             "source": "synthetic profile fact", "confidence": 100,
             "verified": True, "user_approved": True}
            for name in ("Kubernetes", "Terraform", "AWS", "Azure")
        ]
        job = {
            "skills": ["Active Directory", "K8s", "Kubernetes", "Terraform", "AWS", "Azure"],
            "attributes": {
                "required_skills": ["Active Directory"],
                "preferred_skills": ["K8s", "Kubernetes", "Terraform", "AWS", "Azure"],
                "skill_evidence": "structured_requirements",
            },
        }
        capped = build_explanation(
            job, {"facts": [positive, *denial_facts]},
            scoring_method_version=SCORING_METHOD_VERSION,
        )
        self.assertEqual(capped["components"]["score_before_preferred_denial"], 33.33)
        self.assertEqual(capped["components"]["preferred_skill_deduction_points"], 8.0)
        self.assertEqual(capped["score"], 25.33)
        self.assertEqual(
            [(row["canonical_id"], row["applied_points"])
             for row in capped["components"]["preferred_skill_deductions"]],
            [("AWS", 3.0), ("AZURE", 3.0), ("KUBERNETES", 2.0), ("TERRAFORM", 0.0)],
        )

        low_job = {
            "skills": ["Active Directory", "Kubernetes", *[f"Fixture Skill {i}" for i in range(40)]],
            "attributes": {
                "required_skills": ["Active Directory", *[f"Fixture Skill {i}" for i in range(40)]],
                "preferred_skills": ["Kubernetes"],
                "skill_evidence": "structured_requirements",
            },
        }
        floored = build_explanation(
            low_job, {"facts": [positive, denial_facts[0]]},
            scoring_method_version=SCORING_METHOD_VERSION,
        )
        self.assertEqual(floored["components"]["score_before_preferred_denial"], 2.41)
        self.assertEqual(floored["components"]["preferred_skill_deduction_points"], 2.41)
        self.assertEqual(floored["components"]["preferred_skill_deductions"][0]["applied_points"], 2.41)
        self.assertEqual(floored["score"], 0.0)

    def test_explicit_denial_ordinary_and_selected_scores_survive_reopen_and_api_readback(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy import select

        from apps.api.matching_explanations import create_matching_explanations_router
        from packages.persistence import models as m
        from packages.persistence.store import Store
        from services.discovery.matching import (
            LEGACY_SCORING_METHOD_VERSION,
            SCORING_METHOD_VERSION,
            build_explanation,
            recalculate,
        )
        from services.discovery.search_profiles import save_search_profile
        from services.matching.explainable_breakdown import build_saved_match_breakdown

        profile = copy.deepcopy(self.profile)
        profile["facts"].append({
            "id": "preferred-kubernetes-denial", "kind": "skill",
            "text": "No experience with Kubernetes", "source": "synthetic user-approved fact",
            "confidence": 100, "verified": True, "user_approved": True,
        })
        self.store.save_profile(profile)
        company_id = "preferred-denial-company"
        job_id = "preferred-denial-job"
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name="Synthetic Employer", domain="employer.example.invalid",
            ))
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id=company_id, requisition="preferred-denial-req",
                title="Systems Engineer", description="Synthetic preferred skill fixture",
                skills=["Active Directory", "K8s", "Kubernetes"], location="Remote",
                remote_type="REMOTE", attributes={
                    "required_skills": ["Active Directory"],
                    "preferred_skills": ["K8s", "Kubernetes"],
                    "skill_evidence": "structured_requirements",
                },
            ))
            connection.execute(m.routes.insert().values(
                id="preferred-denial-route", job_id=job_id, company_id=company_id,
                provider="SYNTHETIC", tenant="preferred-denial-fixture",
                requisition="preferred-denial-req",
                url="https://employer.example.invalid/apply/preferred-denial-job",
            ))
        save_search_profile(self.store, {
            "id": "preferred-denial-search", "profile_id": "fixture",
            "name": "Preferred denial synthetic", "enabled": False,
            "include_titles": [], "exclude_titles": [], "required_keywords": [],
            "optional_keywords": [], "excluded_keywords": [], "exact_phrases": [],
            "technology_aliases": {}, "remote": "ANY", "employment_types": [],
            "source_ids": [],
        })

        recalculate(self.store, "fixture", candidate_job_ids=[job_id])
        ordinary = self.store.job(job_id, profile_id="fixture")["match"]
        self.assertEqual(ordinary["score"], 63.67)
        self.assertEqual(ordinary["components"]["scoring_method_version"], SCORING_METHOD_VERSION)
        self.assertEqual(ordinary["components"]["scoring_method_scope"], "ordinary")
        self.assertEqual(ordinary["components"]["score_before_preferred_denial"], 66.67)
        self.assertEqual(ordinary["components"]["preferred_skill_deduction_points"], 3.0)
        self.assertEqual(ordinary["components"]["skill_evidence_coverage"]["percentage"], 66.67)
        self.assertEqual(len(ordinary["components"]["preferred_skill_deductions"]), 1)

        self.store.engine.dispose()
        reopened = Store(self.store.url)
        try:
            stored = reopened.job(job_id, profile_id="fixture")["match"]
            breakdown = build_saved_match_breakdown(stored["score"], stored["components"])
            self.assertEqual(stored["score"], 63.67)
            self.assertEqual(breakdown["state"], "READY")
            self.assertEqual(breakdown["total_score"], 63.67)
            self.assertEqual(breakdown["negative_points_deduction"], 3.0)
            self.assertEqual(breakdown["negative_factors"][0]["description"],
                             "Kubernetes preferred skill denial")

            app = FastAPI()
            app.include_router(create_matching_explanations_router(reopened))
            with TestClient(app) as client:
                url = "/profiles/fixture/search-profiles/preferred-denial-search/jobs/preferred-denial-job/match-explanation"
                ordinary_response = client.get(url)
                self.assertEqual(ordinary_response.status_code, 200, ordinary_response.text)
                self.assertEqual(ordinary_response.json()["score"], 63.67)
                self.assertEqual(ordinary_response.json()["preferred_skill_deduction_points"], 3.0)

                legacy = build_explanation(
                    reopened.job(job_id), reopened.profile("fixture"),
                    scoring_method_version=LEGACY_SCORING_METHOD_VERSION,
                )
                with reopened.engine.begin() as connection:
                    connection.execute(m.matches.update().where(
                        m.matches.c.job_id == job_id,
                        m.matches.c.profile_id == "fixture",
                    ).values(score=legacy["score"], missing=legacy["missing"],
                             components=legacy["components"]))
                legacy_response = client.get(url)
                self.assertEqual(legacy_response.status_code, 200, legacy_response.text)
                self.assertEqual(legacy_response.json()["score"], 66.67)
                self.assertNotIn("scoring_method_version", legacy_response.json())
                recalculate(reopened, "fixture", candidate_job_ids=[job_id])

                with reopened.engine.begin() as connection:
                    row = connection.execute(select(m.search_profiles).where(
                        m.search_profiles.c.id == "preferred-denial-search",
                    )).mappings().one()
                    criteria = dict(row["criteria"])
                    criteria["role_scoring_profile"] = {
                        "id": "systems-denial-profile", "version": "synthetic-v1",
                        "schema_version": 1, "role_family": "Systems",
                        "weights": {"skills": 100}, "thresholds": {},
                    }
                    connection.execute(m.search_profiles.update().where(
                        m.search_profiles.c.id == "preferred-denial-search",
                    ).values(criteria=criteria))
                recalculate(
                    reopened, "fixture", candidate_job_ids=[job_id],
                    scoring_criteria=criteria,
                )
                selected = reopened.job(job_id, profile_id="fixture")["match"]
                self.assertEqual(selected["components"]["scoring_method_scope"], "selected_search")
                self.assertEqual(selected["components"]["score_before_preferred_denial"], 66.67)
                self.assertEqual(selected["components"]["preferred_skill_deduction_points"], 3.0)
                self.assertEqual(selected["score"], 63.67)
                selected_breakdown = build_saved_match_breakdown(
                    selected["score"], selected["components"],
                )
                self.assertEqual(selected_breakdown["state"], "READY")
                self.assertEqual(selected_breakdown["negative_points_deduction"], 3.0)
                selected_response = client.get(url)
                self.assertEqual(selected_response.status_code, 200, selected_response.text)
                self.assertEqual(selected_response.json()["score"], 63.67)
                self.assertEqual(selected_response.json()["scoring_method_scope"], "selected_search")
                self.assertEqual(selected_response.json()["preferred_skill_deduction_points"], 3.0)

                valid_components = selected["components"]
                for field, value in (
                    ("scoring_method_scope", []),
                    ("method", []),
                    ("preferred_skill_deduction_points", 10 ** 1000),
                ):
                    malformed = {**valid_components, field: value}
                    with reopened.engine.begin() as connection:
                        connection.execute(m.matches.update().where(
                            m.matches.c.job_id == job_id,
                            m.matches.c.profile_id == "fixture",
                        ).values(components=malformed))
                    malformed_response = client.get(url)
                    self.assertEqual(malformed_response.status_code, 409, malformed_response.text)
                    self.assertEqual(
                        malformed_response.json()["detail"]["code"],
                        "MATCH_EXPLANATION_STALE_CONTEXT",
                    )
                    with reopened.engine.begin() as connection:
                        connection.execute(m.matches.update().where(
                            m.matches.c.job_id == job_id,
                            m.matches.c.profile_id == "fixture",
                        ).values(components=valid_components))
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
