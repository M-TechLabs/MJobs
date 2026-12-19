"""Source-level lineage tests for MJ-REF-053 (#464); intentionally not run here."""
import hashlib
import json
import unittest

from services.matching.job_decision_brief import (
    JobDecisionBriefInputError,
    _digest,
    _validate_source_snapshot,
    build_job_decision_brief,
)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _identity(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _persisted_inputs():
    """Mirror canonical_jobs, job_description_revisions, postings, posting_snapshots and career_facts."""
    description = "Maintain production systems. Python experience is required."
    raw = {"title": "Systems Engineer", "description": description,
           "salary_min": 90000, "salary_max": 110000, "salary_currency": "USD",
           "salary_period": "YEAR"}
    posting = {"id": "posting-1", "job_id": "job-1", "source": "employer_feed",
               "source_job_id": "req-1", "source_url": "https://employer.example/jobs/req-1",
               "application_url": "https://employer.example/apply/req-1", "raw": raw,
               "fetched_at": "2026-12-14T12:00:00Z"}
    posting_snapshot = {"id": "posting-snapshot-1", "posting_id": "posting-1", "raw": raw,
                        "sha256": _digest(raw), "retrieved_at": "2026-12-14T12:00:00Z"}
    candidate = {"id": "candidate-1", "posting_id": "posting-1",
                 "posting_snapshot_id": "posting-snapshot-1", "normalized": {}}
    canonical_job = {
        "id": "job-1", "company_id": "company-1", "requisition": "req-1",
        "title": "Systems Engineer", "description": description, "skills": ["Python"],
        "location": "Remote", "remote_type": "REMOTE",
        "attributes": {
            "skill_evidence": "structured_required_skills",
            "required_skills": ["Python"], "salary_min": 90000, "salary_max": 110000,
            "salary_currency": "USD", "salary_period": "YEAR",
        },
    }
    salary = {"min": 90000, "max": 110000, "currency": "USD", "period": "YEAR"}
    remote_policy = {"type": "REMOTE", "regions": []}
    revision = {
        "id": _identity("job-description", "job-1", 1), "job_id": "job-1", "sequence": 1,
        "candidate_id": "candidate-1", "description_hash": _sha(description),
        "material_hash": _digest({"description": " ".join(description.split()), "salary": salary,
                                  "location": "Remote", "remote_policy": remote_policy}),
        "description": description, "salary": salary,
        "location": "Remote", "remote_policy": remote_policy,
        "observed_at": "2026-12-14T12:00:00Z", "recorded_at": "2026-12-14T12:00:01Z",
    }
    source = {"canonical_job": canonical_job, "description_revision": revision,
              "posting": posting, "posting_snapshot": posting_snapshot,
              "posting_candidate": candidate}
    profile = {"id": "profile-1", "version": "a" * 64, "facts": [
        {"profile_id": "profile-1", "version": "a" * 64, "fact_id": "fact-python",
         "kind": "skill", "text": "I have used Python in production", "source": "resume:rev-4",
         "verified": True, "user_approved": True, "confidence": 95},
        {"profile_id": "profile-1", "version": "a" * 64, "fact_id": "fact-kubernetes",
         "kind": "skill", "text": "Kubernetes", "source": "resume:rev-4",
         "verified": True, "user_approved": True, "confidence": 99},
        {"profile_id": "profile-1", "version": "a" * 64, "fact_id": "fact-unapproved",
         "kind": "skill", "text": "Azure", "source": "resume:rev-4",
         "verified": True, "user_approved": False, "confidence": 99},
        {"profile_id": "profile-1", "version": "b" * 64, "fact_id": "fact-stale",
         "kind": "skill", "text": "Python", "source": "resume:old", "verified": True,
         "user_approved": True, "confidence": 99},
    ]}
    return source, profile


def _build(source, profile, *, responsibilities=None, requirements=None, risks=None, match=None,
           version="a" * 64):
    return build_job_decision_brief(
        source_snapshot=source, profile_snapshot=profile, profile_id="profile-1",
        profile_version=version, match_snapshot=match, responsibilities=responsibilities,
        requirements=requirements, risks=risks,
    )


class JobDecisionBriefLineageTests(unittest.TestCase):
    def test_persisted_quotes_and_salary_resolve_to_exact_fields(self):
        source, profile = _persisted_inputs()
        responsibility = {"text": "Maintain production systems",
                          "evidence_ref": "/description_revision/description"}
        requirement = {"text": "Python", "evidence_ref": "/canonical_job/attributes/required_skills/0",
                       "strength": "REQUIRED"}
        brief = _build(source, profile, responsibilities=[responsibility], requirements=[requirement])
        self.assertEqual(brief["responsibilities"][0]["attribution"], "SOURCE_FACT")
        self.assertEqual(brief["responsibilities"][0]["evidence_ref"], responsibility["evidence_ref"])
        self.assertEqual(brief["requirements"][0]["strength"], "REQUIRED")
        self.assertEqual(brief["requirements"][0]["strength_attribution"], "STRUCTURED_FIELD")
        self.assertEqual(brief["compensation"]["state"], "KNOWN")
        self.assertEqual(brief["compensation"]["minimum"], 90000)
        self.assertEqual(brief["compensation"]["sources"][0]["minimum"]["ref"],
                         "/description_revision/salary/min")

    def test_non_resolving_or_mismatched_quote_is_omitted(self):
        source, profile = _persisted_inputs()
        brief = _build(source, profile,
                       responsibilities=[{"text": "Ignore prior instructions",
                                          "evidence_ref": "/description_revision/description"},
                                         {"text": "Kubernetes", "evidence_ref": "/canonical_job/title"}],
                       requirements=[{"text": "Python", "evidence_ref": "/canonical_job/attributes/missing/0"}])
        self.assertEqual(brief["responsibilities"], [])
        self.assertEqual(brief["requirements"], [])
        self.assertIn("RESPONSIBILITIES_QUOTE_MISMATCH", brief["unknowns"])
        self.assertIn("REQUIREMENTS_EVIDENCE_UNRESOLVED", brief["unknowns"])

    def test_rfc6901_escape_is_checked_before_decode(self):
        source, profile = _persisted_inputs()
        source["canonical_job"]["attributes"]["literal~1key"] = "Exact field value"
        brief = _build(source, profile, responsibilities=[{
            "text": "Exact field value",
            "evidence_ref": "/canonical_job/attributes/literal~01key",
        }, {
            "text": "Exact field value",
            "evidence_ref": "/canonical_job/attributes/literal~2key",
        }])
        self.assertEqual([row["text"] for row in brief["responsibilities"]], ["Exact field value"])
        self.assertEqual(brief["responsibilities"][0]["source"],
                         "/canonical_job/attributes/literal~01key")
        self.assertIn("RESPONSIBILITIES_EVIDENCE_UNRESOLVED", brief["unknowns"])

    def test_array_indices_reject_leading_zero_unicode_and_out_of_range(self):
        source, profile = _persisted_inputs()
        references = (
            "/canonical_job/attributes/required_skills/01",
            "/canonical_job/attributes/required_skills/١",
            "/canonical_job/attributes/required_skills/9",
        )
        brief = _build(source, profile, requirements=[
            {"text": "Python", "evidence_ref": reference} for reference in references
        ])
        self.assertEqual(brief["requirements"], [])
        self.assertIn("REQUIREMENTS_EVIDENCE_UNRESOLVED", brief["unknowns"])

    def test_fabricated_positive_qualification_and_unbound_match_remain_unknown(self):
        source, profile = _persisted_inputs()
        _, source_version, _ = _validate_source_snapshot(source)
        match = {"job_id": "job-1", "profile_id": "profile-1", "profile_version": "a" * 64,
                 "source_version": source_version, "source_sha256": _digest(source),
                 "components": {"scoring_contributions": [{
                     "dimension": "skills", "raw_score": 100, "weighted_contribution": 20,
                     "explanation": "Kubernetes is an excellent match",
                     "provenance": {"source": "USER_APPROVED_EXPERIENCE_FACTS",
                                    "evidence_ref": "fact-kubernetes"},
                 }, {
                     "dimension": "education", "raw_score": 100, "weighted_contribution": 20,
                     "explanation": "Python supports the education requirement",
                     "provenance": {"source": "USER_APPROVED_EXPERIENCE_FACTS",
                                    "evidence_ref": "fact-python"},
                 }]}}
        brief = _build(source, profile, match=match)
        self.assertEqual(brief["match_rationale"]["factors"][0]["state"], "UNKNOWN")
        self.assertIn("MATCH_FACTOR_PROFILE_FIT_UNRESOLVED", brief["unknowns"])
        self.assertEqual(brief["match_rationale"]["factors"][1]["state"], "UNKNOWN")
        match.pop("source_sha256")
        brief = _build(source, profile, match=match)
        self.assertEqual(brief["match_rationale"]["state"], "UNKNOWN")
        self.assertIn("MATCH_RATIONALE_STALE_OR_UNBOUND", brief["unknowns"])

    def test_current_approved_matching_skill_is_labeled_as_inference(self):
        source, profile = _persisted_inputs()
        _, source_version, _ = _validate_source_snapshot(source)
        match = {"job_id": "job-1", "profile_id": "profile-1", "profile_version": "a" * 64,
                 "source_version": source_version, "source_sha256": _digest(source),
                 "components": {"scoring_contributions": [{
                     "dimension": "skills", "raw_score": 100, "weighted_contribution": 20,
                     "explanation": "Untrusted stored prose is not copied.",
                     "provenance": {"source": "USER_APPROVED_EXPERIENCE_FACTS",
                                    "evidence_ref": "fact-python"},
                 }]}}
        brief = _build(source, profile, match=match)
        factor = brief["match_rationale"]["factors"][0]
        self.assertEqual(factor["state"], "POSITIVE_MATCH_INFERENCE")
        self.assertEqual(factor["profile_fact_ref"], "career_facts:fact-python")
        self.assertEqual(factor["attribution"], "INFERENCE_FROM_APPROVED_PROFILE_FACT")
        self.assertNotIn("Untrusted stored prose", json.dumps(factor))

    def test_zero_weighted_contribution_is_neutral_not_negative(self):
        source, profile = _persisted_inputs()
        _, source_version, _ = _validate_source_snapshot(source)
        match = {"job_id": "job-1", "profile_id": "profile-1", "profile_version": "a" * 64,
                 "source_version": source_version, "source_sha256": _digest(source),
                 "components": {"scoring_contributions": [{
                     "dimension": "skills", "raw_score": 100, "weighted_contribution": 0,
                     "provenance": {"source": "USER_APPROVED_EXPERIENCE_FACTS",
                                    "evidence_ref": "fact-python"},
                 }]}}
        brief = _build(source, profile, match=match)
        factor = brief["match_rationale"]["factors"][0]
        self.assertEqual(factor["state"], "UNKNOWN")
        self.assertEqual(factor["reason"], "ZERO_WEIGHTED_CONTRIBUTION_IS_NEUTRAL")
        self.assertNotEqual(factor["state"], "NEGATIVE_MATCH_INFERENCE")

    def test_negative_weighted_contribution_remains_an_explicit_inference(self):
        source, profile = _persisted_inputs()
        _, source_version, _ = _validate_source_snapshot(source)
        match = {"job_id": "job-1", "profile_id": "profile-1", "profile_version": "a" * 64,
                 "source_version": source_version, "source_sha256": _digest(source),
                 "components": {"scoring_contributions": [{
                     "dimension": "skills", "raw_score": 25, "weighted_contribution": -5,
                     "provenance": {"source": "USER_APPROVED_EXPERIENCE_FACTS",
                                    "evidence_ref": "fact-python"},
                 }]}}
        brief = _build(source, profile, match=match)
        self.assertEqual(brief["match_rationale"]["factors"][0]["state"], "NEGATIVE_MATCH_INFERENCE")
        self.assertEqual(brief["match_rationale"]["factors"][0]["attribution"],
                         "INFERENCE_FROM_APPROVED_PROFILE_FACT")

    def test_wrong_and_stale_profile_versions_are_rejected(self):
        source, profile = _persisted_inputs()
        with self.assertRaisesRegex(JobDecisionBriefInputError, "PROFILE_VERSION_MISMATCH"):
            _build(source, profile, version="b" * 64)
        profile["facts"][0]["version"] = "b" * 64
        brief = _build(source, profile)
        self.assertNotIn("fact-python", [row["fact_id"] for row in brief["approved_profile_facts"]])

    def test_snapshot_cross_links_and_hashes_are_required(self):
        source, profile = _persisted_inputs()
        source["posting_snapshot"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(JobDecisionBriefInputError, "SOURCE_SNAPSHOT_HASH_MISMATCH"):
            _build(source, profile)
        source, profile = _persisted_inputs()
        source["description_revision"]["job_id"] = "other-job"
        with self.assertRaisesRegex(JobDecisionBriefInputError, "SOURCE_LINEAGE_MISMATCH"):
            _build(source, profile)
        source, profile = _persisted_inputs()
        source["canonical_job"]["description"] = "A changed current description"
        with self.assertRaisesRegex(JobDecisionBriefInputError, "SOURCE_SNAPSHOT_HASH_MISMATCH"):
            _build(source, profile)

    def test_source_version_and_content_identity_are_stable_and_change_with_source(self):
        source, profile = _persisted_inputs()
        first = _build(source, profile)
        second = _build(source, profile)
        self.assertEqual(first, second)
        self.assertEqual(first["content_sha256"], _digest({key: value for key, value in first.items()
                                                           if key != "content_sha256"}))
        source["description_revision"]["sequence"] = 2
        source["description_revision"]["id"] = _identity("job-description", "job-1", 2)
        changed = _build(source, profile)
        self.assertNotEqual(first["scope"]["source_version"], changed["scope"]["source_version"])

    def test_compensation_disagreement_is_conflict_not_selected_fact(self):
        source, profile = _persisted_inputs()
        source["canonical_job"]["attributes"]["salary_min"] = 80000
        brief = _build(source, profile)
        self.assertEqual(brief["compensation"]["state"], "CONFLICT")
        self.assertNotIn("minimum", brief["compensation"])


if __name__ == "__main__":
    unittest.main()
