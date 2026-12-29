"""API review gates and live status for PERSONAL company discovery requests."""
import copy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.requests import record_discovery_request
from tests.integration.test_spine import PROFILE


class DiscoveryRequestApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        self._seed_request()

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _seed_request(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(id="company", name="Employer", domain=""))
            connection.execute(m.company_sources.insert().values(
                id="source", company_id="company", provider="rss", tenant="tenant",
                endpoint="https://employer.example/feed", discovered_automatically=True,
                collection_strategy="RSS", confidence=0.9, enabled=True,
                last_success="2026-10-03T00:00:00Z"))
            connection.execute(m.jobs.insert().values(
                id="job", company_id="company", requisition="req", title="Role",
                description="Description", skills=[], location="Remote", remote_type="REMOTE",
                attributes={"source_resolution": {"selected_candidate_id": "candidate"}}))
            connection.execute(m.postings.insert().values(
                id="posting", job_id="job", source="feed", source_job_id="req",
                source_url="https://employer.example/feed", application_url="https://employer.example/jobs/1",
                raw={}, fetched_at="2026-10-03T00:00:00Z"))
            connection.execute(m.posting_snapshots.insert().values(
                id="snapshot", posting_id="posting", raw={},
                sha256="a" * 64, retrieved_at="2026-10-03T00:00:00Z"))
            connection.execute(m.source_quality_observations.insert().values(
                id="quality", company_source_id="source", source_endpoint="https://employer.example/feed",
                observed_at="2026-10-03T00:00:00Z", succeeded=True, available=True))
            connection.execute(m.posting_value_candidates.insert().values(
                id="candidate", posting_id="posting", posting_snapshot_id="snapshot",
                company_source_id="source", quality_observation_id="quality",
                observed_at="2026-10-03T00:00:00Z",
                normalized={"attributes": {"source_endpoint": "https://employer.example/feed"}},
                application_url="https://employer.example/jobs/1"))
        profile = self.store.profile("fixture")
        with self.store.engine.begin() as connection:
            self.request_id = record_discovery_request(
                connection, "job", {"id": "fixture", "version": profile["version"]},
                is_new_company=True)

    def _client(self, mode="PERSONAL"):
        return TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode=mode))

    def _copy_request(self, request_id, profile_id, company_name, reasons, last_seen_at):
        with self.store.engine.connect() as connection:
            base_request = dict(connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one())
            base_company = dict(connection.execute(select(m.companies).where(
                m.companies.c.id == base_request['company_id'])).mappings().one())
            base_source = dict(connection.execute(select(m.company_sources).where(
                m.company_sources.c.id == base_request['company_source_id'])).mappings().one())
            base_job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == base_request['trigger_job_id'])).mappings().one())
            base_posting = dict(connection.execute(select(m.postings).where(
                m.postings.c.job_id == base_job['id'])).mappings().one())
            base_snapshot = dict(connection.execute(select(m.posting_snapshots).where(
                m.posting_snapshots.c.posting_id == base_posting['id'])).mappings().one())
            base_quality = dict(connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.company_source_id == base_source['id'])).mappings().one())
            base_candidate = dict(connection.execute(select(m.posting_value_candidates).where(
                m.posting_value_candidates.c.id == base_request['candidate_id'])).mappings().one())

        suffix = request_id.replace('-', '_')
        company_id, source_id = f'company_{suffix}', f'source_{suffix}'
        job_id, posting_id = f'job_{suffix}', f'posting_{suffix}'
        snapshot_id, quality_id, candidate_id = (
            f'snapshot_{suffix}', f'quality_{suffix}', f'candidate_{suffix}')
        company = {**base_company, 'id': company_id, 'name': company_name, 'domain': ''}
        source = {**base_source, 'id': source_id, 'company_id': company_id,
                  'endpoint': f'https://{suffix}.example/feed',
                  'career_url': f'https://{suffix}.example/careers',
                  'feed_url': f'https://{suffix}.example/feed'}
        job = {**base_job, 'id': job_id, 'company_id': company_id,
               'requisition': suffix, 'attributes': copy.deepcopy(base_job['attributes'])}
        job['attributes']['source_resolution']['selected_candidate_id'] = candidate_id
        posting = {**base_posting, 'id': posting_id, 'job_id': job_id,
                   'source': source_id, 'source_job_id': suffix,
                   'source_url': source['endpoint'],
                   'application_url': f'https://{suffix}.example/jobs/1'}
        snapshot = {**base_snapshot, 'id': snapshot_id, 'posting_id': posting_id}
        quality = {**base_quality, 'id': quality_id, 'company_source_id': source_id,
                   'source_endpoint': source['endpoint']}
        candidate = {**base_candidate, 'id': candidate_id, 'posting_id': posting_id,
                     'posting_snapshot_id': snapshot_id, 'company_source_id': source_id,
                     'quality_observation_id': quality_id,
                     'application_url': posting['application_url']}
        candidate['normalized'] = copy.deepcopy(candidate['normalized'])
        candidate['normalized']['attributes']['source_endpoint'] = source['endpoint']
        profile = self.store.profile(profile_id)
        request = {**base_request, 'id': request_id, 'company_id': company_id,
                   'company_source_id': source_id, 'candidate_id': candidate_id,
                   'trigger_job_id': job_id, 'profile_id': profile_id,
                   'profile_version': profile['version'], 'reasons': reasons,
                   'highest_match_score': 95 if 'HIGH_MATCH_JOB' in reasons else 60,
                   'created_at': last_seen_at, 'last_seen_at': last_seen_at,
                   'state': 'NEEDS_ORIGIN_REVIEW', 'revision': 1,
                   'selected_website': None, 'authorization': None,
                   'domain_evidence': [], 'operation_id': None}
        request['source_snapshot'] = {key: source[key] for key in (
            'id', 'company_id', 'provider', 'tenant', 'endpoint', 'collector_source_id',
            'enabled', 'last_success', 'career_url', 'feed_url', 'public_api_url', 'search_url')}
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(**company))
            connection.execute(m.company_sources.insert().values(**source))
            connection.execute(m.jobs.insert().values(**job))
            connection.execute(m.postings.insert().values(**posting))
            connection.execute(m.posting_snapshots.insert().values(**snapshot))
            connection.execute(m.source_quality_observations.insert().values(**quality))
            connection.execute(m.posting_value_candidates.insert().values(**candidate))
            connection.execute(m.company_discovery_requests.insert().values(**request))

    def test_get_exposes_live_review_status_and_revision(self):
        with self._client() as client:
            response = client.get("/company-discovery/requests")
        self.assertEqual(response.status_code, 200)
        row = next(item for item in response.json()["requests"] if item["id"] == self.request_id)
        self.assertEqual(row["status"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(row["reason"], "EMPLOYER_ORIGIN_UNVERIFIED")
        self.assertEqual(row["highest_match_score"], None)

    def test_scoped_readback_orders_high_match_first_stably_and_isolates_profiles(self):
        self.store.save_profile({**PROFILE, "id": "other-profile", "name": "Other Profile"})
        timestamp = "2026-12-12T10:00:00Z"
        with self.store.engine.begin() as connection:
            connection.execute(m.company_discovery_requests.update().where(
                m.company_discovery_requests.c.id == self.request_id).values(
                    reasons=["PREVIOUSLY_UNSEEN_COMPANY"],
                    last_seen_at="2026-12-11T10:00:00Z"))
        self._copy_request("high-b", "fixture", "High B Systems", ["HIGH_MATCH_JOB"], timestamp)
        self._copy_request("high-a", "fixture", "High A Systems", ["HIGH_MATCH_JOB"], timestamp)
        self._copy_request("normal-new", "fixture", "Normal New Systems",
                           ["PREVIOUSLY_UNSEEN_COMPANY"], timestamp)
        self._copy_request("private-row", "other-profile", "Private Employer",
                           ["HIGH_MATCH_JOB"], timestamp)

        with self._client() as client:
            response = client.get("/company-discovery/requests", headers={"X-Profile-ID": "fixture"})
            other_profile = client.get("/company-discovery/requests?profile_id=other-profile")
            omitted = client.get("/company-discovery/requests")
            invalid = client.get("/company-discovery/requests", headers={"X-Profile-ID": "missing"})
            mismatched = client.get("/company-discovery/requests?profile_id=fixture",
                                    headers={"X-Profile-ID": "other-profile"})

        self.assertEqual(response.status_code, 200)
        items = response.json()["requests"]
        self.assertEqual([item["id"] for item in items], ["high-a", "high-b", "normal-new", self.request_id])
        self.assertTrue(all(item["status"] == "NEEDS_ORIGIN_REVIEW" for item in items))
        self.assertTrue(all(item["operation_id"] is None for item in items))
        self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertNotIn("Private Employer", response.text)
        self.assertEqual(other_profile.status_code, 200)
        self.assertEqual([item["id"] for item in other_profile.json()["requests"]], ["private-row"])
        self.assertNotIn("High A Systems", other_profile.text)
        self.assertEqual(omitted.status_code, 200)
        self.assertEqual(omitted.json()["requests"], [])
        self.assertEqual(invalid.status_code, 404)
        self.assertEqual(mismatched.status_code, 404)

    def test_profile_id_query_is_supported_and_missing_profile_is_not_found(self):
        with self._client() as client:
            response = client.get("/company-discovery/requests?profile_id=fixture")
            invalid = client.get("/company-discovery/requests?profile_id=missing")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json()["requests"]], [self.request_id])
        self.assertEqual(invalid.status_code, 404)

    def test_fixture_mode_rejects_review_action(self):
        fixture = Store(f"sqlite:///{(self.root / 'fixture.db').as_posix()}")
        fixture.migrate()
        fixture.bind_workspace_mode("FIXTURE")
        try:
            with TestClient(create_app(
                    fixture, "http://127.0.0.1:8090", self.root,
                    "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                response = client.post(
                    "/company-discovery/requests/missing/review",
                    json={"website": "https://employer.example", "revision": 1})
        finally:
            fixture.engine.dispose()
        self.assertEqual(response.status_code, 409)
        self.assertIn("personal workspace", response.text)

    def test_shared_ats_and_invalid_websites_are_rejected(self):
        with self._client() as client:
            for website in ("https://job-boards.greenhouse.io/employer", "not-a-url"):
                response = client.post(
                    f"/company-discovery/requests/{self.request_id}/review",
                    json={"website": website, "revision": 1})
                self.assertEqual(response.status_code, 409, website)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one()
        self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")

    def test_stale_revision_is_rejected_without_changing_request(self):
        with self._client() as client:
            response = client.post(
                f"/company-discovery/requests/{self.request_id}/dismiss",
                json={"revision": 99})
        self.assertEqual(response.status_code, 409)
        self.assertIn("REVISION_CONFLICT", response.text)
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one()
        self.assertEqual(row["revision"], 1)
        self.assertEqual(row["state"], "NEEDS_ORIGIN_REVIEW")

    def test_valid_review_queues_durable_operation_and_get_reflects_live_state(self):
        with self._client() as client:
            response = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1})
            self.assertEqual(response.status_code, 202)
            queued = response.json()
            self.assertEqual(queued["status"], "QUEUED")
            self.assertEqual(client.get("/company-discovery/requests").json()["requests"][0]["status"], "QUEUED")
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == queued["operation_id"])).mappings().one()
            request = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one()
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
        self.assertEqual(operation["state"], "QUEUED")
        self.assertEqual(operation["params"]["fetch_mode"], "PUBLIC_HTTPS")
        self.assertEqual(request["state"], "QUEUED")
        self.assertEqual(request["revision"], 2)

    def test_company_discovery_off_blocks_review_before_queue_side_effects(self):
        with self._client() as client:
            current = client.get(
                "/profiles/fixture/automation-switches",
            ).json()
            switches = {
                **current["switches"], "company_discovery_enabled": False,
            }
            saved = client.put(
                "/profiles/fixture/automation-switches",
                json={
                    "expected_version": current["version"],
                    "switches": switches,
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            before = self.store.count("worker_operations")

            response = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1},
            )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("AUTOMATION_COMPANY_DISCOVERY_DISABLED", response.text)
        self.assertEqual(self.store.count("worker_operations"), before)
        with self.store.engine.connect() as connection:
            request = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one()
        self.assertEqual(request["state"], "NEEDS_ORIGIN_REVIEW")
        self.assertEqual(request["revision"], 1)

    def test_explicit_identity_confirmation_is_strict_and_queues_request_company(self):
        with self._client() as client:
            invalid = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1,
                      "confirm_company_identity": "true"})
            self.assertEqual(invalid.status_code, 422)
            missing_name = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1,
                      "confirm_company_identity": True})
            self.assertEqual(missing_name.status_code, 409)
            mismatched_name = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1,
                      "confirm_company_identity": True, "confirmed_company_name": "Other Employer"})
            self.assertEqual(mismatched_name.status_code, 409)
            with self.store.engine.begin() as connection:
                connection.execute(m.company_domains.insert().values(
                    id="verified-company-domain", company_id="company", domain="employer.example",
                    confidence=0.99, verified=True, verification_method="FIRST_PARTY_JOB_LINK",
                    first_seen_at="2026-12-01T00:00:00+00:00",
                    last_verified_at="2026-12-01T00:00:00+00:00", evidence=["synthetic verified domain"],
                ))
            accepted = client.post(
                f"/company-discovery/requests/{self.request_id}/review",
                json={"website": "https://employer.example", "revision": 1,
                      "confirm_company_identity": True, "confirmed_company_name": "Employer"})
        self.assertEqual(accepted.status_code, 202, accepted.text)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == accepted.json()["operation_id"])).mappings().one()
            request = connection.execute(select(m.company_discovery_requests).where(
                m.company_discovery_requests.c.id == self.request_id)).mappings().one()
        self.assertEqual(operation["entity_id"], "company")
        self.assertEqual(request["authorization"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(request["domain_evidence"][0]["method"], "USER_CONFIRMED_DOMAIN")
        self.assertEqual(request["domain_evidence"][0]["confirmed_company_name"], "Employer")
        self.assertEqual(self.store.count("company_domains"), 1)
        with self.store.engine.connect() as connection:
            aliases = connection.execute(select(m.company_aliases.c.id)).all()
            confirmations = connection.execute(select(
                m.company_name_confirmations.c.profile_id,
                m.company_name_confirmations.c.company_id,
                m.company_name_confirmations.c.company_name)).all()
        # The review confirmation is profile-scoped and writes no global alias.
        self.assertEqual(aliases, [])
        self.assertEqual([tuple(row) for row in confirmations],
                         [("fixture", "company", "Employer")])


if __name__ == "__main__":
    unittest.main()
