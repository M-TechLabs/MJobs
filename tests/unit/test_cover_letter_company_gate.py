"""Verified company identity gates new cover letters (MJ-REQ-100 owner decision)."""
import unittest

from services.company_discovery.domains import exact_company_name_key
from services.documents.cover_letter import build_cover_letter, require_verified_company
from services.documents.errors import PreparationError
from tests.integration.test_spine import PROFILE


class CoverLetterCompanyGateTests(unittest.TestCase):
    def test_verified_identity_passes(self):
        require_verified_company(True)

    def test_unverified_or_unknown_identity_is_refused_with_stable_code(self):
        for value in (False, None, "VERIFIED", 1, "SOURCE_LISTED", "USER_ENTERED_UNVERIFIED"):
            with self.subTest(value=value):
                with self.assertRaises(PreparationError) as raised:
                    require_verified_company(value)
                self.assertEqual(raised.exception.code, "COVER_LETTER_COMPANY_UNVERIFIED")

    def test_gate_is_not_inside_builder_so_saved_letter_inputs_still_build(self):
        # Saved letters are re-validated by rebuilding text; the builder itself
        # must keep working for a source-listed company so history stays readable.
        job = {
            "title": "Systems Administrator", "company": "Acme",
            "skills": ["Python"], "description": "Responsibilities:\nMaintain Linux systems.",
            "attributes": {"company_identity": "SOURCE_LISTED", "skill_evidence": "description_mentions",
                           "required_skills": ["Python"]},
        }
        fact = dict(PROFILE["facts"][0], id="fact-1", kind="skill", text="Maintained Linux systems.",
                    source="synthetic approved work history", verified=True, user_approved=True,
                    confidence=98)
        paragraphs, context = build_cover_letter(PROFILE, job, [fact])
        self.assertEqual(context["fact_ids"], ["fact-1"])
        self.assertTrue(paragraphs)

    def test_exact_company_name_key_preserves_exact_spelling_and_rejects_empty(self):
        # Confirmation identity never folds case, width or punctuation: any
        # rename away from the confirmed spelling must ask the user again.
        self.assertEqual(exact_company_name_key("ＡＣＭＥ　ＩＮＣ．"), "ＡＣＭＥ　ＩＮＣ．")
        self.assertNotEqual(exact_company_name_key("ＡＣＭＥ　ＩＮＣ．"),
                            exact_company_name_key("ACME INC."))
        self.assertNotEqual(exact_company_name_key("Acme Inc."),
                            exact_company_name_key("Acme Inc"))
        self.assertNotEqual(exact_company_name_key("Acme  Inc."),
                            exact_company_name_key("Acme Inc."))
        self.assertNotEqual(exact_company_name_key("Acme Inc"),
                            exact_company_name_key("acme inc"))
        self.assertNotEqual(exact_company_name_key("Example Systems Inc. 株式会社"),
                            exact_company_name_key("Example Systems Inc."))
        self.assertNotEqual(exact_company_name_key("Example Systems Inc.株式会社"),
                            exact_company_name_key("Example Systems Inc. 株式会社"))
        self.assertEqual(exact_company_name_key("株式会社"), "株式会社")
        self.assertEqual(exact_company_name_key("q\u0301"), "q\u0301")
        self.assertNotEqual(exact_company_name_key("e\u0301"),
                            exact_company_name_key("\u00e9"))
        self.assertEqual(exact_company_name_key("  !!!  "), "")


if __name__ == "__main__":
    unittest.main()
