"""Source-attribution analytics uses only saved posting and route evidence."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.company_discovery.quality import record_observation
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.source_values import record_candidate
from tests.integration.test_spine import PROFILE


class SourceAttributionAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'source-attribution.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        other = deepcopy(PROFILE)
        other.update(id="other-profile", name="Other Fixture", email="other@example.test")
        self.store.save_profile(other)
        self.sources = {}
        self.company_sources = {}
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="analytics-company", name="Analytics Fixture", domain="",
            ))
            for source_id, tenant, name in (
                ("collector-alpha", "alpha", "Alpha Board"),
                ("collector-alpha-copy", "alpha", "Alpha Mirror"),
                ("collector-beta", "beta", "Beta Board"),
            ):
                connection.execute(m.job_sources.insert().values(
                    id=source_id, provider="mock", tenant=tenant, name=name, enabled=True,
                    strategy="PUBLIC_JSON", capabilities={}, poll_interval=300, concurrency=1,
                    request_timeout=10, rate_limit=30, jitter_seconds=0,
                    health_status="HEALTHY", jobs_seen=0,
                ))
                endpoint = f"https://{source_id}.example.test/secret-endpoint"
                company_source = upsert_company_job_source(
                    connection, company_id="analytics-company", provider="mock",
                    tenant_identifier=tenant, public_api_url=endpoint,
                    collection_strategy="UNKNOWN",
                )
                connection.execute(m.company_sources.update().where(
                    m.company_sources.c.id == company_source["id"],
                ).values(collector_source_id=source_id))
                self.sources[source_id] = {"tenant": tenant, "name": name, "endpoint": endpoint}
                self.company_sources[source_id] = company_source["id"]

            for job_id in ("job-alpha-first", "job-beta-first", "job-tied", "job-single",
                           "job-empty", "job-ambiguous", "job-route-mismatch"):
                attributes = {}
                if job_id == "job-alpha-first":
                    attributes = {"source_resolution": {
                        "selected_posting_id": "post-job-alpha-first-collector-alpha",
                        "authority": "VERIFIED_EMPLOYER",
                    }}
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="analytics-company", requisition=job_id,
                    title=f"Role {job_id}", description="Synthetic analytics role", skills=["Python"],
                    location="Remote", remote_type="REMOTE", attributes=attributes,
                ))
            for source_id in ("collector-alpha", "collector-beta"):
                source = self.sources[source_id]
                for job_id in ("job-alpha-first", "job-beta-first", "job-tied", "job-single",
                               "job-ambiguous", "job-route-mismatch"):
                    if job_id == "job-single" and source_id == "collector-beta":
                        continue
                    route_id = f"route-{job_id}-{source_id}"
                    connection.execute(m.routes.insert().values(
                        id=route_id, job_id=job_id, company_id="analytics-company",
                        provider="mock", tenant=source["tenant"], requisition=job_id,
                        url=(
                            f"https://beta.example.test/apply/{job_id}/different"
                            if job_id == "job-route-mismatch" and source_id == "collector-beta"
                            else f"https://{source['tenant']}.example.test/apply/{job_id}"
                        ),
                    ))
            # This route has the exact provider, tenant, and candidate URL for
            # job-beta-first, but it is persisted as a route for a different job.
            connection.execute(m.routes.insert().values(
                id="route-wrong-job-owner", job_id="job-alpha-first",
                company_id="analytics-company", provider="mock", tenant="beta",
                requisition="wrong-owner", url="https://beta.example.test/apply/job-beta-first",
            ))
            connection.execute(m.applications.insert().values(
                id="application-alpha-first", job_id="job-alpha-first",
                route_id="route-job-alpha-first-collector-beta", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"], state="PREPARED",
                target="REAL", fact_ids=[], trace=[], created_at="2026-05-01T12:00:00+00:00",
            ))
            connection.execute(m.applications.insert().values(
                id="application-other-profile", job_id="job-alpha-first",
                route_id="route-job-alpha-first-collector-alpha", profile_id="other-profile",
                profile_version=self.store.profile("other-profile")["version"], state="PREPARED",
                target="REAL", fact_ids=[], trace=[], created_at="2026-05-01T12:00:00+00:00",
            ))
            connection.execute(m.applications.insert().values(
                id="application-ambiguous-source", job_id="job-ambiguous",
                route_id="route-job-ambiguous-collector-alpha", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"], state="PREPARED",
                target="REAL", fact_ids=[], trace=[], created_at="2026-05-01T12:00:00+00:00",
            ))
            connection.execute(m.applications.insert().values(
                id="application-route-mismatch", job_id="job-route-mismatch",
                route_id="route-job-route-mismatch-collector-beta", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"], state="PREPARED",
                target="REAL", fact_ids=[], trace=[], created_at="2026-05-01T12:00:00+00:00",
            ))
            connection.execute(m.applications.insert().values(
                id="application-wrong-job-owner", job_id="job-beta-first",
                route_id="route-wrong-job-owner", profile_id="fixture",
                profile_version=self.store.profile("fixture")["version"], state="PREPARED",
                target="REAL", fact_ids=[], trace=[], created_at="2026-05-01T12:30:00+00:00",
            ))

        for job_id, source_id, observed_at in (
            ("job-alpha-first", "collector-alpha", "2026-05-01T08:00:00+00:00"),
            ("job-alpha-first", "collector-beta", "2026-05-01T09:00:00+00:00"),
            ("job-beta-first", "collector-alpha", "2026-05-01T08:30:00+00:00"),
            ("job-beta-first", "collector-beta", "2026-05-01T08:00:00+00:00"),
            ("job-tied", "collector-alpha", "2026-05-01T10:00:00+00:00"),
            ("job-tied", "collector-beta", "2026-05-01T10:00:00+00:00"),
            ("job-single", "collector-alpha", "2026-05-01T11:00:00+00:00"),
            ("job-ambiguous", "collector-alpha", "2026-05-01T12:00:00+00:00"),
            ("job-ambiguous", "collector-alpha-copy", "2026-05-01T12:00:00+00:00"),
            ("job-route-mismatch", "collector-beta", "2026-05-01T13:00:00+00:00"),
        ):
            self._observe(job_id, source_id, observed_at)

        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def _observe(self, job_id, source_id, observed_at):
        source = self.sources[source_id]
        company_source_id = self.company_sources[source_id]
        posting_id = f"post-{job_id}-{source_id}"
        raw = {"synthetic": True}
        normalized_raw = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        checksum = hashlib.sha256(normalized_raw.encode()).hexdigest()
        with self.store.engine.begin() as connection:
            connection.execute(m.postings.insert().values(
                id=posting_id, job_id=job_id, source=source["endpoint"],
                source_job_id=f"native-{job_id}-{source_id}", source_url=source["endpoint"],
                application_url=f"https://{source['tenant']}.example.test/apply/{job_id}",
                raw=raw, fetched_at=observed_at,
            ))
            snapshot_id = identity(posting_id, checksum)
            connection.execute(m.posting_snapshots.insert().values(
                id=snapshot_id, posting_id=posting_id, raw=raw, sha256=checksum,
                retrieved_at=observed_at,
            ))
            observation_id = record_observation(
                connection, company_source_id=company_source_id, observed_at=observed_at,
                succeeded=True, available=True, enumerated=1, accepted=1,
                completeness_sum=1.0, salary_known=0, source_endpoint=source["endpoint"],
            )
            record_candidate(connection, posting_id=posting_id,
                company_source_id=company_source_id, observation_id=observation_id,
                normalized={
                    "title": f"Role {job_id}", "description": "Synthetic analytics role",
                    "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                    "requisition": job_id,
                    "attributes": {
                        "provider": "mock", "tenant": source["tenant"],
                        "source_id": source_id, "source_endpoint": source["endpoint"],
                    },
                })

    def test_api_reports_discovery_authority_application_and_comparable_source_speed(self):
        before = self.store.count("posting_value_candidates")
        response = self.client.get("/analytics/source-attribution", params={"profile_id": "fixture"})

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        jobs = {row["job_id"]: row for row in data["jobs"]}
        first = jobs["job-alpha-first"]
        self.assertEqual(first["first_discovered"]["source"], "Alpha Board")
        self.assertEqual(first["first_discovered"]["observed_at"], "2026-05-01T08:00:00+00:00")
        self.assertFalse(first["first_discovered"]["tied"])
        self.assertEqual(first["authoritative_posting"], {
            "source": "Alpha Board", "authority": "VERIFIED_EMPLOYER",
        })
        # The saved application route is independent of the resolver-selected posting.
        self.assertEqual(first["application_source"], {
            "source": "Beta Board", "application_state": "PREPARED",
        })
        self.assertEqual(jobs["job-route-mismatch"]["application_source"], {
            "source": None, "application_state": "PREPARED",
        })
        self.assertEqual(jobs["job-beta-first"]["application_source"], {
            "source": None, "application_state": "PREPARED",
        })
        self.assertEqual(jobs["job-single"]["first_discovered"]["source"], "Alpha Board")
        self.assertIsNone(jobs["job-single"]["authoritative_posting"])
        self.assertIsNone(jobs["job-single"]["application_source"])
        self.assertIsNone(jobs["job-empty"]["first_discovered"])
        self.assertIsNone(jobs["job-empty"]["authoritative_posting"])
        self.assertIsNone(jobs["job-empty"]["application_source"])
        self.assertIsNone(jobs["job-ambiguous"]["authoritative_posting"])
        self.assertEqual(jobs["job-ambiguous"]["application_source"], {
            "source": None, "application_state": "PREPARED",
        })
        self.assertEqual(jobs["job-ambiguous"]["first_discovered"]["sources"],
                         ["Alpha Board", "Alpha Mirror"])
        self.assertIsNone(jobs["job-tied"]["first_discovered"]["source"])
        self.assertEqual(jobs["job-tied"]["first_discovered"]["sources"], ["Alpha Board", "Beta Board"])

        fastest = data["fastest_discovery"]
        self.assertEqual(fastest["compared_jobs"], 4)
        self.assertEqual(fastest["tied_jobs"], 2)
        self.assertIsNone(fastest["leader"])
        sources = {row["source"]: row for row in fastest["sources"]}
        self.assertEqual(sources["Alpha Board"]["first_discoveries"], 1)
        self.assertEqual(sources["Beta Board"]["first_discoveries"], 1)
        self.assertEqual(sources["Alpha Board"]["tied_first_discoveries"], 2)
        self.assertEqual(sources["Beta Board"]["tied_first_discoveries"], 1)
        self.assertEqual(sources["Alpha Mirror"]["tied_first_discoveries"], 1)
        self.assertEqual(data["coverage"], {
            "total_jobs": 7, "sampled_jobs": 7, "first_discovered": 6,
            "authoritative_posting": 1, "application_source": 1,
        })
        other_profile = self.client.get("/analytics/source-attribution", params={
            "profile_id": "other-profile",
        })
        self.assertEqual(other_profile.status_code, 200, other_profile.text)
        other_jobs = {row["job_id"]: row for row in other_profile.json()["jobs"]}
        self.assertEqual(other_jobs["job-alpha-first"]["application_source"], {
            "source": "Alpha Board", "application_state": "PREPARED",
        })
        self.assertIsNone(other_jobs["job-route-mismatch"]["application_source"])
        self.assertEqual(other_profile.json()["coverage"]["application_source"], 1)
        self.assertNotIn("other-profile", response.text)
        self.assertNotIn("secret-endpoint", response.text)
        self.assertNotIn("example.test/apply", response.text)
        self.assertNotIn("native-job-alpha-first", response.text)
        self.assertEqual(self.store.count("posting_value_candidates"), before)

    def test_api_requires_a_real_profile_for_application_route_scope(self):
        self.assertEqual(self.client.get("/analytics/source-attribution").status_code, 422)
        self.assertEqual(self.client.get("/analytics/source-attribution", params={
            "profile_id": "missing-profile",
        }).status_code, 404)

    def _candidate_reference(self, connection, job_id=None):
        query = (
            select(
                m.posting_value_candidates.c.posting_id,
                m.posting_value_candidates.c.posting_snapshot_id,
                m.posting_value_candidates.c.company_source_id,
                m.posting_value_candidates.c.quality_observation_id,
            )
            .select_from(m.posting_value_candidates.join(
                m.postings, m.postings.c.id == m.posting_value_candidates.c.posting_id))
        )
        if job_id is not None:
            query = query.where(m.postings.c.job_id == job_id)
        return connection.execute(query.limit(1)).mappings().one()

    def test_candidate_sample_is_bounded_with_truthful_counts(self):
        with self.store.engine.begin() as connection:
            reference = self._candidate_reference(connection, "job-alpha-first")
            extra = 50_001
            connection.execute(m.posting_value_candidates.insert(), [{
                "id": f"scale-candidate-{index:05d}",
                "posting_id": reference["posting_id"],
                "posting_snapshot_id": reference["posting_snapshot_id"],
                "company_source_id": reference["company_source_id"],
                "quality_observation_id": reference["quality_observation_id"],
                "observed_at": "2026-05-01T07:00:00+00:00",
                "normalized": {"attributes": {
                    "provider": "mock", "tenant": "alpha",
                    "source_id": "collector-alpha",
                }},
                "application_url": "https://alpha.example.test/apply/job-alpha-first",
            } for index in range(extra)])
            total_candidates = connection.execute(
                select(func.count()).select_from(m.posting_value_candidates)
            ).scalar_one()
        self.assertGreater(total_candidates, 50_000)
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement.lower())

        event.listen(self.store.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture)
        response = self.client.get("/analytics/source-attribution", params={"profile_id": "fixture"})

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["candidate_sample"], {
            "sampled": 50_000,
            "total_count": total_candidates,
            "truncated": True,
        })
        candidate_row_queries = [
            statement for statement in statements
            if "posting_value_candidates" in statement and "normalized" in statement
        ]
        self.assertTrue(candidate_row_queries)
        for statement in candidate_row_queries:
            self.assertIn("limit", statement)

    def test_fastest_discovery_sources_are_bounded_with_truthful_metadata(self):
        with self.store.engine.begin() as connection:
            sources = [{
                "id": f"extra-source-{index:03d}", "provider": "mock",
                "tenant": f"extra-{index:03d}", "name": f"Extra Board {index:03d}",
                "enabled": True, "strategy": "PUBLIC_JSON", "capabilities": {},
                "poll_interval": 300, "concurrency": 1, "request_timeout": 10,
                "rate_limit": 30, "jitter_seconds": 0, "health_status": "HEALTHY",
                "jobs_seen": 0,
            } for index in range(100)]
            connection.execute(m.job_sources.insert(), sources)
            reference = self._candidate_reference(connection, "job-alpha-first")
            connection.execute(m.posting_value_candidates.insert(), [{
                "id": f"extra-candidate-{index:03d}",
                "posting_id": reference["posting_id"],
                "posting_snapshot_id": reference["posting_snapshot_id"],
                "company_source_id": reference["company_source_id"],
                "quality_observation_id": reference["quality_observation_id"],
                "observed_at": "2026-05-01T09:00:00+00:00",
                "normalized": {"attributes": {
                    "provider": "mock", "tenant": f"extra-{index:03d}",
                    "source_id": f"extra-source-{index:03d}",
                }},
                "application_url": "https://extra.example.test/apply",
            } for index in range(100)])
        response = self.client.get("/analytics/source-attribution", params={"profile_id": "fixture"})

        self.assertEqual(response.status_code, 200, response.text)
        fastest = response.json()["fastest_discovery"]
        self.assertEqual(len(fastest["sources"]), 100)
        self.assertEqual(fastest["sources_total_count"], 103)
        self.assertTrue(fastest["sources_truncated"])
        ordering = [
            (-row["first_discoveries"], -row["observed_jobs"], row["source"].casefold())
            for row in fastest["sources"]
        ]
        self.assertEqual(ordering, sorted(ordering))

    def test_job_tied_source_lists_are_bounded_with_truthful_metadata(self):
        with self.store.engine.begin() as connection:
            sources = [{
                "id": f"tied-source-{index:03d}", "provider": "mock",
                "tenant": f"tied-{index:03d}", "name": f"Tied Board {index:03d}",
                "enabled": True, "strategy": "PUBLIC_JSON", "capabilities": {},
                "poll_interval": 300, "concurrency": 1, "request_timeout": 10,
                "rate_limit": 30, "jitter_seconds": 0, "health_status": "HEALTHY",
                "jobs_seen": 0,
            } for index in range(25)]
            connection.execute(m.job_sources.insert(), sources)
            reference = self._candidate_reference(connection, "job-tied")
            connection.execute(m.posting_value_candidates.insert(), [{
                "id": f"tied-candidate-{index:03d}",
                "posting_id": reference["posting_id"],
                "posting_snapshot_id": reference["posting_snapshot_id"],
                "company_source_id": reference["company_source_id"],
                "quality_observation_id": reference["quality_observation_id"],
                "observed_at": "2026-05-01T10:00:00+00:00",
                "normalized": {"attributes": {
                    "provider": "mock", "tenant": f"tied-{index:03d}",
                    "source_id": f"tied-source-{index:03d}",
                }},
                "application_url": "https://tied.example.test/apply",
            } for index in range(25)])
        response = self.client.get("/analytics/source-attribution", params={"profile_id": "fixture"})

        self.assertEqual(response.status_code, 200, response.text)
        job = next(row for row in response.json()["jobs"] if row["job_id"] == "job-tied")
        first = job["first_discovered"]
        self.assertIsNone(first["source"])
        self.assertTrue(first["tied"])
        self.assertEqual(len(first["sources"]), 20)
        self.assertEqual(first["sources"], sorted(first["sources"]))
        self.assertEqual(first["sources_total_count"], 27)
        self.assertTrue(first["sources_truncated"])


if __name__ == "__main__":
    unittest.main()
