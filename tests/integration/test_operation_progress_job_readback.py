"""Public operation progress exposes only validated preparation job IDs."""
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from services.discovery.manual_capture import capture_manual_job
from tests.integration.test_preparation_priority import PreparationPriorityTests
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import execute_operation


class OperationProgressJobReadbackTests(PreparationPriorityTests):
    def test_profile_scoped_preparation_job_id_is_optional_and_allowlisted(self):
        job_id = self.job("progress-job-readback")
        scored = self.client.post("/matches", json={"profile_id": "fixture", "request_id": "progress-readback-match"})
        self.assertEqual(scored.status_code, 202, scored.text)
        self.assertEqual(execute_operation(scored.json()["operation_id"])["status"], "COMPLETED")
        operation_id = self.admit(job_id, "progress-job-readback")
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile",
                                 "email": "other@example.test"})
        progress = self.client.get("/profiles/fixture/operations/progress").json()["operations"]
        row = next(item for item in progress if item["operation_id"] == operation_id)
        self.assertEqual(row["job_id"], job_id)
        self.assertEqual(row["job_label"], "Example Systems Synthetic progress-job-readback")
        self.assertNotIn("params", row)
        foreign = self.client.get("/profiles/other/operations/progress").json()["operations"]
        self.assertFalse(any(item["operation_id"] == operation_id for item in foreign))

    def test_missing_malformed_and_unrelated_job_references_are_omitted(self):
        job_id = self.job("progress-job-reference")
        preparation_id = self.admit(job_id, "progress-job-reference")
        unrelated_id = enqueue_operation(self.store, "DISCOVER", "fixture", {"job_id": job_id})
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == preparation_id)
                               .values(params={"job_id": "missing-job"}))
        rows = self.client.get("/profiles/fixture/operations/progress").json()["operations"]
        preparation = next(item for item in rows if item["operation_id"] == preparation_id)
        unrelated = next(item for item in rows if item["operation_id"] == unrelated_id)
        self.assertNotIn("job_id", preparation)
        self.assertNotIn("job_id", unrelated)
        for malformed in (None, [], "bad\nidentifier", "x" * 129):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(m.operations.c.id == preparation_id)
                                   .values(params={"job_id": malformed}))
            rows = self.client.get("/profiles/fixture/operations/progress").json()["operations"]
            preparation = next(item for item in rows if item["operation_id"] == preparation_id)
            self.assertNotIn("job_id", preparation)
            self.assertNotIn("job_label", preparation)

    def test_other_profile_only_job_id_is_not_disclosed(self):
        self.store.save_profile({**PROFILE, "id": "other", "name": "Other synthetic profile",
                                 "email": "other@example.test"})
        foreign_job = capture_manual_job(self.store, {
            "request_id": "foreign-only", "title": "Synthetic foreign-only",
            "company": "Example Systems",
            "description": "Responsibilities:\n- Build Python SQL services for this fictional employer.",
            "profile_id": "other",
            "application_url": "https://boards.greenhouse.io/example/jobs/foreign-only",
            "reference_url": "https://example.test/jobs/foreign-only",
        })["job"]["id"]
        scored = self.client.post("/matches", json={"profile_id": "other", "request_id": "other-match"})
        self.assertEqual(scored.status_code, 202, scored.text)
        self.assertEqual(execute_operation(scored.json()["operation_id"])["status"], "COMPLETED")
        with self.store.engine.connect() as connection:
            associations = list(connection.execute(select(
                m.matches.c.profile_id, m.matches.c.profile_version
            ).where(m.matches.c.job_id == foreign_job)).all())
        self.assertEqual({profile_id for profile_id, _ in associations}, {"other"})
        self.assertEqual(len(associations), 1)
        self.assertEqual(associations[0].profile_version, self.store.profile("other")["version"])
        operation_id = enqueue_operation(self.store, "PREPARE", "fixture", {"job_id": foreign_job})
        rows = self.client.get("/profiles/fixture/operations/progress").json()["operations"]
        row = next(item for item in rows if item["operation_id"] == operation_id)
        self.assertNotIn("job_id", row)
        self.assertNotIn("job_label", row)

    def test_associated_job_beyond_first_page_has_label(self):
        job_id = self.job("deep-page")
        scored = self.client.post("/matches", json={"profile_id": "fixture", "request_id": "deep-score"})
        self.assertEqual(execute_operation(scored.json()["operation_id"])["status"], "COMPLETED")
        operation_id = self.admit(job_id, "deep-page")
        with self.store.engine.begin() as connection:
            job = dict(connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one())
            route = dict(connection.execute(select(m.routes).where(m.routes.c.job_id == job_id)).mappings().first())
            match = dict(connection.execute(select(m.matches).where(m.matches.c.job_id == job_id)).mappings().first())
            connection.execute(update(m.matches).where(m.matches.c.job_id == job_id).values(score=0))
            for i in range(201):
                clone_id = f"page-job-{i}"
                connection.execute(m.jobs.insert().values(**{**job, "id": clone_id, "requisition": clone_id}))
                connection.execute(m.routes.insert().values(**{**route, "id": f"page-route-{i}", "job_id": clone_id, "requisition": clone_id}))
                connection.execute(m.matches.insert().values(**{**match, "id": f"page-match-{i}", "job_id": clone_id, "score": 100}))
        page = self.client.get("/jobs?profile_id=fixture&limit=200").json()["jobs"]
        self.assertEqual(len(page), 200)
        self.assertNotIn(job_id, [item["id"] for item in page])
        rows = self.client.get("/profiles/fixture/operations/progress").json()["operations"]
        row = next(item for item in rows if item["operation_id"] == operation_id)
        self.assertEqual(row["job_label"], "Example Systems Synthetic deep-page")
