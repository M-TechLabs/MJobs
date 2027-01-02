from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.applications.user_confirmation import record_user_confirmation
from services.tracking.applications import set_application_pipeline_status
from services.analytics.report import (
    _legacy_tracking_status_present,
    _measured_match_scores,
)
from apps.api.analytics import create_analytics_router
from apps.api.main import create_app


class AnalyticsReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-analytics-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temp.name) / 'analytics.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({
            "id": "profile-a", "name": "Analytics profile", "email": "a@example.test",
            "facts": [], "answers": [],
        })
        self.store.save_profile({
            "id": "profile-b", "name": "Other profile", "email": "b@example.test",
            "facts": [], "answers": [],
        })
        app = FastAPI()
        app.include_router(create_analytics_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.now = datetime.now(timezone.utc)
        self._seed_analytics_rows()

    def _seed_analytics_rows(self):
        timestamp = (self.now - timedelta(days=3)).isoformat()
        profile = self.store.profile("profile-a")
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company-a", name="Example Employer", domain="example.test",
                parent_company_id=None, relationship_type=None,
            ))
            connection.execute(m.job_sources.insert().values(
                id="source-a", provider="greenhouse", tenant="example", name="Example Board",
                enabled=True, strategy="API", capabilities={}, poll_interval=3600,
                concurrency=1, request_timeout=5, rate_limit=30, jitter_seconds=0,
                health_status="HEALTHY", jobs_seen=2,
            ))
            connection.execute(m.company_sources.insert().values(
                id="company-source-a", company_id="company-a", provider="greenhouse",
                tenant="example", endpoint="https://boards.example.test/jobs",
                discovered_automatically=False, collector_source_id="source-a",
            ))
            connection.execute(m.source_quality_observations.insert().values(
                id="quality-a", configured_source_id=None, company_source_id="company-source-a",
                source_endpoint="https://boards.example.test/jobs", observed_at=timestamp,
                succeeded=True, available=True, enumerated=2, accepted=2,
            ))
            for index, score in ((1, 80.0), (2, 60.0), (3, 40.0)):
                job_id = f"job-{index}"
                posting_id = f"posting-{index}"
                snapshot_id = f"snapshot-{index}"
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="company-a", requisition=f"req-{index}",
                    title=f"Role {index}", description="Synthetic role", skills=[],
                    location="Remote", remote_type="REMOTE",
                    attributes={"salary_min": 80000, "salary_max": 100000,
                                "salary_currency": "USD", "salary_period": "YEAR"},
                ))
                connection.execute(m.postings.insert().values(
                    id=posting_id, job_id=job_id, source="https://boards.example.test/jobs",
                    source_job_id=f"native-{index}", source_url="https://boards.example.test/jobs",
                    application_url="https://boards.example.test/apply", raw={}, fetched_at=timestamp,
                ))
                connection.execute(m.posting_snapshots.insert().values(
                    id=snapshot_id, posting_id=posting_id, raw={}, sha256=("a" * 63) + str(index),
                    retrieved_at=timestamp,
                ))
                connection.execute(m.posting_value_candidates.insert().values(
                    id=f"candidate-{index}", posting_id=posting_id,
                    posting_snapshot_id=snapshot_id, company_source_id="company-source-a",
                    quality_observation_id="quality-a", observed_at=timestamp,
                    normalized={"attributes": {"source_id": "source-a"}},
                    application_url="https://boards.example.test/apply",
                ))
                if index == 1:
                    connection.execute(m.posting_value_candidates.insert().values(
                        id="candidate-1-repeated-observation", posting_id=posting_id,
                        posting_snapshot_id=snapshot_id, company_source_id="company-source-a",
                        quality_observation_id="quality-a", observed_at=timestamp,
                        normalized={"attributes": {"source_id": "source-a"}},
                        application_url="https://boards.example.test/apply",
                    ))
                connection.execute(m.routes.insert().values(
                    id=f"route-{index}", job_id=job_id, company_id="company-a",
                    provider="greenhouse", tenant="example", requisition=f"req-{index}",
                    url="https://boards.example.test/apply",
                ))
                application_state = {
                    1: "CONFIRMED", 2: "SUBMISSION_UNCONFIRMED", 3: "REVIEW_REQUIRED",
                }[index]
                connection.execute(m.applications.insert().values(
                    id=f"application-{index}", job_id=job_id, route_id=f"route-{index}",
                    profile_id="profile-a", profile_version=profile["version"],
                    state=application_state, target="MOCK", fact_ids=[], trace=[],
                    document_version=1, confirmation={"receipt": "synthetic"} if index == 1 else None,
                    created_at=timestamp, submitted_at=timestamp,
                ))
                connection.execute(m.attempts.insert().values(
                    id=f"attempt-{index}", application_id=f"application-{index}",
                    state=application_state, steps=[], started_at=timestamp,
                ))
                connection.execute(m.matches.insert().values(
                    id=f"match-{index}", job_id=job_id, profile_id="profile-a",
                    profile_version=profile["version"], score=score, missing=[], components={},
                ))
                connection.execute(m.audit.insert().values(
                    id=f"discovery-{index}", entity_id="profile-a", action="JOB_DISCOVERED",
                    payload={"job_id": job_id}, timestamp=timestamp,
                ))
            connection.execute(m.audit.insert().values(
                id="replayed-discovery-job-1", entity_id="profile-a", action="JOB_DISCOVERED",
                payload={"job_id": "job-1"},
                timestamp=(datetime.fromisoformat(timestamp) + timedelta(hours=1)).isoformat(),
            ))
            connection.execute(m.jobs.insert().values(
                id="job-without-source", company_id="company-a", requisition="req-unattributed",
                title="Manually captured role", description="Synthetic role", skills=[],
                location="Remote", remote_type="REMOTE", attributes={},
            ))
            connection.execute(m.audit.insert().values(
                id="discovery-without-source", entity_id="profile-a", action="JOB_DISCOVERED",
                payload={"job_id": "job-without-source"}, timestamp=timestamp,
            ))
            connection.execute(m.matches.insert().values(
                id="match-without-source", job_id="job-without-source", profile_id="profile-a",
                profile_version=profile["version"], score=20.0, missing=[], components={},
            ))
        set_application_pipeline_status(self.store, "profile-a", "application-1", "INTERVIEW", "status-1")
        set_application_pipeline_status(self.store, "profile-a", "application-2", "REJECTED", "status-2")
        set_application_pipeline_status(self.store, "profile-a", "application-3", "APPLIED", "status-3")

    def test_average_match_helper_excludes_unknown_and_deduplicates_per_job(self):
        scores = _measured_match_scores([
            {"job_id": "job-a", "score": None},
            {"job_id": "job-a", "score": 0},
            {"job_id": "job-b", "score": 80},
        ])
        self.assertEqual(scores, [0.0, 80.0])

    def test_report_aggregates_profile_metrics_and_does_not_inflate_or_guess(self):
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 4)
        self.assertEqual(report["applications"]["total"], 3)
        self.assertEqual(report["applications_sample_size"], 3)
        self.assertFalse(report["applications_truncated"])
        self.assertEqual(report["confirmations_reported_by_you"], 0)
        self.assertEqual(report["confirmations_reported_by_you_sample"], {
            "numerator": 0, "denominator": 3,
            "total_applications": 3, "truncated": False,
        })
        self.assertEqual(sum(point["count"] for point in report["jobs"]["timeline"]), 4)
        self.assertEqual(report["average_match"]["value"], 50.0)
        self.assertEqual(report["interview_rate"], {"value": 33.3, "numerator": 1, "denominator": 3})
        self.assertEqual(report["rejection_rate"], {"value": 33.3, "numerator": 1, "denominator": 3})
        self.assertEqual(report["ats_success_rate"], {"value": 50.0, "numerator": 1, "denominator": 2})
        self.assertEqual(report["manual_intervention_rate"], {"value": 33.3, "numerator": 1, "denominator": 3})
        self.assertEqual(report["source_effectiveness"][0]["jobs"], 3)
        self.assertEqual(report["source_effectiveness"][0]["jobs_with_applications"], 3)
        self.assertEqual(report["company_source_effectiveness"][0]["jobs"], 3)
        self.assertEqual(report["salary_distribution"][0]["sample_size"], 3)
        self.assertEqual(report["source_attribution_coverage"], {
            "jobs_with_global_source": 3, "jobs_without_global_source": 1,
            "jobs_with_company_source": 3, "jobs_without_company_source": 1,
        })
        self.assertFalse(report["source_effectiveness_truncated"])
        self.assertEqual(report["source_effectiveness_total_count"], 1)
        self.assertFalse(report["company_source_effectiveness_truncated"])
        self.assertEqual(report["company_source_effectiveness_total_count"], 1)
        self.assertFalse(report["salary_distribution_truncated"])
        self.assertEqual(report["salary_distribution_total_count"], 1)
        self.assertIn("not causal", report["attribution_note"].lower())
        self.assertIn(
            "Confirmation count uses all 3 eligible applications in this window: "
            "numerator 0, denominator 3.",
            report["attribution_note"],
        )

    def test_report_reads_only_its_window_with_large_historical_inputs(self):
        profile = self.store.profile("profile-a")
        old_timestamp = (self.now - timedelta(days=3650)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert(), [
                {"id": f"old-discovery-{index}", "entity_id": "profile-a",
                 "action": "JOB_DISCOVERED", "payload": {"job_id": "job-1"},
                 "timestamp": old_timestamp}
                for index in range(1_000)
            ])
            connection.execute(m.routes.insert(), [
                {"id": f"old-route-{index}", "job_id": "job-1",
                 "company_id": "company-a", "provider": "greenhouse",
                 "tenant": "example", "requisition": f"old-req-{index}",
                 "url": "https://boards.example.test/apply"}
                for index in range(1_000)
            ])
            connection.execute(m.applications.insert(), [
                {"id": f"old-application-{index}", "job_id": "job-1",
                 "route_id": f"old-route-{index}", "profile_id": "profile-a",
                 "profile_version": profile["version"], "state": "REVIEW_REQUIRED",
                 "target": "MOCK", "fact_ids": [], "trace": [],
                 "document_version": 1, "confirmation": None,
                 "created_at": old_timestamp, "submitted_at": None}
                for index in range(1_000)
            ])

        statements = []

        def capture_statement(_connection, _cursor, statement, parameters, _context, _many):
            if "SELECT" in statement.upper():
                statements.append((statement.lower(), parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture_statement)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture_statement)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 4)
        self.assertEqual(report["applications"]["total"], 3)
        audit_sql = next(sql for sql, _ in statements if "from audit_events" in sql)
        application_sql = next(sql for sql, _ in statements if "from applications" in sql)
        self.assertIn("timestamp >=", audit_sql)
        self.assertIn("timestamp <=", audit_sql)
        self.assertIn("created_at >=", application_sql)
        self.assertIn("created_at <=", application_sql)

    def test_report_aggregates_posting_attribution_without_fetching_every_posting(self):
        timestamp = (self.now - timedelta(days=3)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(m.job_sources.insert().values(
                id="source-b", provider="lever", tenant="example-two",
                name="Second Board", enabled=True, strategy="API",
                capabilities={}, poll_interval=3600, concurrency=1,
                request_timeout=5, rate_limit=30, jitter_seconds=0,
                health_status="HEALTHY", jobs_seen=2,
            ))
            connection.execute(m.company_sources.insert().values(
                id="company-source-b", company_id="company-a", provider="lever",
                tenant="example-two", endpoint="https://jobs.example.test/lever",
                discovered_automatically=False, collector_source_id="source-b",
            ))
            connection.execute(m.source_quality_observations.insert().values(
                id="quality-b", configured_source_id=None,
                company_source_id="company-source-b",
                source_endpoint="https://jobs.example.test/lever",
                observed_at=timestamp, succeeded=True, available=True,
                enumerated=2, accepted=2,
            ))
            postings = []
            snapshots = []
            candidates = []

            def add_candidate(prefix, job_id, index, *, company_source_id,
                              normalized):
                posting_id = f"{prefix}-posting-{index}"
                snapshot_id = f"{prefix}-snapshot-{index}"
                postings.append({
                    "id": posting_id, "job_id": job_id, "source": "synthetic",
                    "source_job_id": f"{prefix}-native-{index}",
                    "source_url": "https://example.test/jobs",
                    "application_url": "https://example.test/apply",
                    "raw": {}, "fetched_at": timestamp,
                })
                snapshots.append({
                    "id": snapshot_id, "posting_id": posting_id, "raw": {},
                    "sha256": f"{prefix}-{index:04d}"[:64].ljust(64, "0"),
                    "retrieved_at": timestamp,
                })
                candidates.append({
                    "id": f"{prefix}-candidate-{index}",
                    "posting_id": posting_id,
                    "posting_snapshot_id": snapshot_id,
                    "company_source_id": company_source_id,
                    "quality_observation_id": "quality-a" if company_source_id == "company-source-a" else "quality-b",
                    "observed_at": timestamp,
                    "normalized": normalized,
                    "application_url": "https://example.test/apply",
                })

            # Many historical posting observations for one job must not be
            # fetched row-by-row or inflate the distinct-job attribution.
            for index in range(60):
                add_candidate(
                    "bulk", "job-1", index,
                    company_source_id="company-source-b",
                    normalized={"attributes": {"source_id": "source-b"}},
                )
            # A source attached to a job with an application and to a job
            # without one exercises both source-effectiveness denominators.
            add_candidate(
                "job2", "job-2", 0,
                company_source_id="company-source-b",
                normalized={"attributes": {"source_id": "source-b"}},
            )
            add_candidate(
                "unattributed", "job-without-source", 0,
                company_source_id="company-source-b",
                normalized={"attributes": {"source_id": "source-b"}},
            )
            # Malformed source metadata must stay ignored rather than becoming
            # a synthetic source identifier during SQL extraction.
            malformed = [
                {"attributes": {"source_id": 123}},
                {"attributes": {"source_id": True}},
                {"attributes": {"source_id": ""}},
                {"attributes": {"source_id": ["source-b"]}},
                {"attributes": "not-an-object"},
                {"source_id": "source-b"},
                {},
            ]
            for index, normalized in enumerate(malformed):
                add_candidate(
                    "malformed", "job-1", index,
                    company_source_id="company-source-a",
                    normalized=normalized,
                )
            connection.execute(m.postings.insert(), postings)
            connection.execute(m.posting_snapshots.insert(), snapshots)
            connection.execute(m.posting_value_candidates.insert(), candidates)

        statements = []

        def capture_statement(_connection, _cursor, statement, parameters, _context, _many):
            if "SELECT" in statement.upper():
                statements.append((statement.lower(), parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture_statement)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture_statement)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 4)
        self.assertEqual(report["source_effectiveness"], [
            {
                "source_id": "source-a", "source": "greenhouse · Example Board",
                "jobs": 3, "jobs_with_applications": 3, "application_rate": 100.0,
            },
            {
                "source_id": "source-b", "source": "lever · Second Board",
                "jobs": 3, "jobs_with_applications": 2, "application_rate": 66.7,
            },
        ])
        self.assertEqual(report["company_source_effectiveness"], [
            {
                "source_id": "company-source-a",
                "source": "Example Employer · greenhouse",
                "jobs": 3, "jobs_with_applications": 3, "application_rate": 100.0,
            },
            {
                "source_id": "company-source-b",
                "source": "Example Employer · lever",
                "jobs": 3, "jobs_with_applications": 2, "application_rate": 66.7,
            },
        ])
        self.assertEqual(report["source_attribution_coverage"], {
            "jobs_with_global_source": 4, "jobs_without_global_source": 0,
            "jobs_with_company_source": 4, "jobs_without_company_source": 0,
        })

        posting_sql = [
            sql for sql, _ in statements
            if "job_postings" in sql or "posting_value_candidates" in sql
        ]
        self.assertTrue(posting_sql)
        for sql in posting_sql:
            self.assertIn("count(distinct", sql)
            self.assertNotIn("select job_postings.id", sql)
            self.assertNotIn("select posting_value_candidates.posting_id", sql)

    def test_report_source_attribution_handles_more_than_sqlite_bind_limit_jobs(self):
        from services.analytics.report import (
            _bounded_source_attribution,
            _global_source_expression,
        )

        job_ids = {f"large-window-job-{index:05d}" for index in range(33_000)}
        job_ids.add("job-1")
        with self.store.engine.connect() as connection:
            source_expression, valid_source = _global_source_expression(connection)
            rows, total_sources, attributed_jobs = _bounded_source_attribution(
                connection,
                source_expression=source_expression,
                valid_source=valid_source,
                source_kind="global",
                job_ids=job_ids,
                application_job_ids=set(),
            )
        self.assertEqual(rows, [{
            "source_id": "source-a",
            "source": "greenhouse · Example Board",
            "jobs": 1,
            "jobs_with_applications": 0,
            "application_rate": 0.0,
        }])
        self.assertEqual(total_sources, 1)
        self.assertEqual(attributed_jobs, 1)

    def test_report_bounds_source_attribution_rows_for_adversarial_source_cardinality(self):
        timestamp = (self.now - timedelta(days=3)).isoformat()
        extra_sources = 33_000
        extra_company_sources = 150
        with self.store.engine.begin() as connection:
            for start in range(0, extra_sources, 5_000):
                postings, snapshots, candidates = [], [], []
                for index in range(start, min(start + 5_000, extra_sources)):
                    posting_id = f"adv-posting-{index:05d}"
                    snapshot_id = f"adv-snapshot-{index:05d}"
                    postings.append({
                        "id": posting_id, "job_id": "job-1", "source": "synthetic",
                        "source_job_id": f"adv-native-{index:05d}",
                        "source_url": "https://example.test/jobs",
                        "application_url": "https://example.test/apply",
                        "raw": {}, "fetched_at": timestamp,
                    })
                    snapshots.append({
                        "id": snapshot_id, "posting_id": posting_id, "raw": {},
                        "sha256": f"adv-{index:05d}".ljust(64, "0"),
                        "retrieved_at": timestamp,
                    })
                    candidates.append({
                        "id": f"adv-candidate-{index:05d}", "posting_id": posting_id,
                        "posting_snapshot_id": snapshot_id,
                        "company_source_id": "company-source-a",
                        "quality_observation_id": "quality-a",
                        "observed_at": timestamp,
                        "normalized": {"attributes": {"source_id": f"adv-source-{index:05d}"}},
                        "application_url": "https://example.test/apply",
                    })
                connection.execute(m.postings.insert(), postings)
                connection.execute(m.posting_snapshots.insert(), snapshots)
                connection.execute(m.posting_value_candidates.insert(), candidates)
            for index in range(extra_company_sources):
                connection.execute(m.company_sources.insert().values(
                    id=f"adv-company-source-{index:03d}", company_id="company-a",
                    provider="greenhouse", tenant=f"adv-tenant-{index:03d}",
                    endpoint=f"https://adv.example.test/{index:03d}/jobs",
                    discovered_automatically=False, collector_source_id="source-a",
                ))
                posting_id = f"adv-company-posting-{index:03d}"
                snapshot_id = f"adv-company-snapshot-{index:03d}"
                connection.execute(m.postings.insert().values(
                    id=posting_id, job_id="job-1", source="synthetic",
                    source_job_id=f"adv-company-native-{index:03d}",
                    source_url="https://example.test/jobs",
                    application_url="https://example.test/apply",
                    raw={}, fetched_at=timestamp,
                ))
                connection.execute(m.posting_snapshots.insert().values(
                    id=snapshot_id, posting_id=posting_id, raw={},
                    sha256=f"adv-company-{index:03d}".ljust(64, "0"),
                    retrieved_at=timestamp,
                ))
                connection.execute(m.posting_value_candidates.insert().values(
                    id=f"adv-company-candidate-{index:03d}", posting_id=posting_id,
                    posting_snapshot_id=snapshot_id,
                    company_source_id=f"adv-company-source-{index:03d}",
                    quality_observation_id="quality-a", observed_at=timestamp,
                    normalized={"attributes": {"source_id": "source-a"}},
                    application_url="https://example.test/apply",
                ))

        statements = []

        def capture_statement(_connection, _cursor, statement, parameters, _context, _many):
            if "SELECT" in statement.upper():
                statements.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", capture_statement)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture_statement)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 4)
        self.assertEqual(report["source_attribution_coverage"], {
            "jobs_with_global_source": 3, "jobs_without_global_source": 1,
            "jobs_with_company_source": 3, "jobs_without_company_source": 1,
        })
        self.assertEqual(len(report["source_effectiveness"]), 100)
        self.assertEqual(report["source_effectiveness_total_count"], 33_001)
        self.assertTrue(report["source_effectiveness_truncated"])
        self.assertEqual(report["source_effectiveness"][0]["source_id"], "source-a")
        self.assertEqual(report["source_effectiveness"][0]["jobs"], 3)
        self.assertEqual(len(report["company_source_effectiveness"]), 100)
        self.assertEqual(report["company_source_effectiveness_total_count"], 151)
        self.assertTrue(report["company_source_effectiveness_truncated"])
        self.assertEqual(
            report["company_source_effectiveness"][0]["source_id"], "company-source-a",
        )
        self.assertEqual(report["company_source_effectiveness"][0]["jobs"], 3)
        self.assertIn("top 100 of 33,001 sources", report["attribution_note"])
        self.assertIn("top 100 of 151 company sources", report["attribution_note"])
        self.assertLess(max(statement.count("?") for statement in statements), 500)
        for statement in statements:
            lower = statement.lower()
            if "job_postings" in lower or "posting_value_candidates" in lower:
                self.assertIn("count(distinct", lower)

    def test_report_bounds_salary_distribution_rows_for_adversarial_metadata_cardinality(self):
        timestamp = (self.now - timedelta(days=3)).isoformat()
        group_count = 250
        jobs, discoveries = [], []
        for index in range(group_count):
            currency = (
                chr(65 + (index // 676) % 26)
                + chr(65 + (index // 26) % 26)
                + chr(65 + index % 26)
            )
            job_id = f"salary-job-{index:04d}"
            jobs.append({
                "id": job_id, "company_id": "company-a",
                "requisition": f"salary-req-{index:04d}",
                "title": f"Salary Role {index:04d}",
                "description": "Synthetic salary cardinality fixture",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {
                    "salary_min": 1000 + index, "salary_max": 2000 + index,
                    "salary_currency": currency, "salary_period": "YEAR",
                },
            })
            discoveries.append({
                "id": f"salary-discovery-{index:04d}", "entity_id": "profile-a",
                "action": "JOB_DISCOVERED", "payload": {"job_id": job_id},
                "timestamp": timestamp,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.audit.insert(), discoveries)

        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        salary = report["salary_distribution"]
        self.assertEqual(len(salary), 100)
        self.assertEqual(report["salary_distribution_total_count"], 251)
        self.assertTrue(report["salary_distribution_truncated"])
        self.assertEqual(salary[0]["currency"], "AAA")
        self.assertEqual(salary[-1]["currency"], "ADV")
        self.assertIn(
            "first 100 of 251 salary currency/period groups",
            report["attribution_note"],
        )

    def test_report_bounds_application_row_processing_with_truthful_totals(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        self._insert_bulk_applications(10_001, timestamp)

        statements = []

        def capture_statement(_connection, _cursor, statement, parameters, _context, _many):
            if "SELECT" in statement.upper():
                statements.append(statement.lower())

        event.listen(self.store.engine, "before_cursor_execute", capture_statement)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture_statement)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["applications"]["total"], 10_004)
        self.assertEqual(
            sum(point["count"] for point in report["applications"]["timeline"]),
            10_004,
        )
        self.assertEqual(report.get("applications_sample_size"), 10_000)
        self.assertTrue(report.get("applications_truncated"))
        self.assertEqual(report["ats_success_rate"], {
            "value": 100.0, "numerator": 10_002, "denominator": 10_003,
        })
        self.assertEqual(report["manual_intervention_rate"], {
            "value": 33.3, "numerator": 1, "denominator": 3,
        })
        self.assertEqual(report["interview_rate"], {
            "value": 33.3, "numerator": 1, "denominator": 3,
        })
        self.assertEqual(report["rejection_rate"], {
            "value": 33.3, "numerator": 1, "denominator": 3,
        })
        self.assertIn(
            "newest 10,000 of 10,004 applications",
            report["attribution_note"],
        )
        application_selects = [
            sql for sql in statements if "from applications" in sql
        ]
        self.assertTrue(application_selects)
        for sql in application_selects:
            self.assertTrue(
                "limit" in sql or "group by" in sql or "count(" in sql, sql,
            )

    def _insert_bulk_applications(self, count, timestamp):
        profile = self.store.profile("profile-a")
        routes, applications = [], []
        for index in range(count):
            route_id = f"bulk-route-{index:05d}"
            routes.append({
                "id": route_id, "job_id": "job-1", "company_id": "company-a",
                "provider": "fixture", "tenant": "synthetic-scale",
                "requisition": f"bulk-req-{index:05d}",
                "url": f"http://127.0.0.1:1/apply/{index:05d}",
            })
            applications.append({
                "id": f"bulk-application-{index:05d}", "job_id": "job-1",
                "route_id": route_id, "profile_id": "profile-a",
                "profile_version": profile["version"], "state": "CONFIRMED",
                "target": "MOCK", "fact_ids": [], "trace": [],
                "document_version": 1, "confirmation": None,
                "created_at": timestamp, "submitted_at": timestamp,
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.insert(), routes)
            connection.execute(m.applications.insert(), applications)

    def test_report_aggregates_tracking_statuses_beyond_application_sample(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        self._insert_bulk_applications(10_001, timestamp)
        # Same timestamp as the other bulk rows, but the lowest id sorts outside
        # the newest-10,000 application sample.
        set_application_pipeline_status(
            self.store, "profile-a", "bulk-application-00000", "INTERVIEW",
            "bulk-tracking-status",
        )
        statements = []

        def capture_statement(_connection, _cursor, statement, parameters, _context, _many):
            if "SELECT" in statement.upper():
                statements.append(statement.lower())

        event.listen(self.store.engine, "before_cursor_execute", capture_statement)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture_statement)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["applications"]["total"], 10_004)
        self.assertEqual(report["applications_sample_size"], 10_000)
        self.assertTrue(report["applications_truncated"])
        self.assertEqual(report["interview_rate"], {
            "value": 50.0, "numerator": 2, "denominator": 4,
        })
        self.assertEqual(report["rejection_rate"], {
            "value": 25.0, "numerator": 1, "denominator": 4,
        })
        self.assertEqual(report["confirmations_reported_by_you"], 0)
        self.assertIn(
            "tracking-status rates are exact",
            report["attribution_note"],
        )
        self.assertIn(
            "attribution uses the newest 10,000 of 10,004 applications in this window",
            report["attribution_note"],
        )
        self.assertIn(
            "Confirmation count uses the same eligible sample: numerator 0, "
            "denominator 10,000 applications (of 10,004 total).",
            report["attribution_note"],
        )
        self.assertEqual(report["confirmations_reported_by_you_sample"], {
            "numerator": 0, "denominator": 10_000,
            "total_applications": 10_004, "truncated": True,
        })
        tracking_selects = [
            sql for sql in statements
            if "row_number() over" in sql and "join applications" in sql
        ]
        self.assertTrue(tracking_selects, statements)
        self.assertTrue(any("group by" in sql for sql in tracking_selects))
        application_selects = [
            sql for sql in statements if "from applications" in sql
        ]
        self.assertTrue(application_selects)
        for sql in application_selects:
            self.assertTrue(
                "limit" in sql or "group by" in sql or "count(" in sql, sql,
            )

    def test_report_preserves_legacy_tracking_statuses_without_ownership_context(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="legacy-application-3-status",
                entity_id=identity("application-tracking", "profile-a", "application-3"),
                action="APPLICATION_PIPELINE_STATUS",
                payload={"status": "TECHNICAL_INTERVIEW",
                         "attribution": "USER_REPORTED", "sequence": 2},
                timestamp=timestamp,
            ))
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["interview_rate"], {
            "value": 66.7, "numerator": 2, "denominator": 3,
        })
        self.assertEqual(report["rejection_rate"], {
            "value": 33.3, "numerator": 1, "denominator": 3,
        })

    def test_legacy_status_probe_scopes_audit_by_application_identity(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert(), [
                {
                    "id": f"modern-tracking-{index}",
                    "entity_id": (
                        identity("application-tracking", "profile-a", "application-1")
                        if index == 0 else identity("modern-tracking", index)
                    ),
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {
                        "status": "SAVED",
                        "application_context": {
                            "profile_id": "profile-a",
                            "application_id": (
                                "application-1" if index == 0
                                else f"application-{index}"
                            ),
                            "target": "MOCK",
                        },
                    },
                    "timestamp": timestamp,
                }
                for index in range(1_000)
            ])

        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _many):
            statements.append(statement.lower())

        with self.store.engine.begin() as connection:
            event.listen(connection, "before_cursor_execute", capture)
            try:
                present = _legacy_tracking_status_present(
                    connection,
                    "profile-a",
                    m.applications.c.profile_id == "profile-a",
                )
            finally:
                event.remove(connection, "before_cursor_execute", capture)

        self.assertFalse(present)
        audit_queries = [statement for statement in statements if "audit_events" in statement]
        self.assertEqual(len(audit_queries), 1, statements)
        self.assertIn("entity_id", audit_queries[0])
        self.assertIn(" in ", audit_queries[0])
        self.assertIn("json_extract", audit_queries[0])

    def test_report_counts_only_latest_tracking_status_outcomes(self):
        set_application_pipeline_status(
            self.store, "profile-a", "application-1", "SAVED",
            "status-1-superseded",
        )
        set_application_pipeline_status(
            self.store, "profile-a", "application-2", None,
            "status-2-cleared",
        )
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["interview_rate"], {
            "value": 0.0, "numerator": 0, "denominator": 1,
        })
        self.assertEqual(report["rejection_rate"], {
            "value": 0.0, "numerator": 0, "denominator": 1,
        })

    def test_report_bounds_deep_discovery_match_and_salary_queries(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        profile = self.store.profile("profile-a")
        jobs, discoveries, matches = [], [], []
        for index in range(520):
            job_id = f"deep-job-{index:04d}"
            jobs.append({
                "id": job_id, "company_id": "company-a",
                "requisition": f"deep-req-{index:04d}",
                "title": f"Deep Role {index:04d}",
                "description": "Synthetic deep read fixture",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            discoveries.append({
                "id": f"deep-discovery-{index:04d}", "entity_id": "profile-a",
                "action": "JOB_DISCOVERED", "payload": {"job_id": job_id},
                "timestamp": timestamp,
            })
            matches.append({
                "id": f"deep-match-{index:04d}", "job_id": job_id,
                "profile_id": "profile-a", "profile_version": profile["version"],
                "score": 50.0, "missing": [], "components": {},
            })
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.audit.insert(), discoveries)
            connection.execute(m.matches.insert(), matches)
        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append((statement.lower(), parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture)
        self.addCleanup(event.remove, self.store.engine, "before_cursor_execute", capture)
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 524)
        self.assertEqual(report["average_match"], {"value": 50.0, "sample_size": 524})
        self.assertEqual(report["salary_distribution"][0]["sample_size"], 3)
        for table in ("from audit_events", "from job_matches", "from canonical_jobs"):
            selects = [
                (statement, parameters) for statement, parameters in statements
                if table in statement
            ]
            self.assertTrue(selects, table)
            for statement, parameters in selects:
                self.assertTrue(
                    any(token in statement for token in (
                        "limit", "group by", "count(", "row_number() over",
                    )),
                    statement,
                )
                if table in ("from job_matches", "from canonical_jobs"):
                    self.assertLessEqual(len(parameters or ()), 510, statement)

    def test_report_ties_sampled_confirmation_count_to_eligible_sample(self):
        timestamp = (self.now - timedelta(days=1)).isoformat()
        self._insert_bulk_applications(10_001, timestamp)
        for application_id, request_id, reference in (
            ("bulk-application-10000", "sample-confirmation-inside", "REF-INSIDE"),
            ("bulk-application-00000", "sample-confirmation-outside", "REF-OUTSIDE"),
        ):
            record_user_confirmation(
                self.store, "profile-a", application_id,
                request_id=request_id,
                confirmed_at=(self.now - timedelta(hours=1)).isoformat(),
                confirmation_url="https://boards.example.test/confirmation",
                confirmation_text="Synthetic confirmation receipt.",
                reference_number=reference,
            )
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual(report["applications"]["total"], 10_004)
        self.assertEqual(report["applications_sample_size"], 10_000)
        self.assertTrue(report["applications_truncated"])
        self.assertEqual(report["confirmations_reported_by_you"], 1)
        self.assertIn(
            "Confirmation count uses the same eligible sample: numerator 1, "
            "denominator 10,000 applications (of 10,004 total).",
            report["attribution_note"],
        )
        self.assertEqual(report["confirmations_reported_by_you_sample"], {
            "numerator": 1,
            "denominator": 10_000,
            "total_applications": 10_004,
            "truncated": True,
        })

    def test_empty_profile_reports_unknown_rates_and_never_exposes_another_profile(self):
        response = self.client.get("/profiles/profile-b/analytics", params={"days": 30})

        self.assertEqual(response.status_code, 200)
        report = response.json()
        self.assertEqual(report["jobs"]["total"], 0)
        self.assertEqual(report["applications"]["total"], 0)
        self.assertEqual(report["applications_sample_size"], 0)
        self.assertFalse(report["applications_truncated"])
        self.assertEqual(report["confirmations_reported_by_you_sample"], {
            "numerator": 0, "denominator": 0,
            "total_applications": 0, "truncated": False,
        })
        self.assertIsNone(report["average_match"]["value"])
        self.assertEqual(report["interview_rate"], {"value": None, "numerator": 0, "denominator": 0})
        self.assertEqual(report["ats_success_rate"], {"value": None, "numerator": 0, "denominator": 0})
        self.assertEqual(report["source_effectiveness"], [])
        self.assertIsNone(report["manual_intervention_rate"]["value"])
        self.assertEqual(report["source_attribution_coverage"], {
            "jobs_with_global_source": 0, "jobs_without_global_source": 0,
            "jobs_with_company_source": 0, "jobs_without_company_source": 0,
        })

    def test_unrepresentable_salary_metadata_does_not_break_the_report(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-1").values(
                attributes={"salary_min": 10**400, "salary_currency": "USD",
                            "salary_period": "YEAR"}))
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})
        self.assertEqual(response.status_code, 200, response.text)
        salary = response.json()["salary_distribution"]
        self.assertEqual(salary, [{
            "currency": "USD", "period": "YEAR", "sample_size": 2,
            "minimum": 90000.0, "median": 90000.0, "maximum": 90000.0,
        }])

    def test_finite_salary_bounds_have_an_overflow_safe_midpoint(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-1").values(
                attributes={"salary_min": 1e308, "salary_max": 1e308,
                            "salary_currency": "USD", "salary_period": "YEAR"}))
        response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})
        self.assertEqual(response.status_code, 200, response.text)
        salary = response.json()["salary_distribution"][0]
        self.assertEqual(salary["sample_size"], 3)
        self.assertEqual(salary["minimum"], 90000.0)
        self.assertEqual(salary["median"], 90000.0)
        self.assertEqual(salary["maximum"], 1e308)

    def test_even_salary_median_is_finite_and_preserves_normal_values(self):
        for values, expected in (((1e308, 1e308), 1e308), ((90000, 120000), 105000)):
            with self.subTest(values=values):
                with self.store.engine.begin() as connection:
                    connection.execute(m.jobs.update().values(attributes={}))
                    for index, value in enumerate(values, start=1):
                        connection.execute(m.jobs.update().where(
                            m.jobs.c.id == f"job-{index}").values(
                                attributes={"salary_min": value, "salary_currency": "USD",
                                            "salary_period": "YEAR"}))
                response = self.client.get("/profiles/profile-a/analytics", params={"days": 30})
                self.assertEqual(response.status_code, 200, response.text)
                salary = response.json()["salary_distribution"][0]
                self.assertEqual(salary["sample_size"], 2)
                self.assertEqual(salary["minimum"], min(values))
                self.assertEqual(salary["median"], expected)
                self.assertEqual(salary["maximum"], max(values))

    def test_missing_profile_returns_not_found(self):
        response = self.client.get("/profiles/not-a-profile/analytics")

        self.assertEqual(response.status_code, 404)

    def test_days_window_must_stay_within_bounds(self):
        for days in (6, 366):
            with self.subTest(days=days):
                response = self.client.get("/profiles/profile-a/analytics", params={"days": days})
                self.assertEqual(response.status_code, 422)

    def test_product_api_registers_the_analytics_route(self):
        app = create_app(
            self.store, "http://127.0.0.1:1", Path(self.temp.name), operation_mode="FIXTURE",
        )

        self.assertIn("/profiles/{profile_id}/analytics", app.openapi()["paths"])
