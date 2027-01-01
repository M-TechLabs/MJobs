"""Connected API acceptance for user-reported application pipeline status filters."""
# Expected first red on the unmodified base: /jobs does not yet accept or apply
# application_pipeline_status, while search-profile validation rejects that key.
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.documents.generate import prepare
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE


class ApplicationPipelineSearchFilterApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-pipeline-status-filter-")
        self.root = Path(self.directory.name)
        self.database = self.root / "jobs.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other Fixture",
                                 "email": "other@example.test"})
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.jobs = {row["title"]: row for row in self.store.jobs("fixture")}
        self.assertIn("Python Developer", self.jobs)
        self.assertIn("Data Engineer", self.jobs)
        self.applications = {}
        for profile_id in ("fixture", "other"):
            for title in ("Python Developer", "Data Engineer"):
                self.applications[profile_id, title] = prepare(
                    self.store, self.jobs[title]["id"], profile_id, self.root)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def _report(self, profile_id, title, status, request_id):
        application_id = self.applications[profile_id, title]
        response = self.client.put(
            f"/profiles/{profile_id}/applications/{application_id}/tracking/status",
            json={"status": status, "request_id": request_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _save_search(self, *, status, profile_id="fixture", identifier="status-search"):
        filters = {"q": "", "remote_type": "", "provider": "", "sort": "title",
                   "application_pipeline_status": status}
        return self.client.put("/search-profiles", json={
            "id": identifier, "profile_id": profile_id, "name": "Reported application status",
            "enabled": False, "include_titles": [], "remote": "ANY", "employment_types": [],
            "source_ids": [], "job_filters": filters})

    def test_status_filter_uses_latest_reported_event_and_fails_closed_for_invalid_values(self):
        self._report("fixture", "Python Developer", "SAVED", "python-saved")
        self._report("fixture", "Python Developer", "APPLIED", "python-applied")
        self._report("fixture", "Data Engineer", "INTERVIEW", "data-interview")

        latest = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "APPLIED"})
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual([job["title"] for job in latest.json()["jobs"]], ["Python Developer"])
        stale = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "SAVED"})
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertEqual(stale.json()["jobs"], [])
        invalid = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "SUBMISSION_CONFIRMED"})
        self.assertEqual(invalid.status_code, 422, invalid.text)

    def test_not_tracked_includes_prepared_application_with_no_user_reported_event(self):
        # Both fixture applications exist, but no status event has been reported by the user.
        response = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "NOT_TRACKED"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({job["title"] for job in response.json()["jobs"]},
                         {"Python Developer", "Data Engineer"})

    def test_status_filter_is_profile_scoped_and_applied_before_limit(self):
        # A later status for profile B on the same job must not be visible to profile A.
        self._report("fixture", "Python Developer", "APPLIED", "a-applied")
        self._report("other", "Python Developer", "OFFER", "b-offer")
        self._report("fixture", "Data Engineer", "INTERVIEW", "a-interview")

        foreign_only = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "OFFER"})
        self.assertEqual(foreign_only.status_code, 200, foreign_only.text)
        self.assertEqual(foreign_only.json()["jobs"], [])
        own = self.client.get("/jobs", params={
            "profile_id": "other", "application_pipeline_status": "OFFER"})
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual([job["title"] for job in own.json()["jobs"]], ["Python Developer"])

        # Data Engineer sorts first but does not match; filtering must happen before LIMIT.
        limited = self.client.get("/jobs", params={
            "profile_id": "fixture", "application_pipeline_status": "APPLIED",
            "sort": "title", "limit": 1})
        self.assertEqual(limited.status_code, 200, limited.text)
        self.assertEqual([job["title"] for job in limited.json()["jobs"]], ["Python Developer"])

    def test_saved_search_status_round_trip_clear_and_owner_isolation_without_side_effects(self):
        self._report("fixture", "Python Developer", "APPLIED", "saved-applied")
        operations_before = self.store.count("worker_operations")
        applications_before = self.store.count("applications")
        attempts_before = self.store.count("application_attempts")
        with self.store.engine.connect() as connection:
            jobs_before = connection.execute(select(m.jobs.c.id).order_by(m.jobs.c.id)).all()
            status_events_before = connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "APPLICATION_PIPELINE_STATUS")).all()

        saved = self._save_search(status="APPLIED")
        self.assertEqual(saved.status_code, 200, saved.text)
        row = next(item for item in self.client.get("/search-profiles", params={
            "profile_id": "fixture"}).json()["search_profiles"] if item["id"] == "status-search")
        self.assertEqual(row["criteria"]["job_filters"]["application_pipeline_status"], "APPLIED")
        results = self.client.get("/jobs", params={
            "profile_id": "fixture", "search_profile_id": "status-search"})
        self.assertEqual(results.status_code, 200, results.text)
        self.assertEqual([job["title"] for job in results.json()["jobs"]], ["Python Developer"])
        wrong_owner = self.client.get("/jobs", params={
            "profile_id": "other", "search_profile_id": "status-search"})
        self.assertEqual(wrong_owner.status_code, 409)
        self.assertEqual(self.client.get("/search-profiles", params={
            "profile_id": "other"}).json()["search_profiles"], [])

        cleared = self._save_search(status="")
        self.assertEqual(cleared.status_code, 200, cleared.text)
        cleared_row = next(item for item in self.client.get("/search-profiles", params={
            "profile_id": "fixture"}).json()["search_profiles"] if item["id"] == "status-search")
        self.assertEqual(cleared_row["criteria"]["job_filters"]["application_pipeline_status"], "")
        invalid_saved = self._save_search(status="SUBMISSION_CONFIRMED", identifier="invalid-status-search")
        self.assertEqual(invalid_saved.status_code, 422, invalid_saved.text)

        self.assertEqual(self.store.count("worker_operations"), operations_before)
        self.assertEqual(self.store.count("applications"), applications_before)
        self.assertEqual(self.store.count("application_attempts"), attempts_before)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.jobs.c.id).order_by(m.jobs.c.id)).all(), jobs_before)
            self.assertEqual(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "APPLICATION_PIPELINE_STATUS")).all(), status_events_before)
        self.assertTrue(all(self.store.application(application_id)["confirmation"] is None
                            for application_id in self.applications.values()))

    def test_status_filter_reads_scale_applications_and_audit_events_in_bounded_batches(self):
        timestamp = "2026-02-01T00:00:00Z"
        profile_version = self.store.profile("fixture")["version"]
        jobs, routes, applications, audit = [], [], [], []
        for index in range(1_100):
            job_id = f"scale-pipeline-job-{index:04d}"
            route_id = f"scale-pipeline-route-{index:04d}"
            application_id = f"scale-pipeline-app-{index:04d}"
            jobs.append({
                "id": job_id, "company_id": "scale-pipeline-company",
                "requisition": f"scale-pipeline-req-{index:04d}",
                "title": f"Pipeline Scale Role {index:04d}",
                "description": "Synthetic pipeline status scale fixture.",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            routes.append({
                "id": route_id, "job_id": job_id,
                "company_id": "scale-pipeline-company", "provider": "fixture",
                "tenant": f"scale-pipeline-tenant-{index:04d}",
                "requisition": f"scale-pipeline-req-{index:04d}",
                "url": f"https://scale-pipeline.example.invalid/apply/{index:04d}",
            })
            applications.append({
                "id": application_id, "job_id": job_id, "route_id": route_id,
                "profile_id": "fixture", "profile_version": profile_version,
                "state": "PREPARED", "target": "MOCK", "fact_ids": [], "trace": {},
                "document_version": 1, "confirmation": None,
                "created_at": timestamp, "submitted_at": None,
            })
            entity_id = identity("application-tracking", "fixture", application_id)
            if index == 2:
                audit.append({
                    "id": "scale-pipeline-event-0002-malformed",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": ["not", "an", "object"],
                    "timestamp": "2026-02-02T00:00:00Z",
                })
                continue
            audit.append({
                "id": f"scale-pipeline-event-{index:04d}-1",
                "entity_id": entity_id,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "READY", "attribution": "USER_REPORTED",
                            "sequence": 1},
                "timestamp": timestamp,
            })
            if index == 0:
                # Higher sequence wins even with an earlier timestamp.
                audit.append({
                    "id": "scale-pipeline-event-0000-2",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": "INTERVIEW",
                                "attribution": "USER_REPORTED", "sequence": 2},
                    "timestamp": "2026-01-01T00:00:00Z",
                })
            elif index == 1:
                # An unrecognized latest status is not tracked.
                audit.append({
                    "id": "scale-pipeline-event-0001-2",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": "NOT_A_PIPELINE_STATUS",
                                "attribution": "USER_REPORTED", "sequence": 2},
                    "timestamp": "2026-02-03T00:00:00Z",
                })
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="scale-pipeline-company", name="Synthetic Pipeline Scale Co",
                domain="scale-pipeline.example.invalid"))
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.routes.insert(), routes)
            connection.execute(m.applications.insert(), applications)
            connection.execute(m.audit.insert(), audit)

        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append((statement, parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture)
        stopped = [False]

        def stop_capture():
            if not stopped[0]:
                event.remove(self.store.engine, "before_cursor_execute", capture)
                stopped[0] = True

        self.addCleanup(stop_capture)
        ready = self.store.jobs(
            profile_id="fixture", application_pipeline_status="READY",
            sort="title", limit=40)
        untracked = self.store.jobs(
            profile_id="fixture", application_pipeline_status="NOT_TRACKED",
            sort="title", limit=5)
        stop_capture()
        second_page = self.store.jobs(
            profile_id="fixture", application_pipeline_status="READY",
            sort="title", limit=40, offset=40)

        self.assertEqual(
            [row["title"] for row in ready],
            [f"Pipeline Scale Role {index:04d}" for index in range(3, 43)],
        )
        self.assertEqual(
            [row["title"] for row in second_page],
            [f"Pipeline Scale Role {index:04d}" for index in range(43, 83)],
        )
        self.assertEqual(
            [row["title"] for row in untracked],
            [
                "Data Engineer",
                "Pipeline Scale Role 0001",
                "Pipeline Scale Role 0002",
                "Python Developer",
            ],
        )

        bounded = []
        with self.store.engine.connect() as connection:
            for statement, parameters in statements:
                params = tuple(parameters) if not isinstance(parameters, dict) else parameters
                returned = connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured", params
                ).scalar_one()
                bounded.append((statement, returned, params))

        application_queries = [
            (statement, returned, params) for statement, returned, params in bounded
            if "from applications" in statement.lower()
        ]
        audit_queries = [
            (statement, returned, params) for statement, returned, params in bounded
            if "from audit_events" in statement.lower()
        ]
        self.assertGreaterEqual(len(application_queries), 3)
        self.assertTrue(all("limit" in statement.lower()
                            for statement, _, _ in application_queries))
        self.assertTrue(audit_queries)
        self.assertLessEqual(
            max(returned for _, returned, _ in bounded), 500)
        self.assertLessEqual(
            max(len(params) for _, _, params in bounded), 600)

    def test_status_filter_preserves_latest_event_ordering_and_malformed_payloads(self):
        python_entity = identity(
            "application-tracking", "fixture",
            self.applications["fixture", "Python Developer"])
        data_entity = identity(
            "application-tracking", "fixture",
            self.applications["fixture", "Data Engineer"])
        audit = [
            {
                "id": "edge-python-ready",
                "entity_id": python_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "READY", "attribution": "USER_REPORTED",
                            "sequence": 1},
                "timestamp": "2026-03-01T00:00:00Z",
            },
            {
                "id": "edge-python-interview",
                "entity_id": python_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "INTERVIEW", "attribution": "USER_REPORTED",
                            "sequence": 2},
                "timestamp": "2026-01-01T00:00:00Z",
            },
            {
                "id": "edge-python-string-sequence",
                "entity_id": python_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "SAVED", "attribution": "USER_REPORTED",
                            "sequence": "9"},
                "timestamp": "2026-04-01T00:00:00Z",
            },
            {
                "id": "edge-python-bool-sequence",
                "entity_id": python_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "REJECTED", "attribution": "USER_REPORTED",
                            "sequence": True},
                "timestamp": "2026-05-01T00:00:00Z",
            },
            {
                "id": "edge-python-float-sequence",
                "entity_id": python_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "OFFER", "attribution": "USER_REPORTED",
                            "sequence": 2.5},
                "timestamp": "2025-12-01T00:00:00Z",
            },
            {
                "id": "edge-data-applied",
                "entity_id": data_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "APPLIED", "attribution": "USER_REPORTED",
                            "sequence": 1},
                "timestamp": "2026-01-01T00:00:00Z",
            },
            {
                "id": "edge-data-invalid",
                "entity_id": data_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "NOT_A_STATUS", "attribution": "USER_REPORTED",
                            "sequence": 2},
                "timestamp": "2026-01-02T00:00:00Z",
            },
            {
                "id": "edge-data-malformed",
                "entity_id": data_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": ["not", "an", "object"],
                "timestamp": "2026-12-01T00:00:00Z",
            },
            {
                "id": "edge-data-string-sequence",
                "entity_id": data_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "SAVED", "attribution": "USER_REPORTED",
                            "sequence": "99"},
                "timestamp": "2026-06-01T00:00:00Z",
            },
            {
                "id": "edge-data-bool-sequence",
                "entity_id": data_entity,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "READY", "attribution": "USER_REPORTED",
                            "sequence": False},
                "timestamp": "2026-07-01T00:00:00Z",
            },
        ]
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert(), audit)

        def titles(status):
            return [row["title"] for row in self.store.jobs(
                profile_id="fixture", application_pipeline_status=status,
                sort="title", limit=10)]

        self.assertEqual(titles("OFFER"), ["Python Developer"])
        self.assertEqual(titles("INTERVIEW"), [])
        self.assertEqual(titles("SAVED"), [])
        self.assertEqual(titles("APPLIED"), [])
        self.assertEqual(titles("NOT_TRACKED"), ["Data Engineer"])


if __name__ == "__main__":
    unittest.main()
