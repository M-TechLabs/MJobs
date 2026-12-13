"""Mounted SQLite acceptance for persisted posting freshness and lifecycle precedence."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store


class JobFreshnessRanking467Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-freshness-467-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'freshness.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile({
            "id": "freshness-profile", "name": "Synthetic User",
            "email": "user@example.test", "answers": [], "facts": [],
        })
        self.now = datetime.now(timezone.utc)
        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            redis_url="redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        )
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self._seed()

    def _seed(self):
        profile_version = self.store.profile("freshness-profile")["version"]
        cases = (
            ("employer-closed", "CLOSED", "VERIFIED_EMPLOYER", 99.0,
             self.now - timedelta(days=10), self.now - timedelta(days=2),
             self.now - timedelta(days=1)),
            ("employer-open", "ACTIVE", "DIRECT_EMPLOYER", 50.0,
             self.now - timedelta(days=1), None, self.now - timedelta(days=30)),
            ("date-unknown", "ACTIVE", "DIRECT_EMPLOYER", 70.0,
             None, None, None),
            ("future-date", "ACTIVE", "DIRECT_EMPLOYER", 60.0,
             self.now + timedelta(days=1), None, None),
            ("updated-only", "ACTIVE", "DIRECT_EMPLOYER", 70.0,
             None, self.now - timedelta(days=2), None),
        )
        with self.store.engine.begin() as connection:
            for job_id, status, authority, score, posted_at, updated_at, first_seen in cases:
                attributes = {
                    "status": status,
                    "lifecycle": {"authority": authority,
                                  "observed_at": (self.now - timedelta(days=1)).isoformat()},
                    "reported_posted_at": posted_at.isoformat() if posted_at else None,
                    "updated_at": updated_at.isoformat() if updated_at else None,
                    "first_seen_at": first_seen.isoformat() if first_seen else None,
                }
                if job_id == "date-unknown":
                    # Syntactically valid ISO at the datetime year boundary,
                    # but its offset cannot be converted into representable UTC.
                    attributes["reported_posted_at"] = "0001-01-01T00:00:00+23:59"
                    attributes["updated_at"] = "2026-12-13T00:00:00"
                elif job_id == "employer-open":
                    attributes["updated_at"] = "2026-12-12T12:00:00-05:00"
                if job_id == "employer-closed":
                    attributes["aggregator_observation"] = {
                        "status": "POSSIBLY_ACTIVE",
                        "observed_at": (self.now - timedelta(minutes=2)).isoformat(),
                        "source": "SYNTHETIC_AGGREGATOR",
                    }
                connection.execute(m.companies.insert().values(
                    id=f"company-{job_id}", name=f"Synthetic {job_id}", domain="example.test",
                ))
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id=f"company-{job_id}", requisition=f"req-{job_id}",
                    title=f"Synthetic {job_id}", description="Synthetic fixture posting",
                    skills=["systems"], location="Remote", remote_type="REMOTE",
                    attributes=attributes,
                ))
                connection.execute(m.matches.insert().values(
                    id=f"match-{job_id}", job_id=job_id, profile_id="freshness-profile",
                    profile_version=profile_version, score=score, missing=[], components={},
                ))
                connection.execute(m.routes.insert().values(
                    id=f"route-{job_id}", job_id=job_id, company_id=f"company-{job_id}",
                    provider="SYNTHETIC", tenant="fixture", requisition=f"req-{job_id}",
                    url=f"https://apply.example.test/{job_id}",
                ))
                if job_id == "employer-closed":
                    postings = (
                        ("VERIFIED_EMPLOYER", self.now - timedelta(days=2)),
                        ("SYNTHETIC_AGGREGATOR", self.now - timedelta(minutes=2)),
                    )
                elif job_id == "employer-open":
                    postings = (("VERIFIED_EMPLOYER", self.now - timedelta(days=1)),)
                else:
                    postings = ()
                for source, fetched_at in postings:
                    connection.execute(m.postings.insert().values(
                        id=f"posting-{job_id}-{source}", job_id=job_id, source=source,
                        source_job_id=f"{source}-{job_id}",
                        source_url=f"https://source.example.test/{source}/{job_id}",
                        application_url=f"https://apply.example.test/{job_id}", raw={},
                        fetched_at=fetched_at.isoformat(),
                    ))

    def test_persisted_first_party_freshness_reasons_unknown_dates_and_reopen(self):
        params = {"profile_id": "freshness-profile", "sort": "application_priority", "limit": 10}
        response = self.client.get("/jobs", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["jobs"]}

        # The authoritative employer CLOSED state remains controlling even though
        # a persisted aggregator copy was fetched more recently and claims active.
        closed = rows["employer-closed"]
        self.assertTrue(closed["application_priority_closed"])
        self.assertEqual(closed["attributes"]["status"], "CLOSED")
        self.assertEqual(closed["posting_dates"], {
            "posted_at": (self.now - timedelta(days=10)).isoformat(),
            "updated_at": (self.now - timedelta(days=2)).isoformat(),
            "first_seen_at": (self.now - timedelta(days=1)).isoformat(),
        })
        self.assertEqual(closed["reported_posted_at"], closed["posting_dates"]["posted_at"])
        self.assertEqual(rows["employer-open"]["posting_dates"]["updated_at"],
                         "2026-12-12T17:00:00+00:00")
        self.assertEqual(set(closed["posting_sources"]), {"VERIFIED_EMPLOYER", "SYNTHETIC_AGGREGATOR"})
        self.assertLess(
            [row["id"] for row in response.json()["jobs"]].index("employer-open"),
            [row["id"] for row in response.json()["jobs"]].index("employer-closed"),
        )

        detail = self.client.get(
            "/profiles/freshness-profile/jobs/employer-closed/application-priority",
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        factors = {factor["key"]: factor for factor in detail.json()["factors"]}
        self.assertEqual(factors["posting_age"]["status"], "KNOWN")
        self.assertIn("10.0 days old", factors["posting_age"]["explanation"])
        self.assertEqual(factors["source_freshness"]["status"], "KNOWN")
        self.assertIn("0.0 hours ago", factors["source_freshness"]["explanation"])
        self.assertEqual(detail.json()["posting_dates"], closed["posting_dates"])

        # Persisted application routes alone do not claim direct-employer
        # availability; only structured attributable evidence can score it.
        self.assertEqual(factors["direct_employer_availability"]["status"], "UNKNOWN")
        self.assertEqual(factors["update_age"]["status"], "KNOWN")

        open_detail = self.client.get(
            "/profiles/freshness-profile/jobs/employer-open/application-priority",
        )
        self.assertEqual(open_detail.status_code, 200, open_detail.text)
        open_factors = {factor["key"]: factor for factor in open_detail.json()["factors"]}
        self.assertEqual(open_factors["update_age"]["status"], "KNOWN")
        self.assertIn("source-reported update date", open_factors["update_age"]["explanation"])

        updated_only = self.client.get(
            "/profiles/freshness-profile/jobs/updated-only/application-priority",
        )
        self.assertEqual(updated_only.status_code, 200, updated_only.text)
        updated_only_factors = {factor["key"]: factor for factor in updated_only.json()["factors"]}
        self.assertEqual(updated_only_factors["posting_age"]["status"], "UNKNOWN")
        self.assertEqual(updated_only_factors["update_age"]["status"], "KNOWN")
        self.assertEqual(updated_only_factors["update_age"]["score"], 80)

        unknown = self.client.get(
            "/profiles/freshness-profile/jobs/date-unknown/application-priority",
        )
        self.assertEqual(unknown.status_code, 200, unknown.text)
        unknown_factors = {factor["key"]: factor for factor in unknown.json()["factors"]}
        self.assertEqual(unknown.json()["posting_dates"], {
            "posted_at": None, "updated_at": None, "first_seen_at": None,
        })
        self.assertEqual(unknown_factors["posting_age"]["status"], "UNKNOWN")
        self.assertEqual(unknown_factors["source_freshness"]["status"], "UNKNOWN")
        self.assertEqual(unknown_factors["posting_age"]["contribution"], None)

        future = self.client.get(
            "/profiles/freshness-profile/jobs/future-date/application-priority",
        )
        self.assertEqual(future.status_code, 200, future.text)
        self.assertEqual(future.json()["posting_dates"]["posted_at"],
                         (self.now + timedelta(days=1)).isoformat())
        future_factors = {factor["key"]: factor for factor in future.json()["factors"]}
        # A factual future source date remains visible but cannot score as age.
        self.assertEqual(future_factors["posting_age"]["status"], "UNKNOWN")

        # A first-party lifecycle re-open must be persisted and reflected by the
        # next mounted ranking request, without deleting aggregator provenance.
        with self.store.engine.begin() as connection:
            job = connection.execute(select(m.jobs).where(m.jobs.c.id == "employer-closed")).mappings().one()
            attributes = dict(job["attributes"])
            attributes["status"] = "ACTIVE"
            connection.execute(m.jobs.update().where(m.jobs.c.id == "employer-closed").values(
                attributes=attributes,
            ))
        reopened = self.client.get("/jobs", params=params)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        reopened_rows = {row["id"]: row for row in reopened.json()["jobs"]}
        self.assertFalse(reopened_rows["employer-closed"]["application_priority_closed"])
        self.assertEqual(reopened_rows["employer-closed"]["attributes"]["status"], "ACTIVE")
        self.assertEqual(set(reopened_rows["employer-closed"]["posting_sources"]),
                         {"VERIFIED_EMPLOYER", "SYNTHETIC_AGGREGATOR"})
        self.assertEqual(reopened_rows["employer-closed"]["application_priority_lifecycle_evidence"],
                         "Authoritative ACTIVE lifecycle status (VERIFIED_EMPLOYER)")


if __name__ == "__main__":
    unittest.main()
