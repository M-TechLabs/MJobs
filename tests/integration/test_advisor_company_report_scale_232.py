"""MJ-REQ-231 scale: advisor report must read applications in bounded batches."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_spine import PROFILE


class AdvisorCompanyReportScale232Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-advisor-report-scale-232-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'advisor-scale.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.profile = self.store.profile("fixture")
        self._seed()
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE"))
        self.addCleanup(self.client.close)

    def _seed(self):
        timestamp = "2026-01-02T12:00:00Z"
        companies = [
            {"id": "advisor-company-a", "name": "Advisor Company A",
             "domain": "advisor-a.example.invalid"},
            {"id": "advisor-company-b", "name": "Advisor Company B",
             "domain": "advisor-b.example.invalid"},
        ]
        jobs, routes, applications = [], [], []
        for index in range(700):
            company = companies[0] if index < 350 else companies[1]
            job_id = f"advisor-job-{index:04d}"
            route_id = f"advisor-route-{index:04d}"
            jobs.append({
                "id": job_id,
                "company_id": company["id"],
                "requisition": f"advisor-req-{index:04d}",
                "title": f"Advisor Role {index:04d}",
                "description": "Synthetic advisor scale fixture.",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            routes.append({
                "id": route_id,
                "job_id": job_id,
                "company_id": company["id"],
                "provider": "fixture",
                "tenant": f"advisor-tenant-{index:04d}",
                "requisition": f"advisor-req-{index:04d}",
                "url": f"https://advisor.example.invalid/apply/{index:04d}",
            })
            applications.append({
                "id": f"advisor-app-{index:04d}",
                "job_id": job_id,
                "route_id": route_id,
                "profile_id": "fixture",
                "profile_version": self.profile["version"],
                "state": "PREPARED",
                "target": "MOCK",
                "fact_ids": [],
                "trace": {},
                "document_version": 1,
                "confirmation": None,
                "created_at": timestamp,
                "submitted_at": None,
            })
        audit = [
            {
                "id": "advisor-event-applied-a",
                "entity_id": identity(
                    "application-tracking", "fixture", "advisor-app-0000"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {
                    "status": "APPLIED", "attribution": "USER_REPORTED",
                    "sequence": 1,
                },
                "timestamp": "2026-01-03T10:00:00Z",
            },
            {
                "id": "advisor-event-interview-a-1",
                "entity_id": identity(
                    "application-tracking", "fixture", "advisor-app-0000"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {
                    "status": "INTERVIEW", "attribution": "USER_REPORTED",
                    "sequence": 2,
                },
                "timestamp": "2026-01-04T10:00:00Z",
            },
            {
                "id": "advisor-event-interview-a-2",
                "entity_id": identity(
                    "application-tracking", "fixture", "advisor-app-0000"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {
                    "status": "INTERVIEW", "attribution": "USER_REPORTED",
                    "sequence": 3,
                },
                "timestamp": "2026-01-05T10:00:00Z",
            },
            {
                "id": "advisor-event-offer-b",
                "entity_id": identity(
                    "application-tracking", "fixture", "advisor-app-0650"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {
                    "status": "OFFER", "attribution": "USER_REPORTED",
                    "sequence": 1,
                },
                "timestamp": "2026-01-06T10:00:00Z",
            },
            {
                "id": "advisor-event-outside-window",
                "entity_id": identity(
                    "application-tracking", "fixture", "advisor-app-0001"),
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {
                    "status": "APPLIED", "attribution": "USER_REPORTED",
                    "sequence": 1,
                },
                "timestamp": "2025-12-31T10:00:00Z",
            },
        ]
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert(), companies)
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.routes.insert(), routes)
            connection.execute(m.applications.insert(), applications)
            connection.execute(m.audit.insert(), audit)

    def test_report_batches_application_reads_and_preserves_exact_counts(self):
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            if "from applications" in statement.lower():
                statements.append(statement.lower())

        event.listen(self.store.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture)
        response = self.client.get(
            "/profiles/fixture/advisor/company-report",
            params={"start_date": "2026-01-01", "end_date": "2026-01-31"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["companies"], [
            {
                "company_id": "advisor-company-a",
                "company": "Advisor Company A",
                "applications_created": 350,
                "milestone_application_count": 1,
                "milestones": {"APPLIED": 1, "INTERVIEW": 1},
            },
            {
                "company_id": "advisor-company-b",
                "company": "Advisor Company B",
                "applications_created": 350,
                "milestone_application_count": 1,
                "milestones": {"OFFER": 1},
            },
        ])
        self.assertGreaterEqual(len(statements), 2)
        for statement in statements:
            self.assertIn("limit", statement)


if __name__ == "__main__":
    unittest.main()
