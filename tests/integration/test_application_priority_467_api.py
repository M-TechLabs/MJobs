"""Offline /jobs API coverage for closure-aware application-priority sorting."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store


class ApplicationPriorityJobsAPITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-priority-467-api-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'priority.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile({
            "id": "fixture", "name": "Synthetic User", "email": "user@example.test",
            "answers": [], "facts": [],
        })
        self.now = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)
        self._seed_jobs()
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _seed_jobs(self):
        closed_attrs = {
            "reported_posted_at": (self.now - timedelta(days=2)).isoformat(),
            "first_seen_at": (self.now - timedelta(minutes=1)).isoformat(),
            "status": "CLOSED",
            "lifecycle": {
                "authority": "VERIFIED_EMPLOYER",
                "observed_at": (self.now - timedelta(days=1)).isoformat(),
                "evidence": {"kind": "STRUCTURED_STATUS", "source": "synthetic_verified_employer"},
            },
            "aggregator_observation": {
                "status": "POSSIBLY_ACTIVE", "observed_at": self.now.isoformat(),
                "source": "synthetic_aggregator",
            },
        }
        open_attrs = {
            "reported_posted_at": (self.now - timedelta(days=2)).isoformat(),
            "status": "ACTIVE",
            "lifecycle": {
                "authority": "DIRECT_EMPLOYER",
                "observed_at": (self.now - timedelta(minutes=5)).isoformat(),
                "evidence": {"kind": "STRUCTURED_STATUS", "source": "synthetic_direct_employer"},
            },
        }
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), [
                {"id": "company-closed", "name": "Synthetic Closed Co", "domain": "closed.example"},
                {"id": "company-open", "name": "Synthetic Open Co", "domain": "open.example"},
            ])
            for job_id, company_id, attrs, score in (
                ("closed-higher", "company-closed", closed_attrs, 99.0),
                ("open-lower", "company-open", open_attrs, 50.0),
            ):
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id=company_id, requisition=f"req-{job_id}",
                    title="Systems Engineer", description="Synthetic test posting",
                    skills=["systems"], location="Remote", remote_type="REMOTE", attributes=attrs,
                ))
                connection.execute(m.matches.insert().values(
                    id=f"match-{job_id}", job_id=job_id, profile_id="fixture",
                    profile_version=self.store.profile("fixture")["version"], score=score,
                    missing=[], components={"fit_factors": []},
                ))
                connection.execute(m.routes.insert().values(
                    id=f"route-{job_id}", job_id=job_id, company_id=company_id,
                    provider="SYNTHETIC", tenant="fixture", requisition=f"req-{job_id}",
                    url=f"https://apply.example.test/{job_id}",
                ))
                connection.execute(m.postings.insert().values(
                    id=f"posting-{job_id}", job_id=job_id, source="synthetic_aggregator",
                    source_job_id=f"posting-{job_id}", source_url=f"https://source.example.test/{job_id}",
                    application_url=f"https://apply.example.test/{job_id}", raw={},
                    fetched_at=(self.now - timedelta(minutes=1)).isoformat(),
                ))

    def test_jobs_application_priority_no_saved_search_closure_precedes_score_and_limit(self):
        params = {"profile_id": "fixture", "sort": "application_priority", "limit": 10}
        full = self.client.get("/jobs", params=params)
        self.assertEqual(full.status_code, 200, full.text)
        body = full.json()
        self.assertEqual([row["id"] for row in body["jobs"]], ["open-lower", "closed-higher"])
        closed, active = body["jobs"][1], body["jobs"][0]
        self.assertGreater(closed["match_score"], active["match_score"])
        self.assertGreater(closed["application_priority_score"], active["application_priority_score"])
        self.assertEqual(closed["attributes"]["status"], "CLOSED")
        self.assertEqual(closed["attributes"]["lifecycle"]["authority"], "VERIFIED_EMPLOYER")
        self.assertEqual(closed["attributes"]["aggregator_observation"]["status"], "POSSIBLY_ACTIVE")
        self.assertTrue(closed["application_priority_closed"])
        self.assertIn("Authoritative CLOSED", closed["application_priority_lifecycle_evidence"])

        limited = self.client.get("/jobs", params={**params, "limit": 1})
        self.assertEqual(limited.status_code, 200, limited.text)
        self.assertEqual([row["id"] for row in limited.json()["jobs"]], ["open-lower"])
        self.assertNotIn("search_profile_id", params)

        with self.store.engine.connect() as connection:
            persisted = connection.execute(select(m.jobs).where(m.jobs.c.id == "closed-higher")).mappings().one()
        self.assertEqual(persisted["attributes"]["status"], "CLOSED")
        self.assertEqual(persisted["attributes"]["lifecycle"]["authority"], "VERIFIED_EMPLOYER")


if __name__ == "__main__":
    unittest.main()
