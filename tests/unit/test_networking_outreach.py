from copy import deepcopy
import unittest
from unittest.mock import patch
from sqlalchemy.exc import NoResultFound

from services.career_profile.networking_outreach import (
    NetworkingOutreachError,
    create_networking_outreach_draft,
    get_networking_outreach_draft,
    list_networking_outreach_facts,
    list_networking_outreach_drafts,
    _job_fingerprint,
)


class Store:
    engine = object()
    selection = "current"

    def profile(self, profile_id):
        if profile_id not in {"profile-1", "profile-2"}:
            raise LookupError(profile_id)
        return {"id": profile_id, "version": "profile-v1", "facts": [
            {"fact_id": "fact-1", "text": "Improved systems uptime by 20%.",
             "source": "user-reviewed resume", "verified": True,
             "user_approved": True, "confidence": 95},
        ]}

    def job(self, job_id, profile_id):
        if self.selection == "missing":
            raise NoResultFound()
        version = "old-profile-version" if self.selection == "stale" else "profile-v1"
        return {
            "canonical_job_id": job_id, "title": "Platform Engineer", "company_name": "Example Co",
            "responsibilities": ["Improve service reliability"],
            "match": {"profile_id": "another-profile" if self.selection == "foreign" else profile_id,
                      "profile_version": version},
        } if self.selection != "foreign" else {
            "canonical_job_id": job_id, "title": "Platform Engineer", "company_name": "Example Co",
            "responsibilities": [], "match": None,
        }


class Repository:
    def __init__(self):
        self.rows = []
        self.requests = {}

    def create_version(self, content, *, request_id):
        scope = (content["profile_id"], content["job_id"], request_id)
        prior = self.requests.get(scope)
        semantic = {key: value for key, value in content.items() if key != "created_at"}
        if prior:
            old = {key: value for key, value in prior.items() if key not in {"created_at", "draft_id", "draft_version"}}
            if semantic != old:
                error = ValueError("conflict")
                error.code = "IDEMPOTENCY_CONFLICT"
                raise error
            return deepcopy(prior)
        version = 1 + sum(row["profile_id"] == content["profile_id"] and row["job_id"] == content["job_id"] for row in self.rows)
        row = {**deepcopy(content), "draft_id": f"draft-{len(self.rows) + 1}",
               "draft_version": version}
        self.rows.append(row)
        self.requests[scope] = deepcopy(row)
        return deepcopy(row)

    def list_versions(self, profile_id, job_id):
        return deepcopy([row for row in self.rows
                          if row["profile_id"] == profile_id and row["job_id"] == job_id])

    def get_version(self, profile_id, job_id, draft_id):
        return next((deepcopy(row) for row in self.rows if row["profile_id"] == profile_id
                     and row["job_id"] == job_id and row["draft_id"] == draft_id), None)


class NetworkingOutreachTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.repository = Repository()
        self.job = {
            "canonical_job_id": "job-1", "title": "Platform Engineer",
            "company_name": "Example Co", "company_id": "company-1",
            "description_text": "", "responsibilities": ["Improve service reliability"],
            "required_qualifications": [], "preferred_qualifications": [], "skills": [],
        }

    def create(self, fact_ids=("fact-1",), *, request_id=None, job=None,
               expected_profile_version="profile-v1"):
        from services.career_profile.networking_outreach import _job_fingerprint
        job = job or self.job
        with patch("services.career_profile.networking_outreach._job", return_value=job):
            return create_networking_outreach_draft(
                self.store, self.repository, "profile-1", "job-1", list(fact_ids),
                request_id=request_id or f"request-{len(self.repository.rows) + 1}",
                expected_profile_version=expected_profile_version,
                expected_job_fingerprint=_job_fingerprint(job))

    def test_creates_grounded_draft_only_content_with_generic_contact_roles(self):
        draft = self.create()
        self.assertTrue(draft["draft_only"])
        self.assertFalse(draft["sent"])
        self.assertIn("Improved systems uptime by 20%", draft["body"])
        self.assertIn("Improve service reliability", draft["body"])
        self.assertEqual(draft["contact_role_suggestions"], [
            "Recruiter", "Talent acquisition partner", "Hiring manager"])
        self.assertIn("career_fact:fact-1", draft["source_refs"])
        self.assertTrue(any(value.startswith("canonical_job:job-1:") for value in draft["source_refs"]))

    def test_scrubs_email_phone_url_and_handles_from_verified_source_text(self):
        profile = self.store.profile("profile-1")
        profile["facts"][0]["text"] = "Improved uptime; reach me at alice@example.test or 555-555-1212 https://secret.example/contact @alice"
        with patch.object(self.store, "profile", return_value=profile), patch(
                "services.career_profile.networking_outreach._job", return_value=self.job):
            draft = create_networking_outreach_draft(
                self.store, self.repository, "profile-1", "job-1", ["fact-1"], request_id="scrub",
                expected_profile_version="profile-v1",
                expected_job_fingerprint=_job_fingerprint(self.job))
        for unsafe in ("alice@example.test", "555-555-1212", "secret.example", "@alice"):
            self.assertNotIn(unsafe, draft["body"])
        self.assertIn("[redacted]", draft["body"])

    def test_rejects_unverified_unapproved_missing_and_empty_evidence(self):
        profile = self.store.profile("profile-1")
        profile["facts"][0]["verified"] = False
        with patch.object(self.store, "profile", return_value=profile), patch(
                "services.career_profile.networking_outreach._job", return_value=self.job):
            with self.assertRaisesRegex(NetworkingOutreachError, "verified"):
                create_networking_outreach_draft(self.store, self.repository, "profile-1", "job-1", ["fact-1"],
                    request_id="unverified", expected_profile_version="profile-v1",
                    expected_job_fingerprint=_job_fingerprint(self.job))
        with self.assertRaises(NetworkingOutreachError):
            self.create(())
        with self.assertRaises(NetworkingOutreachError):
            self.create(("missing",))

    def test_creates_immutable_versions_and_reads_back_exact_scope(self):
        first = self.create()
        second = self.create()
        self.assertEqual((first["draft_version"], second["draft_version"]), (1, 2))
        self.assertEqual([row["draft_id"] for row in list_networking_outreach_drafts(
            self.store, self.repository, "profile-1", "job-1")], ["draft-1", "draft-2"])
        self.assertEqual(get_networking_outreach_draft(
            self.store, self.repository, "profile-1", "job-1", first["draft_id"]), first)
        self.assertIsNone(get_networking_outreach_draft(
            self.store, self.repository, "profile-2", "job-1", first["draft_id"]))
        self.assertEqual(first["body"], self.repository.rows[0]["body"])

    def test_same_intent_replays_and_conflicting_or_stale_scope_fails_closed(self):
        first = self.create(request_id="stable-intent")
        self.assertEqual(self.create(request_id="stable-intent"), first)
        changed_job = {**self.job, "title": "Different displayed job"}
        with self.assertRaises(NetworkingOutreachError) as caught:
            self.create(request_id="stable-intent", job=changed_job)
        self.assertEqual(caught.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self.repository.rows), 1)
        with self.assertRaises(NetworkingOutreachError) as caught:
            self.create(request_id="stale-intent", expected_profile_version="old-profile")
        self.assertEqual(caught.exception.code, "STALE_CONTEXT")
        self.assertEqual(len(self.repository.rows), 1)

    def test_repository_reads_remain_confined_to_exact_profile_job_scope(self):
        created = self.create(request_id="scope-control")
        self.assertIsNone(self.repository.get_version("profile-2", "job-1", created["draft_id"]))
        self.assertIsNone(self.repository.get_version("profile-1", "job-2", created["draft_id"]))

    def test_eligible_fact_list_omits_unapproved_and_duplicate_facts(self):
        profile = self.store.profile("profile-1")
        profile["facts"].extend([
            {"fact_id": "not-approved", "text": "draft", "source": "resume",
             "verified": True, "user_approved": False, "confidence": 99},
            {"fact_id": "fact-1", "text": "duplicate", "source": "resume",
             "verified": True, "user_approved": True, "confidence": 99},
        ])
        with patch.object(self.store, "profile", return_value=profile):
            result = list_networking_outreach_facts(self.store, "profile-1")
        self.assertEqual(result["facts"], [])

    def test_create_refuses_foreign_stale_and_missing_selected_jobs(self):
        expected = {"foreign": "JOB_NOT_SELECTED", "stale": "STALE_CONTEXT", "missing": "JOB_NOT_FOUND"}
        for state, code in expected.items():
            with self.subTest(state=state):
                self.store.selection = state
                with self.assertRaises(NetworkingOutreachError) as caught:
                    create_networking_outreach_draft(
                        self.store, self.repository, "profile-1", "job-1", ["fact-1"], request_id=f"{state}",
                        expected_profile_version="profile-v1",
                        expected_job_fingerprint=_job_fingerprint(self.job))
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.repository.rows, [])
        self.store.selection = "current"

    def test_scoped_reads_refuse_foreign_and_stale_selected_job_context(self):
        for state, code in (("foreign", "JOB_NOT_SELECTED"), ("stale", "STALE_CONTEXT")):
            with self.subTest(state=state):
                self.store.selection = state
                with self.assertRaises(NetworkingOutreachError) as caught:
                    list_networking_outreach_drafts(self.store, self.repository, "profile-1", "job-1")
                self.assertEqual(caught.exception.code, code)
        self.store.selection = "current"


if __name__ == "__main__":
    unittest.main()
