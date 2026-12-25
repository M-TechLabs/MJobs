"""Approval, preview and Prepare agree on a claim quoted across statement lines."""
import json
import unittest

from apps.api.cover_letter_preview import _job
from services.documents.cover_letter_preview import (
    approved_company_context_job, build_cover_letter_preview,
    cover_letter_preview_fingerprint,
)
from services.documents.history import application_documents
from tests.browser import test_cover_letter_claim_sources as witness


CLAIM = "run private data centres"
LEAD = "We no longer do the following."
SENTENCE = "The old plan was to run private data centres for banks."


class CompanyClaimLineBreakTests(unittest.TestCase):
    def test_review_and_direct_prepare_show_the_sentence_approval_accepted(self):
        case = witness.CoverLetterClaimSourcesBrowserTests()
        real_refresh, real_page = witness.refresh_company_context, witness.PAGE

        def refresh(store, source_id, **kwargs):
            company = case.job["company"]
            organization = json.dumps({
                "@context": "https://schema.org", "@type": "Organization",
                "name": company, "url": f"https://careers.{witness.DOMAIN}/about",
                "description": f"<p>{LEAD} The old plan was to run</p>"
                               "<p>private data centres for banks.</p>",
            })
            # The claim is only in the structured statement, not in visible text.
            witness.PAGE = ('<script type="application/ld+json">'
                            f"{organization}</script><p>regional infrastructure</p>")
            kwargs["summarize"] = lambda _evidence: {
                "company_name": company, "industry": "regional infrastructure",
                "summary": CLAIM, "key_signals": []}
            revision = real_refresh(store, source_id, **kwargs)
            self.assertIn("\n", revision["source_snapshot"]["employer_statement"]["statement"])
            return revision

        witness.refresh_company_context = refresh
        try:
            case.setUp()
        finally:
            witness.refresh_company_context, witness.PAGE = real_refresh, real_page
        self.addCleanup(case.tearDown)
        expected = [{"origin": "EMPLOYER_STATEMENT", "sentence": SENTENCE,
                     "preceding": [LEAD], "cut_off": False}]

        profile = case.store.profile("fixture")
        job, company_context = approved_company_context_job(
            case.store, _job(case.store, case.job["id"]), "fixture")
        preview = build_cover_letter_preview(
            profile, job, profile["facts"], expected_profile_version=profile["version"],
            expected_job_fingerprint=cover_letter_preview_fingerprint(
                job, approved_company_context=company_context),
            approved_company_context=company_context, company_identity_verified=True)
        self.assertEqual(preview["company_claims"][0]["sources"], expected)

        letter = next(
            row for row in application_documents(case.store, case.application_id, case.root)
            if row["kind"] == "cover-letter" and row["version"] == 2)
        self.assertIn(CLAIM, letter["preview_text"])
        self.assertEqual(letter["company_claims"][0]["sources"], expected)


if __name__ == "__main__":
    unittest.main()
