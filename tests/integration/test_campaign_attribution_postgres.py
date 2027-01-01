"""Campaign scoring and terminal attribution on a dedicated disposable PostgreSQL fixture.

The scheduler and worker use the same isolated schema and the existing synthetic
source transport. No application database URL is used as a fallback.
"""
from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.schema import CreateSchema, DropSchema

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery import matching
from services.matching.saved_search_results import read_latest_captured_results
from tests.integration import test_campaign_discovery_lineage as lineage
from tests.integration.test_campaign_daily_limit_scheduler_postgres import _scoped_postgres_url
from tests.integration.test_spine import PROFILE
from workers import tasks


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")


@unittest.skipUnless(POSTGRES_URL, "NOT_RUN: disposable loopback MJOBS_TEST_POSTGRES_URL absent")
class CampaignAttributionPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        base = disposable_url(POSTGRES_URL)
        schema = "mjobs_campaign_attribution_" + uuid4().hex
        admin = create_engine(base, connect_args={"connect_timeout": 5}, hide_parameters=True)
        self.addCleanup(admin.dispose)
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))

        def drop_owned_schema():
            with admin.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))

        self.addCleanup(drop_owned_schema)
        url = _scoped_postgres_url(base, schema, "mjobs-campaign-attribution").render_as_string(
            hide_password=False,
        )
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
            command.upgrade(Config("alembic.ini"), "head")
        self.store = Store(url)
        self.addCleanup(self.store.engine.dispose)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.dialect.name, "postgresql")
            self.assertEqual(connection.scalar(text("SELECT current_schema()")), schema)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))

        # Reuse only the campaign driver. Its default setUp creates SQLite.
        directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-pg-")
        self.addCleanup(directory.cleanup)
        self.case = lineage.CampaignDiscoveryLineageTests()
        self.case.store = self.store
        self.case.root = Path(directory.name)
        self.case.at = datetime(2026, 12, 14, 18, tzinfo=timezone.utc)

    def _matches(self, connection):
        rows = connection.execute(select(
            m.matches.c.job_id, m.matches.c.profile_version, m.matches.c.score,
            m.matches.c.missing, m.matches.c.components,
        ).where(m.matches.c.profile_id == "fixture").order_by(m.matches.c.job_id.collate("C"))).mappings()
        return [dict(row) for row in rows]

    def test_worker_persists_the_postgres_clock_timestamp_and_scored_jobs_once(self):
        read_time = matching._evaluation_time
        instants = []
        statements = []

        def observe_clock(connection):
            self.assertEqual(connection.dialect.name, "postgresql")

            def observe(conn, cursor, statement, parameters, context, executemany):
                statements.append(statement.lower())

            event.listen(connection, "before_cursor_execute", observe)
            try:
                instant = read_time(connection)
            finally:
                event.remove(connection, "before_cursor_execute", observe)
            self.assertIsInstance(instant, datetime)
            self.assertIsNotNone(instant.utcoffset())
            instants.append(instant.astimezone(timezone.utc).isoformat())
            return instant

        with patch.object(matching, "_evaluation_time", side_effect=observe_clock):
            operation_id, queued, outcome = self.case.run_checkpointed_campaign()
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertEqual(sum("clock_timestamp()" in sql for sql in statements), 1)
        run, = self.case.audit_payloads("fixture", "SEARCH_RUN_COMPLETED")
        self.assertEqual(run["run_id"], f"{operation_id}:1")
        receipt = read_latest_captured_results(self.store, "fixture", "campaign-search")
        self.assertIsNotNone(receipt)
        self.assertEqual(instants, [receipt["evaluated_at"]])
        self.assertEqual(receipt["request_id"], identity("campaign-match-run", run["run_id"]))
        self.assertEqual(receipt["context"]["profile_version"], queued["profile_version"])
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 1)
        with self.store.engine.connect() as connection:
            matches = self._matches(connection)
        self.assertTrue(matches)
        self.assertEqual(
            [{key: row[key] for key in ("job_id", "score", "missing", "components")}
             for row in receipt["results"]],
            [{key: row[key] for key in ("job_id", "score", "missing", "components")}
             for row in matches],
        )

    def test_same_attempt_scope_change_blocks_attribution(self):
        self.case.test_finalization_refuses_changed_campaign_inputs_under_the_same_attempt()
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)

    def test_input_changed_by_another_writer_inside_finalization_rejects_the_batch(self):
        persist = tasks._persist_campaign_evaluation
        changed = []

        def change_job(store, connection, run, evaluation):
            self.assertTrue(connection.in_transaction())
            job_id = evaluation["results"][-1]["job_id"]
            with self.store.engine.begin() as writer:
                self.assertNotEqual(writer.scalar(text("SELECT pg_backend_pid()")),
                                    connection.scalar(text("SELECT pg_backend_pid()")))
                self.assertEqual(writer.execute(update(m.jobs).where(m.jobs.c.id == job_id)
                                                .values(description="Concurrent edit")).rowcount, 1)
            changed.append(job_id)
            persist(store, connection, run, evaluation)

        with patch.object(tasks, "_persist_campaign_evaluation", side_effect=change_job):
            _, _, outcome = self.case.run_checkpointed_campaign()
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertEqual(len(changed), 1)
        self.assertEqual(len(self.case.audit_payloads("fixture", "SEARCH_RUN_COMPLETED")), 1)
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)

    def test_replacement_writer_retains_the_live_attempt_and_checkpoint(self):
        self.case.test_campaign_capture_never_acknowledges_a_newer_attempt()
        with self.store.engine.connect() as connection:
            state, attempt = connection.execute(select(
                m.operations.c.state, m.operations.c.attempt_count,
            ).where(m.operations.c.kind == "DISCOVER")).one()
        self.assertEqual((state, attempt), ("RUNNING", 2))
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)

    def test_terminal_rollback_preserves_the_independently_committed_matches(self):
        committed = []
        write_history = tasks.record_search_history

        def fail_after_history(store, run, *, connection):
            write_history(store, run, connection=connection)
            operation_id, attempt = run["run_id"].rsplit(":", 1)
            operation_state = select(m.operations.c.state).where(
                m.operations.c.id == operation_id, m.operations.c.attempt_count == int(attempt),
            )
            self.assertEqual(connection.scalar(operation_state), "COMPLETED")
            self.assertEqual(connection.scalar(select(m.audit.c.payload).where(
                m.audit.c.action == "SEARCH_RUN_COMPLETED"))["run_id"], run["run_id"])
            self.assertEqual(connection.scalar(select(m.selected_search_match_snapshots.c.request_id)),
                             identity("campaign-match-run", run["run_id"]))
            self.assertIsNotNone(connection.scalar(select(m.selected_search_match_results.c.id)))
            with self.store.engine.connect() as observer:
                self.assertEqual(observer.scalar(operation_state), "RUNNING")
                committed.extend(self._matches(observer))
                self.assertTrue(committed)
                self.assertTrue(all(row["score"] is not None for row in committed))
                self.assertIsNone(observer.scalar(select(m.selected_search_match_snapshots.c.id)))
                self.assertIsNone(observer.scalar(select(m.audit.c.id).where(
                    m.audit.c.action == "SEARCH_RUN_COMPLETED")))
            raise RuntimeError("synthetic terminal rollback")

        with patch.object(tasks, "record_search_history", side_effect=fail_after_history), \
                self.assertRaisesRegex(RuntimeError, "synthetic terminal rollback"):
            self.case.run_checkpointed_campaign()
        with self.store.engine.connect() as connection:
            self.assertEqual(self._matches(connection), committed)
            operation = connection.execute(select(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings().one()
        self.assertEqual(operation["state"], "RUNNING")
        self.assertIn("resume_collection_checkpoint", operation["params"])
        self.assertEqual(self.case.audit_payloads(operation["id"], "OPERATION_ATTEMPT_FINISHED"), [])
        self.assertEqual(self.case.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)
