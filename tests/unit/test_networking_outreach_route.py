import unittest
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.networking_outreach import create_networking_outreach_router


class Store:
    def profile(self, profile_id):
        return {"id": profile_id, "version": "a" * 64, "facts": [
            {"fact_id": "fact-1", "text": "Improved reliability.", "source": "approved source",
             "verified": True, "user_approved": True, "confidence": 90},
        ]}

    engine = object()

    def job(self, job_id, profile_id):
        return {"canonical_job_id": job_id, "title": "Engineer", "company_name": "Example Co",
                "responsibilities": [], "match": {"profile_id": profile_id, "profile_version": "a" * 64}}


class Repository:
    def __init__(self):
        self.request_ids = []
        self.refusal = None

    def create_version(self, content, *, request_id):
        if self.refusal:
            error = ValueError("synthetic repository refusal")
            error.code = self.refusal
            raise error
        self.request_ids.append(request_id)
        return {**content, "draft_id": "draft-1", "draft_version": 1}

    def list_versions(self, profile_id, job_id):
        return []

    def get_version(self, profile_id, job_id, draft_id):
        return None


class NetworkingOutreachRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.repository = Repository()
        self.app.include_router(create_networking_outreach_router(Store(), self.repository))
        self.client = TestClient(self.app)
        self.path = "/profiles/profile-1/jobs/job-1/networking-outreach-drafts"

    def tearDown(self):
        self.client.close()

    def test_payload_validation_and_missing_readback_are_safe(self):
        for payload in ({}, {"selected_fact_ids": []}, {"selected_fact_ids": ["x", "x"]},
                        {"selected_fact_ids": ["x"], "send": True}):
            response = self.client.post(self.path, json=payload)
            self.assertEqual(response.status_code, 422, response.text)
        response = self.client.get(self.path + "/missing")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json(), {"detail": {"code": "NETWORKING_OUTREACH_DRAFT_NOT_FOUND"}})

    def test_list_is_profile_and_job_scoped(self):
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200, response.text)
        from services.career_profile.networking_outreach import _job_fingerprint
        self.assertEqual(response.json(), {
            "schema_version": 1, "profile_id": "profile-1", "job_id": "job-1",
            "profile_version": "a" * 64,
            "job_fingerprint": _job_fingerprint(Store().job("job-1", "profile-1")), "drafts": []})

    def test_fact_endpoint_returns_only_approved_sources_and_create_is_draft_only(self):
        from services.career_profile import networking_outreach
        job = {"canonical_job_id": "job-1", "title": "Engineer", "company_name": "Example Co",
               "company_id": "company-1", "description_text": "", "responsibilities": [],
               "required_qualifications": [], "preferred_qualifications": [], "skills": []}
        with patch.object(networking_outreach, "_job", return_value=job):
            facts = self.client.get("/profiles/profile-1/networking-outreach-facts")
            payload = {"selected_fact_ids": ["fact-1"], "request_id": "stable-intent",
                       "expected_profile_version": "a" * 64,
                       "expected_job_fingerprint": networking_outreach._job_fingerprint(job)}
            created = self.client.post(self.path, json=payload)
        self.assertEqual(facts.status_code, 200, facts.text)
        self.assertEqual(facts.json()["facts"][0]["fact_id"], "fact-1")
        self.assertEqual(created.status_code, 201, created.text)
        self.assertTrue(created.json()["draft_only"])
        self.assertFalse(created.json()["sent"])
        self.assertNotIn("send", created.json())
        self.assertEqual(self.repository.request_ids, ["stable-intent"])

    def test_create_requires_exact_displayed_scope_and_rejects_foreign_version(self):
        from services.career_profile import networking_outreach
        job = {"canonical_job_id": "job-1", "title": "Engineer", "company_name": "Example Co",
               "company_id": "company-1", "description_text": "", "responsibilities": [],
               "required_qualifications": [], "preferred_qualifications": [], "skills": []}
        payload = {"selected_fact_ids": ["fact-1"], "request_id": "foreign-intent",
                   "expected_profile_version": "b" * 64,
                   "expected_job_fingerprint": networking_outreach._job_fingerprint(job)}
        with patch.object(networking_outreach, "_job", return_value=job):
            response = self.client.post(self.path, json=payload)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "NETWORKING_OUTREACH_STALE_CONTEXT")
        self.assertEqual(self.repository.request_ids, [])

    def test_repository_conflict_maps_to_bounded_api_error_without_mutation(self):
        from services.career_profile import networking_outreach
        job = {"canonical_job_id": "job-1", "title": "Engineer", "company_name": "Example Co",
               "company_id": "company-1", "description_text": "", "responsibilities": [],
               "required_qualifications": [], "preferred_qualifications": [], "skills": []}
        payload = {"selected_fact_ids": ["fact-1"], "request_id": "conflicting-intent",
                   "expected_profile_version": "a" * 64,
                   "expected_job_fingerprint": networking_outreach._job_fingerprint(job)}
        self.repository.refusal = "IDEMPOTENCY_CONFLICT"
        with patch.object(networking_outreach, "_job", return_value=job):
            response = self.client.post(self.path, json=payload)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": {"code": "NETWORKING_OUTREACH_IDEMPOTENCY_CONFLICT"}})
        self.assertEqual(self.repository.request_ids, [])


if __name__ == "__main__":
    unittest.main()
