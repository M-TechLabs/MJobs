"""Advisor company reports summarize profile owned, user reported milestones."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.tracking.applications import set_application_pipeline_status
from tests.integration.test_spine import PROFILE


class AdvisorCompanyReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-advisor-company-report-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'report.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Profile",
                                 "email": "other@example.invalid"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job_id = self.store.jobs("fixture")[0]["id"]
        self.application_id = prepare(self.store, self.job_id, "fixture", self.root)
        self.company = self.store.applications("fixture")[0]["company"]
        self.client = TestClient(create_app(self.store, "http://127.0.0.1:1", self.root,
                                            operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_report_groups_real_milestones_by_company_and_deduplicates_status_churn(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "advisor-second-company", "name": "Second Fixture Company",
                "domain": "second.fixture.invalid",
            })
            upsert(connection, m.jobs, {
                "id": "advisor-second-job", "company_id": "advisor-second-company",
                "requisition": "advisor-second-role", "title": "Second Fixture Role",
                "description": "Synthetic advisor report test job.", "skills": [],
                "location": "Remote", "remote_type": "REMOTE", "attributes": {},
            })
            upsert(connection, m.routes, {
                "id": "advisor-second-route", "job_id": "advisor-second-job",
                "company_id": "advisor-second-company", "provider": "fixture",
                "tenant": "advisor-second", "requisition": "advisor-second-role",
                "url": "https://second.fixture.invalid/jobs/role",
            })
            upsert(connection, m.applications, {
                "id": "advisor-second-application", "job_id": "advisor-second-job",
                "route_id": "advisor-second-route", "profile_id": "fixture",
                "profile_version": self.store.profile("fixture")["version"],
                "state": "PREPARED", "target": "LOCAL", "fact_ids": [], "trace": {},
                "document_version": 1, "confirmation": None,
                "created_at": "2026-01-02T12:00:00Z", "submitted_at": None,
            })
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id).values(
                    created_at="2026-01-02T12:00:00Z"))

        events = [
            ("APPLIED", "2026-01-03T10:00:00Z", "reported-applied"),
            ("INTERVIEW", "2026-01-04T10:00:00Z", "reported-interview-1"),
            ("INTERVIEW", "2026-01-05T10:00:00Z", "reported-interview-2"),
            ("OFFER", "2026-01-10T10:00:00Z", "reported-offer"),
        ]
        for status, timestamp, request_id in events:
            with patch("services.tracking.applications.now", return_value=timestamp):
                set_application_pipeline_status(
                    self.store, "fixture", self.application_id, status, request_id)

        response = self.client.get(
            "/profiles/fixture/advisor/company-report",
            params={"start_date": "2026-01-01", "end_date": "2026-01-07"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "window": {"start_date": "2026-01-01", "end_date": "2026-01-07"},
            "evidence_basis": {
                "applications_created": "PERSISTED_APPLICATION_RECORDS",
                "milestones": "USER_REPORTED_APPLICATION_PIPELINE_STATUS",
            },
            "companies": [{
                "company_id": self.store.jobs("fixture")[0]["company_id"],
                "company": self.company,
                "applications_created": 1,
                "milestone_application_count": 1,
                "milestones": {"APPLIED": 1, "INTERVIEW": 1},
            }, {
                "company_id": "advisor-second-company",
                "company": "Second Fixture Company",
                "applications_created": 1,
                "milestone_application_count": 0,
                "milestones": {},
            }],
        })

    def test_report_requires_an_ordered_date_window_and_stays_profile_scoped(self):
        reversed_window = self.client.get(
            "/profiles/fixture/advisor/company-report",
            params={"start_date": "2026-01-08", "end_date": "2026-01-07"},
        )
        self.assertEqual(reversed_window.status_code, 422)

        other_profile = self.client.get(
            "/profiles/other/advisor/company-report",
            params={"start_date": "2026-01-01", "end_date": "2026-01-31"},
        )
        self.assertEqual(other_profile.status_code, 200, other_profile.text)
        self.assertEqual(other_profile.json()["companies"], [])

    def test_reopened_report_keeps_same_company_milestones_scoped_after_profile_revision(self):
        other_application_id = prepare(self.store, self.job_id, "other", self.root)
        company_id = self.store.jobs("fixture")[0]["company_id"]
        previous_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id.in_([self.application_id, other_application_id])
            ).values(created_at="2026-01-02T12:00:00Z"))

        with patch("services.tracking.applications.now", return_value="2026-01-03T10:00:00Z"):
            set_application_pipeline_status(
                self.store, "fixture", self.application_id, "INTERVIEW", "first-interview")
            set_application_pipeline_status(
                self.store, "fixture", self.application_id, "INTERVIEW", "repeated-interview")
            set_application_pipeline_status(
                self.store, "other", other_application_id, "OFFER", "other-offer")

        self.store.save_profile({**PROFILE, "name": "Revised Fixture Profile"},
                                expected_version=previous_version)
        self.assertNotEqual(self.store.profile("fixture")["version"], previous_version)
        self.client.close()
        self.store.engine.dispose()

        reopened = Store(f"sqlite:///{(self.root / 'report.db').as_posix()}")
        try:
            with TestClient(create_app(reopened, "http://127.0.0.1:1", self.root,
                                       operation_mode="FIXTURE")) as client:
                for profile_id, milestone in (("fixture", "INTERVIEW"), ("other", "OFFER")):
                    with self.subTest(profile=profile_id):
                        response = client.get(
                            f"/profiles/{profile_id}/advisor/company-report",
                            params={"start_date": "2026-01-01", "end_date": "2026-01-07"},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()["companies"], [{
                            "company_id": company_id,
                            "company": self.company,
                            "applications_created": 1,
                            "milestone_application_count": 1,
                            "milestones": {milestone: 1},
                        }])
        finally:
            reopened.engine.dispose()


if __name__ == "__main__":
    unittest.main()
