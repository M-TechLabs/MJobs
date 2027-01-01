"""Profile-scoped Dashboard Metrics API acceptance tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event, insert, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.applications.user_confirmation import record_user_confirmation
from services.company_discovery.sources import upsert_company_job_source
from services.tracking.applications import set_application_pipeline_status
from services.audit_history import record_company_discovered
from tests.integration.test_spine import PROFILE


class DashboardMetricsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-dashboard-metrics-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'dashboard.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({**PROFILE, "id": "metrics-profile"})
        self.store.save_profile({**PROFILE, "id": "other-profile", "email": "other@example.test"})
        self.profile_version = self.store.profile("metrics-profile")["version"]
        self.other_profile_version = self.store.profile("other-profile")["version"]
        self.today = datetime.now(timezone.utc).date()
        self.today_timestamp = datetime.now(timezone.utc).isoformat()
        self._seed_catalogue()
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         operation_mode="FIXTURE")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _seed_catalogue(self):
        companies = [
            {"id": "metrics-company", "name": "Metrics Company", "domain": "metrics.example"},
            {"id": "second-company", "name": "Second Company", "domain": "second.example"},
        ]
        yesterday = (self.today - timedelta(days=1)).isoformat() + "T12:00:00+00:00"
        jobs = [
            {"id": "job-strong", "company_id": "metrics-company", "requisition": "strong",
             "title": "Systems Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": self.today_timestamp}},
            {"id": "job-other", "company_id": "metrics-company", "requisition": "other",
             "title": "Platform Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": yesterday}},
            {"id": "job-prepared", "company_id": "second-company", "requisition": "prepared",
             "title": "Support Engineer", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": yesterday}},
            {"id": "job-external", "company_id": "second-company", "requisition": "external",
             "title": "External Application", "description": "Synthetic job", "skills": [],
             "location": "Remote", "remote_type": "REMOTE",
             "attributes": {"first_seen_at": self.today_timestamp}},
        ]
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.companies), companies)
            connection.execute(insert(m.jobs), jobs)
            connection.execute(insert(m.postings), [
                {"id": "posting-strong-a", "job_id": "job-strong", "source": "feed-a",
                 "source_job_id": "strong-a", "source_url": "https://example.test/a",
                 "application_url": "https://example.test/apply/a", "raw": {},
                 "fetched_at": self.today_timestamp},
                {"id": "posting-strong-b", "job_id": "job-strong", "source": "feed-b",
                 "source_job_id": "strong-b", "source_url": "https://example.test/b",
                 "application_url": "https://example.test/apply/b", "raw": {},
                 "fetched_at": self.today_timestamp},
                {"id": "posting-other", "job_id": "job-other", "source": "feed-a",
                 "source_job_id": "other", "source_url": "https://example.test/c",
                 "application_url": "https://example.test/apply/c", "raw": {},
                 "fetched_at": yesterday},
                {"id": "posting-prepared", "job_id": "job-prepared", "source": "feed-a",
                 "source_job_id": "prepared", "source_url": "https://example.test/d",
                 "application_url": "https://example.test/apply/d", "raw": {},
                 "fetched_at": yesterday},
            ])
            connection.execute(insert(m.matches), [
                {"id": "match-current-strong", "job_id": "job-strong",
                 "profile_id": "metrics-profile", "profile_version": self.profile_version,
                 "score": 75, "missing": [], "components": {}},
                {"id": "match-current-possible", "job_id": "job-other",
                 "profile_id": "metrics-profile", "profile_version": self.profile_version,
                 "score": 74, "missing": [], "components": {}},
                {"id": "match-stale-strong", "job_id": "job-prepared",
                 "profile_id": "metrics-profile", "profile_version": "old-version",
                 "score": 99, "missing": [], "components": {}},
                {"id": "match-other-profile", "job_id": "job-other",
                 "profile_id": "other-profile", "profile_version": self.other_profile_version,
                 "score": 99, "missing": [], "components": {}},
            ])
            record_company_discovered(connection, "metrics-profile", "metrics-company")
            record_company_discovered(connection, "other-profile", "metrics-company")

        upsert_company_job_source(
            self.store, company_id="metrics-company", provider="greenhouse",
            tenant_identifier="metrics", career_url="https://metrics.example/careers",
            discovered_automatically=False,
        )
        upsert_company_job_source(
            self.store, company_id="second-company", provider="lever",
            tenant_identifier="second", career_url="https://second.example/jobs",
            discovered_automatically=True,
        )

        self._create_application("application-review", "job-strong", "metrics-profile",
                                 "REVIEW_REQUIRED")
        self._create_application("application-confirmed", "job-other", "metrics-profile",
                                 "CONFIRMED", submitted_at=self.today_timestamp)
        self._create_application("application-prepared", "job-prepared", "metrics-profile",
                                 "PREPARED")
        self._create_application("application-external", "job-external", "metrics-profile",
                                 "EXTERNALLY_APPLIED")
        self._create_application("application-other-profile", "job-strong", "other-profile",
                                 "REVIEW_REQUIRED")
        set_application_pipeline_status(
            self.store, "metrics-profile", "application-review", "INTERVIEW", "review-status")
        set_application_pipeline_status(
            self.store, "metrics-profile", "application-confirmed", "OFFER", "offer-status")
        set_application_pipeline_status(
            self.store, "metrics-profile", "application-prepared", "APPLIED", "reported-applied")
        set_application_pipeline_status(
            self.store, "other-profile", "application-other-profile", "OFFER", "other-offer")

    def _create_application(self, application_id, job_id, profile_id, state, *, submitted_at=None):
        company_id = "second-company" if job_id in {"job-prepared", "job-external"} else "metrics-company"
        route_id = f"route-{application_id}"
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.routes).values(
                id=route_id, job_id=job_id, company_id=company_id,
                provider="greenhouse", tenant="metrics", requisition=application_id,
                url=f"https://example.test/apply/{application_id}",
            ))
            connection.execute(insert(m.applications).values(
                id=application_id, job_id=job_id, route_id=route_id,
                profile_id=profile_id,
                profile_version=self.store.profile(profile_id)["version"],
                state=state, target="MOCK", fact_ids=[], trace=[],
                document_version=1, confirmation={"receipt": "fixture-receipt"}
                if state == "CONFIRMED" else None,
                created_at=self.today_timestamp, submitted_at=submitted_at,
            ))

    def test_dashboard_metrics_use_durable_evidence_and_current_profile_version(self):
        response = self.client.get("/profiles/metrics-profile/dashboard/metrics")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["profile_id"], "metrics-profile")
        self.assertEqual(body["as_of_date_utc"], self.today.isoformat())
        self.assertEqual(body["metrics"], {
            "jobs_discovered_today": 1,
            "unique_jobs": 4,
            "duplicates_merged": 1,
            "new_companies": 1,
            "direct_company_sources_added": 1,
            "strong_matches": 1,
            "applications_prepared": 3,
            "applications_submitted": 1,
            "confirmations_reported_by_you": 0,
            "manual_reviews": 1,
            "interviews": 1,
            "offers": 1,
        })

    def test_dashboard_metrics_remain_profile_scoped_and_missing_profile_is_not_found(self):
        other = self.client.get("/profiles/other-profile/dashboard/metrics")
        missing = self.client.get("/profiles/missing-profile/dashboard/metrics")

        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(other.json()["metrics"]["strong_matches"], 1)
        self.assertEqual(other.json()["metrics"]["applications_prepared"], 1)
        self.assertEqual(other.json()["metrics"]["manual_reviews"], 1)
        self.assertEqual(other.json()["metrics"]["offers"], 1)
        self.assertEqual(missing.status_code, 404, missing.text)

    def test_refetching_an_old_posting_does_not_count_as_discovered_today(self):
        before = self.client.get("/profiles/metrics-profile/dashboard/metrics")
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(before.json()["metrics"]["jobs_discovered_today"], 1)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.postings).where(
                m.postings.c.id == "posting-other"
            ).values(fetched_at=self.today_timestamp))

        after = self.client.get("/profiles/metrics-profile/dashboard/metrics")
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json()["metrics"]["jobs_discovered_today"], 1)

    def test_dashboard_metrics_batch_deep_application_history_reads(self):
        batch_count = 600
        applications, routes, audit = [], [], []
        for index in range(batch_count):
            application_id = f"metrics-batch-app-{index:03d}"
            route_id = f"metrics-batch-route-{index:03d}"
            state = (
                "REVIEW_REQUIRED" if index < 10
                else "CONFIRMED" if index == 10
                else "PREPARED"
            )
            routes.append({
                "id": route_id, "job_id": "job-strong", "company_id": "metrics-company",
                "provider": "greenhouse", "tenant": "metrics",
                "requisition": application_id, "url": f"https://example.test/apply/{application_id}",
            })
            applications.append({
                "id": application_id, "job_id": "job-strong", "route_id": route_id,
                "profile_id": "metrics-profile", "profile_version": self.profile_version,
                "state": state, "target": "MOCK", "fact_ids": [], "trace": [],
                "document_version": 1, "confirmation": None,
                "created_at": self.today_timestamp, "submitted_at": None,
            })
            if index < 5:
                status = "INTERVIEW"
            elif index < 8:
                status = "OFFER"
            elif index < 10:
                status = "APPLIED"
            else:
                status = None
            if status is not None:
                audit.append({
                    "id": f"metrics-batch-status-{index:03d}",
                    "entity_id": identity("application-tracking", "metrics-profile", application_id),
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": status, "attribution": "USER_REPORTED", "sequence": 1},
                    "timestamp": self.today_timestamp,
                })
        audit.append({
            "id": "metrics-batch-external-011",
            "entity_id": identity("application-tracking", "metrics-profile", "metrics-batch-app-011"),
            "action": "EXTERNAL_APPLICATION_REPORTED",
            "payload": {"source": "MANUAL"},
            "timestamp": self.today_timestamp,
        })
        with self.store.engine.begin() as connection:
            connection.execute(insert(m.routes), routes)
            connection.execute(insert(m.applications), applications)
            connection.execute(insert(m.audit), audit)
        record_user_confirmation(
            self.store, "metrics-profile", "metrics-batch-app-010",
            request_id="metrics-batch-confirmation",
            confirmed_at=self.today_timestamp,
            confirmation_url="https://example.test/confirmation",
            confirmation_text="Synthetic dashboard confirmation.",
            reference_number="DASH-REF-1",
        )
        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement.lower())

        event.listen(self.store.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture)
        response = self.client.get("/profiles/metrics-profile/dashboard/metrics")

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["metrics"], {
            "jobs_discovered_today": 1,
            "unique_jobs": 4,
            "duplicates_merged": 1,
            "new_companies": 1,
            "direct_company_sources_added": 1,
            "strong_matches": 1,
            "applications_prepared": 603,
            "applications_submitted": 4,
            "confirmations_reported_by_you": 1,
            "manual_reviews": 11,
            "interviews": 6,
            "offers": 4,
        })
        application_selects = [
            statement for statement in statements if "from applications" in statement
        ]
        self.assertTrue(application_selects)
        for statement in application_selects:
            self.assertTrue(
                any(token in statement for token in ("limit", "group by", "count(")),
                statement,
            )
        audit_selects = [
            statement for statement in statements if "from audit_events" in statement
        ]
        self.assertTrue(audit_selects)
        for statement in audit_selects:
            self.assertTrue(
                any(token in statement for token in (
                    "limit", "group by", "count(", "row_number() over",
                )),
                statement,
            )


if __name__ == "__main__":
    unittest.main()
