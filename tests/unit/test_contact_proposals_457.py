"""Source-only acceptance cases for MJ-REF-046 contact proposals."""
import unittest

from services.company_discovery.contact_proposals import (
    build_contact_proposals,
    mark_contact_proposal_reviewed,
)


class ContactProposal457Tests(unittest.TestCase):
    def scope(self):
        return {
            "profile_id": "profile-synthetic-1",
            "company_id": "company-synthetic-1",
            "company_purpose": "Platform reliability hiring",
            "job_id": "job-synthetic-1",
            "job_role": "Senior Reliability Engineer",
        }

    def evidence(self, **changes):
        item = {
            **self.scope(),
            "source_reference": "https://careers.example.test/role",
            "observed_at": "2026-12-14T15:00:00Z",
            "attributed_name": "Riley Example",
            "role_excerpt": "Riley Example, hiring manager for the reliability team.",
        }
        item.update(changes)
        return item

    def propose(self, *evidence):
        return build_contact_proposals(**self.scope(), evidence=list(evidence))

    def test_exact_user_evidence_is_scoped_and_only_hands_off_after_review(self):
        proposal = self.propose(self.evidence())["proposals"][0]
        self.assertEqual(proposal["attributed_name"], "Riley Example")
        self.assertEqual(proposal["role_excerpt"], self.evidence()["role_excerpt"])
        self.assertEqual(proposal["scope"], self.scope())
        self.assertEqual(proposal["disposition"], "AWAITING_USER_REVIEW")
        handoff = mark_contact_proposal_reviewed(
            proposal, user_reviewed=True, reviewed_at="2026-12-14T15:05:00Z")
        self.assertEqual(handoff["status"], "USER_REVIEWED_CANDIDATE")
        self.assertTrue(handoff["candidate"]["user_reviewed"])
        self.assertEqual(handoff["crm_contact_draft"], {
            "name": "Riley Example",
            "role": self.evidence()["role_excerpt"],
            "organization": "",
            "email": "",
            "source_type": "CITED_SOURCE",
            "source_url": self.evidence()["source_reference"],
        })
        self.assertEqual(handoff["crm_links"], [
            {"type": "company", "entity_id": "company-synthetic-1",
             "label": "Platform reliability hiring"},
            {"type": "job", "entity_id": "job-synthetic-1",
             "label": "Senior Reliability Engineer"},
        ])
        self.assertFalse(handoff["crm_write_performed"])
        self.assertEqual(handoff["outbound_action"], "NONE")

    def test_conflicting_names_are_review_only(self):
        result = self.propose(self.evidence(), self.evidence(attributed_name="Casey Example"))
        self.assertTrue(all("CONFLICTING_IDENTITIES" in p["review_reasons"]
                            for p in result["proposals"]))
        self.assertTrue(all(p["crm_handoff"] is None for p in result["proposals"]))

    def test_missing_provenance_cannot_enter_crm_handoff(self):
        result = self.propose(self.evidence(source_reference="", observed_at=""))
        proposal = result["proposals"][0]
        self.assertIn("MISSING_PROVENANCE", proposal["review_reasons"])
        self.assertIsNone(proposal["crm_handoff"])

    def test_foreign_scope_is_quarantined(self):
        result = self.propose(self.evidence(profile_id="another-profile"))
        proposal = result["proposals"][0]
        self.assertIn("FOREIGN_SCOPE", proposal["review_reasons"])
        self.assertIsNone(proposal["crm_handoff"])

    def test_contact_details_and_identity_links_are_not_accepted(self):
        with self.assertRaisesRegex(ValueError, "CONTACT_EVIDENCE_UNSUPPORTED_FIELD"):
            self.propose(self.evidence(email="riley@example.test", profile_url="https://social.example.test/riley"))

    def test_evidence_bundle_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "CONTACT_EVIDENCE_LIMIT"):
            self.propose(*([self.evidence()] * 21))

    def test_unreviewed_or_ineligible_proposal_cannot_be_marked_for_handoff(self):
        proposal = self.propose(self.evidence())["proposals"][0]
        with self.assertRaisesRegex(ValueError, "CONTACT_PROPOSAL_REVIEW_REQUIRED"):
            mark_contact_proposal_reviewed(proposal, user_reviewed=False,
                                           reviewed_at="2026-12-14T15:05:00Z")
        conflicted = self.propose(self.evidence(), self.evidence(attributed_name="Casey Example"))
        with self.assertRaisesRegex(ValueError, "CONTACT_PROPOSAL_NOT_ELIGIBLE_FOR_REVIEW"):
            mark_contact_proposal_reviewed(conflicted["proposals"][0], user_reviewed=True,
                                           reviewed_at="2026-12-14T15:05:00Z")


if __name__ == "__main__":
    unittest.main()
