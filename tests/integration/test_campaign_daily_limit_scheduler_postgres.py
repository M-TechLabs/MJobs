"""Source-only PostgreSQL witness for serialized campaign discovery caps.

The PostgreSQL body requires an explicitly disposable loopback mjobs_test
database and is skipped with NOT_RUN unless MJOBS_TEST_POSTGRES_URL is set.
It uses the real scheduler transaction and an isolated schema; no production
hooks or sleep-based race ordering are added.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, select, text, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_lever_form_review_flow import _disposable_postgres_url
from tests.integration.test_spine import PROFILE


POSTGRES_URL = os.environ.get("MJOBS_TEST_POSTGRES_URL")
PROFILE_ID = "fixture"
SEARCH_A = "campaign-pg-a"
SEARCH_B = "campaign-pg-b"
SOURCE_A = "campaign-pg-source-a"
SOURCE_B = "campaign-pg-source-b"
TICK_APP_A = "mjobs-campaign-cap-pg-a"
TICK_APP_B = "mjobs-campaign-cap-pg-b"
TICK_AT = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)


@unittest.skipUnless(
    POSTGRES_URL,
    "NOT_RUN: disposable loopback MJOBS_TEST_POSTGRES_URL absent",
)
class CampaignDailyLimitSchedulerPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = _disposable_postgres_url(POSTGRES_URL)
        self.url = url
        self.schema = "mjobs_campaign_cap_pg_" + uuid4().hex
        self.admin = create_engine(url, connect_args={"connect_timeout": 5})
        self.addCleanup(self.cleanup_schema)
        with self.admin.begin() as connection:
            connection.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        self.database_url = self._scoped_url("mjobs-campaign-cap-pg-setup")
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": self.database_url}):
            command.upgrade(Config("alembic.ini"), "head")
        self.store = Store(self.database_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.source_a = configure_source(
            self.store, SOURCE_A, poll_interval=300, jitter_seconds=0,
        )
        self.source_b = configure_source(
            self.store, SOURCE_B, poll_interval=300, jitter_seconds=0,
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id.in_([self.source_a, self.source_b]),
            ).values(
                last_attempt="2026-10-08T11:55:00+00:00", jitter_seconds=0,
            ))
        self.at = TICK_AT

    def cleanup_schema(self):
        try:
            prefix = "mjobs_campaign_cap_pg_"
            if (not self.schema.startswith(prefix)
                    or len(self.schema) != len(prefix) + 32
                    or any(c not in "0123456789abcdef" for c in self.schema[len(prefix):])):
                raise ValueError("Unexpected disposable schema identifier")
            with self.admin.begin() as connection:
                connection.execute(
                    text('DROP SCHEMA IF EXISTS "' + self.schema + '" CASCADE'),
                )
        finally:
            self.admin.dispose()

    def _scoped_url(self, application_name):
        return self.url.update_query_dict({
            "options": (
                "-csearch_path=" + self.schema
                + " -capplication_name=" + application_name
                + " -clock_timeout=10000 -cstatement_timeout=30000"
            ),
        }).render_as_string(hide_password=False)

    def _store(self, application_name):
        store = Store(self._scoped_url(application_name))
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("FIXTURE")
        return store

    def _save_campaign(self, search_id, source_id, *, limits=None):
        return save_search_profile(self.store, {
            "id": search_id,
            "profile_id": PROFILE_ID,
            "name": f"Campaign {search_id}",
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [source_id],
            "scheduler": {"enabled": True, "interval_seconds": 300},
            "campaign_configuration": {
                "automation_policy": {"allow_scheduled_discovery": True},
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "limits": limits if limits is not None else {"daily": 5},
            },
        })

    def _operations(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings()
            return [dict(row) for row in rows]

    def _receipts(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.audit).where(
                m.audit.c.action == "SEARCH_PROFILE_SCHEDULE_ENQUEUED",
            ).order_by(m.audit.c.timestamp, m.audit.c.id)).mappings()
            return [dict(row) for row in rows]

    def _skipped_reasons(self, result):
        return {
            (row.get("search_profile_id"), row["reason"])
            for row in result["skipped"]
        }

    def _wait_for_blocked_ticks(self, fence_pid, expected, *, timeout=8.0):
        # Observe the real PostgreSQL lock waits behind the explicit profile-row
        # fence. Bounded observation replaces any assumed scheduling or fixed
        # sleep before releasing the fence.
        deadline = time.monotonic() + timeout
        statement = text(
            "SELECT application_name, wait_event_type, pg_blocking_pids(pid) AS blockers "
            "FROM pg_stat_activity "
            "WHERE datname = current_database() AND state = 'active' "
            "AND wait_event_type = 'Lock'",
        )
        with self.admin.connect() as observer:
            while time.monotonic() < deadline:
                rows = observer.execute(statement).mappings().all()
                waiting = {
                    row["application_name"]
                    for row in rows
                    if fence_pid in (row["blockers"] or ())
                }
                if expected <= waiting:
                    return
                time.sleep(0.01)
        self.fail(
            "PostgreSQL tick sessions did not wait on the profile row fence: "
            f"expected={sorted(expected)}",
        )

    def test_row_fenced_ticks_serialize_and_observe_first_receipt(self):
        self._save_campaign(SEARCH_A, self.source_a)
        self._save_campaign(SEARCH_B, self.source_b)
        self.assertEqual(self._operations(), [])
        self.assertEqual(self._receipts(), [])
        tick_a = self._store(TICK_APP_A)
        tick_b = self._store(TICK_APP_B)

        executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="campaign-cap-pg")
        try:
            fence = self.store.engine.connect()
            transaction = fence.begin()
            try:
                fence.execute(select(m.profiles.c.id).where(
                    m.profiles.c.id == PROFILE_ID,
                ).with_for_update()).scalar_one()
                fence_pid = fence.execute(text("SELECT pg_backend_pid()")).scalar_one()
                future_a = executor.submit(
                    schedule_due_search_profiles, tick_a, self.at,
                    global_limits={"daily": 1},
                )
                self._wait_for_blocked_ticks(fence_pid, {TICK_APP_A})
                future_b = executor.submit(
                    schedule_due_search_profiles, tick_b, self.at,
                    global_limits={"daily": 1},
                )
                self._wait_for_blocked_ticks(fence_pid, {TICK_APP_A, TICK_APP_B})
                self.assertFalse(future_a.done())
                self.assertFalse(future_b.done())
                transaction.rollback()
            finally:
                if transaction.is_active:
                    transaction.rollback()
                fence.close()
            result_a = future_a.result(timeout=20)
            result_b = future_b.result(timeout=20)
        finally:
            executor.shutdown(wait=True)

        self.assertEqual(
            [(row["search_profile_id"], row["source_id"])
             for row in result_a["scheduled"]],
            [(SEARCH_A, self.source_a)],
        )
        self.assertEqual(result_b["scheduled"], [])
        self.assertEqual(
            self._skipped_reasons(result_a),
            {(SEARCH_B, "GLOBAL_DAILY_LIMIT_REACHED")},
        )
        self.assertEqual(
            self._skipped_reasons(result_b),
            {
                (SEARCH_A, "PROFILE_NOT_DUE"),
                (SEARCH_B, "GLOBAL_DAILY_LIMIT_REACHED"),
            },
        )

        operations = self._operations()
        self.assertEqual(len(operations), 1)
        operation = operations[0]
        self.assertEqual(operation["kind"], "DISCOVER")
        self.assertEqual(operation["entity_id"], PROFILE_ID)
        self.assertEqual(operation["state"], "QUEUED")
        params = operation["params"]
        self.assertEqual(params["source_id"], self.source_a)
        self.assertEqual(params["profile_ids"], [PROFILE_ID])
        self.assertEqual(params["search_profile_id"], SEARCH_A)
        self.assertEqual(params["scheduled_for"], self.at.isoformat())
        self.assertEqual(params["scheduler"], "saved-search-v1")
        self.assertEqual(params["campaign_snapshot"]["id"], SEARCH_A)
        self.assertEqual(params["campaign_snapshot"]["source_ids"], [self.source_a])

        receipts = self._receipts()
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt["action"], "SEARCH_PROFILE_SCHEDULE_ENQUEUED")
        self.assertEqual(receipt["entity_id"], SEARCH_A)
        self.assertEqual(receipt["payload"], {
            "profile_id": PROFILE_ID,
            "source_id": self.source_a,
            "scheduled_for": self.at.isoformat(),
            "campaign": True,
        })

        # The durable receipt remains authoritative after the active operation
        # is gone: a later tick must still deny both campaigns on the profile.
        with self.store.engine.begin() as connection:
            connection.execute(delete(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            ))
        self.assertEqual(self._operations(), [])
        receipt_only = schedule_due_search_profiles(
            tick_a, self.at + timedelta(minutes=6), global_limits={"daily": 1},
        )
        self.assertEqual(receipt_only["scheduled"], [])
        self.assertEqual(
            self._skipped_reasons(receipt_only),
            {
                (SEARCH_A, "GLOBAL_DAILY_LIMIT_REACHED"),
                (SEARCH_B, "GLOBAL_DAILY_LIMIT_REACHED"),
            },
        )
        self.assertEqual(self._operations(), [])
        self.assertEqual(len(self._receipts()), 1)

    def test_no_global_cap_admits_each_separate_source_campaign(self):
        self._save_campaign(SEARCH_A, self.source_a, limits={"daily": 5})
        self._save_campaign(SEARCH_B, self.source_b, limits={"daily": 5})

        result = schedule_due_search_profiles(self.store, self.at)

        self.assertEqual(
            [(row["search_profile_id"], row["source_id"])
             for row in result["scheduled"]],
            [(SEARCH_A, self.source_a), (SEARCH_B, self.source_b)],
        )
        self.assertEqual(result["skipped"], [])
        operations = self._operations()
        self.assertEqual(len(operations), 2)
        self.assertEqual(
            {(row["params"]["search_profile_id"], row["params"]["source_id"],
              row["entity_id"]) for row in operations},
            {
                (SEARCH_A, self.source_a, PROFILE_ID),
                (SEARCH_B, self.source_b, PROFILE_ID),
            },
        )
        receipts = self._receipts()
        self.assertEqual(len(receipts), 2)
        self.assertEqual(
            {(row["entity_id"], row["payload"]["profile_id"],
              row["payload"]["source_id"], row["payload"]["scheduled_for"],
              row["payload"]["campaign"]) for row in receipts},
            {
                (SEARCH_A, PROFILE_ID, self.source_a, self.at.isoformat(), True),
                (SEARCH_B, PROFILE_ID, self.source_b, self.at.isoformat(), True),
            },
        )


if __name__ == "__main__":
    unittest.main()
