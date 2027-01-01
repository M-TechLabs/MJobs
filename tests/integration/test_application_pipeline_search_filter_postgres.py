"""MJ-REQ-231: bounded /jobs application_pipeline_status reads on PostgreSQL.

Runs whenever MJOBS_TEST_POSTGRES_URL points at a disposable loopback PostgreSQL
database. Locally, run it through
``python -m tools.dev_fixture_guard run --profile postgres -- ...``.
"""
import copy
import os
from pathlib import Path
import tempfile
import time
import unittest
from collections.abc import Mapping
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text

from packages.persistence import models as m
from packages.persistence.store import Store, identity
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from tests.integration.test_spine import PROFILE

POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


@unittest.skipUnless(
    POSTGRES_URL,
    "Set MJOBS_TEST_POSTGRES_URL to a disposable loopback mjobs_test database",
)
class ApplicationPipelineStatusPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.schema = "mjobs_pipeline_232_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        scoped = url.update_query_dict({
            "options": "-csearch_path=" + self.schema + " -cstatement_timeout=120000",
        })
        self.database_url = scoped.render_as_string(hide_password=False)
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option(
            "sqlalchemy.url", self.database_url.replace("%", "%%"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(config, "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.profile_version = self.store.profile("fixture")["version"]

    def _drop_schema(self):
        try:
            with self.admin.begin() as connection:
                connection.execute(
                    text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'))
        finally:
            self.admin.dispose()

    def _seed(self):
        timestamp = "2026-02-01T00:00:00Z"
        jobs, routes, applications, audit = [], [], [], []
        for index in range(1_100):
            job_id = f"pg-pipeline-job-{index:04d}"
            route_id = f"pg-pipeline-route-{index:04d}"
            application_id = f"pg-pipeline-app-{index:04d}"
            requisition = f"pg-pipeline-req-{index:04d}"
            jobs.append({
                "id": job_id, "company_id": "pg-pipeline-company",
                "requisition": requisition,
                "title": f"PG Pipeline Scale Role {index:04d}",
                "description": "Synthetic pipeline status scale fixture.",
                "skills": [], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            routes.append({
                "id": route_id, "job_id": job_id,
                "company_id": "pg-pipeline-company", "provider": "fixture",
                "tenant": f"pg-pipeline-tenant-{index:04d}",
                "requisition": requisition,
                "url": f"https://pg-pipeline.example.invalid/apply/{index:04d}",
            })
            applications.append({
                "id": application_id, "job_id": job_id, "route_id": route_id,
                "profile_id": "fixture", "profile_version": self.profile_version,
                "state": "PREPARED", "target": "MOCK", "fact_ids": [], "trace": {},
                "document_version": 1, "confirmation": None,
                "created_at": timestamp, "submitted_at": None,
            })
            entity_id = identity("application-tracking", "fixture", application_id)
            if index == 2:
                audit.append({
                    "id": "pg-pipeline-event-0002-malformed",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": ["not", "an", "object"],
                    "timestamp": "2026-02-02T00:00:00Z",
                })
                continue
            audit.append({
                "id": f"pg-pipeline-event-{index:04d}-1",
                "entity_id": entity_id,
                "action": "APPLICATION_PIPELINE_STATUS",
                "payload": {"status": "READY", "attribution": "USER_REPORTED",
                            "sequence": 1},
                "timestamp": timestamp,
            })
            if index == 0:
                # Higher numeric sequence wins even with an earlier timestamp.
                audit.append({
                    "id": "pg-pipeline-event-0000-2",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": "INTERVIEW",
                                "attribution": "USER_REPORTED", "sequence": 2},
                    "timestamp": "2026-01-01T00:00:00Z",
                })
            elif index == 1:
                # Non-numeric sequences are ignored for ordering.
                audit.append({
                    "id": "pg-pipeline-event-0001-2",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": "SAVED",
                                "attribution": "USER_REPORTED",
                                "sequence": "99"},
                    "timestamp": "2026-02-03T00:00:00Z",
                })
                audit.append({
                    "id": "pg-pipeline-event-0001-3",
                    "entity_id": entity_id,
                    "action": "APPLICATION_PIPELINE_STATUS",
                    "payload": {"status": "NOT_A_PIPELINE_STATUS",
                                "attribution": "USER_REPORTED", "sequence": 2},
                    "timestamp": "2026-02-04T00:00:00Z",
                })
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="pg-pipeline-company", name="Synthetic PG Pipeline Scale Co",
                domain="pg-pipeline.example.invalid"))
            connection.execute(m.jobs.insert(), jobs)
            connection.execute(m.routes.insert(), routes)
            connection.execute(m.applications.insert(), applications)
            connection.execute(m.audit.insert(), audit)

    def test_jobs_status_filter_batches_application_and_audit_reads_on_postgresql(self):
        self._seed()
        statements = []

        def capture(_connection, _cursor, statement, parameters, _context, _many):
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                statements.append((statement, parameters))

        event.listen(self.store.engine, "before_cursor_execute", capture)
        try:
            started = time.perf_counter()
            ready = self.store.jobs(
                profile_id="fixture", application_pipeline_status="READY",
                sort="title", limit=40)
            elapsed = time.perf_counter() - started
            untracked = self.store.jobs(
                profile_id="fixture", application_pipeline_status="NOT_TRACKED",
                sort="title", limit=10)
            interview = self.store.jobs(
                profile_id="fixture", application_pipeline_status="INTERVIEW",
                sort="title", limit=10)
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture)
        second_page = self.store.jobs(
            profile_id="fixture", application_pipeline_status="READY",
            sort="title", limit=40, offset=40)
        self.assertEqual(
            [row["title"] for row in ready],
            [f"PG Pipeline Scale Role {index:04d}" for index in range(3, 43)],
        )
        self.assertEqual(
            [row["title"] for row in second_page],
            [f"PG Pipeline Scale Role {index:04d}" for index in range(43, 83)],
        )
        self.assertEqual(
            [row["title"] for row in untracked],
            ["PG Pipeline Scale Role 0001", "PG Pipeline Scale Role 0002"],
        )
        self.assertEqual(
            [row["title"] for row in interview],
            ["PG Pipeline Scale Role 0000"],
        )

        measured = []
        with self.store.engine.begin() as connection:
            connection.exec_driver_sql("SET LOCAL work_mem = '4MB'")
            connection.exec_driver_sql("SET LOCAL max_parallel_workers_per_gather = 0")
            connection.exec_driver_sql("SET LOCAL jit = off")
            for statement, parameters in statements:
                params = parameters if isinstance(parameters, Mapping) else tuple(parameters)
                returned = connection.exec_driver_sql(
                    f"SELECT COUNT(*) FROM ({statement}) AS measured", params
                ).scalar_one()
                measured.append((statement, parameters, returned))
        application_queries = [
            item for item in measured if "from applications" in item[0].lower()
        ]
        audit_queries = [
            item for item in measured if "from audit_events" in item[0].lower()
        ]

        def values(parameters):
            return list(parameters.values()) if isinstance(parameters, Mapping) else list(parameters)

        self.assertGreaterEqual(len(application_queries), 3)
        self.assertTrue(all("limit" in statement.lower()
                            for statement, _, _ in application_queries))
        self.assertTrue(audit_queries)
        self.assertLessEqual(max(returned for _, _, returned in measured), 500)
        self.assertLessEqual(
            max(len(values(params)) for _, params, _ in measured), 600)
        print(
            "pipeline-status-postgres:",
            f"ready={len(ready)} elapsed={elapsed:.4f}s",
            f"application_queries={len(application_queries)}",
            f"audit_queries={len(audit_queries)}",
            f"max_rows={max(returned for _, _, returned in measured)}",
        )


if __name__ == "__main__":
    unittest.main()
