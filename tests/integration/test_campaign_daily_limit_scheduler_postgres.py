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

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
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


def _scoped_postgres_url(base, schema, application_name):
    scoped = base.update_query_dict({
        "options": (
            "-csearch_path=" + schema
            + " -clock_timeout=10000 -cstatement_timeout=30000"
        ),
    })
    return scoped.update_query_dict({"application_name": application_name})


def _blocker_chain_reaches_fence(worker_pid, fence_pid, blockers_by_pid, *,
                                 max_depth=8, max_nodes=32):
    """Follow bounded pg_blocking_pids edges from a worker to the exact fence."""
    if worker_pid == fence_pid or max_depth < 1 or max_nodes < 2:
        return False
    frontier = [worker_pid]
    seen = {worker_pid}
    for _ in range(max_depth):
        next_frontier = []
        for pid in frontier:
            for blocker in blockers_by_pid.get(pid, ()):
                if blocker == fence_pid:
                    return True
                if blocker in seen:
                    continue
                if len(seen) >= max_nodes:
                    return False
                seen.add(blocker)
                next_frontier.append(blocker)
        if not next_frontier:
            return False
        frontier = next_frontier
    return False


@unittest.skipUnless(
    POSTGRES_URL,
    "NOT_RUN: disposable loopback MJOBS_TEST_POSTGRES_URL absent",
)
class CampaignDailyLimitSchedulerPostgreSQLTests(unittest.TestCase):
    def setUp(self):
        url = disposable_url(POSTGRES_URL)
        self.url = url
        self.schema = "mjobs_campaign_cap_pg_" + uuid4().hex
        self.admin = create_engine(
            url, connect_args={"connect_timeout": 5}, hide_parameters=True,
        )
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
        return _scoped_postgres_url(
            self.url, self.schema, application_name,
        ).render_as_string(hide_password=False)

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

    def _wait_for_fenced_ticks(self, fence_pid, expected, *, timeout=8.0):
        # Observe the real PostgreSQL lock waits behind the explicit profile-row
        # fence. AUTOCOMMIT keeps each query on a fresh snapshot; worker PIDs
        # are followed through any bounded soft-blocker chain to the fence.
        deadline = time.monotonic() + timeout
        statement = text(
            "SELECT pid, application_name, state, "
            "pg_blocking_pids(pid) AS blockers "
            "FROM pg_stat_activity WHERE datname = current_database()",
        )
        with self.admin.connect().execution_options(
            isolation_level="AUTOCOMMIT",
        ) as observer:
            while time.monotonic() < deadline:
                rows = observer.execute(statement).mappings().all()
                blockers_by_pid = {
                    row["pid"]: tuple(row["blockers"] or ())
                    for row in rows
                }
                active_workers = {
                    row["application_name"]: row["pid"]
                    for row in rows
                    if row["application_name"] in expected
                    and row["state"] == "active"
                }
                if expected <= set(active_workers) and all(
                    _blocker_chain_reaches_fence(
                        active_workers[name], fence_pid, blockers_by_pid,
                    )
                    for name in expected
                ):
                    return active_workers
                time.sleep(0.01)
        self.fail(
            "PostgreSQL tick sessions did not wait on the profile row fence: "
            f"expected={sorted(expected)}",
        )

    def test_row_fenced_ticks_serialize_and_observe_first_receipt(self):
        self._save_campaign(SEARCH_A, self.source_a)
        self._save_campaign(SEARCH_B, self.source_b)
        self.assertNotEqual(self.source_a, self.source_b)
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
                first_pids = self._wait_for_fenced_ticks(fence_pid, {TICK_APP_A})
                self.assertEqual(set(first_pids), {TICK_APP_A})
                self.assertNotEqual(first_pids[TICK_APP_A], fence_pid)
                future_b = executor.submit(
                    schedule_due_search_profiles, tick_b, self.at,
                    global_limits={"daily": 1},
                )
                worker_pids = self._wait_for_fenced_ticks(
                    fence_pid, {TICK_APP_A, TICK_APP_B},
                )
                self.assertEqual(set(worker_pids), {TICK_APP_A, TICK_APP_B})
                self.assertEqual(worker_pids[TICK_APP_A], first_pids[TICK_APP_A])
                self.assertNotEqual(worker_pids[TICK_APP_A], worker_pids[TICK_APP_B])
                self.assertNotIn(fence_pid, worker_pids.values())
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

        results = {TICK_APP_A: result_a, TICK_APP_B: result_b}
        winners = [name for name, result in results.items() if result["scheduled"]]
        self.assertEqual(len(winners), 1)
        winner_name = winners[0]
        loser_name = TICK_APP_B if winner_name == TICK_APP_A else TICK_APP_A
        winner_result = results[winner_name]
        loser_result = results[loser_name]

        # Candidate ordering is deterministic, so whichever tick wins the row
        # fence admits campaign A; the other tick observes A's durable receipt
        # after serialization and denies the distinct-source campaign B on the cap.
        self.assertEqual(
            [(row["search_profile_id"], row["source_id"])
             for row in winner_result["scheduled"]],
            [(SEARCH_A, self.source_a)],
        )
        self.assertEqual(loser_result["scheduled"], [])
        self.assertEqual(
            self._skipped_reasons(winner_result),
            {(SEARCH_B, "GLOBAL_DAILY_LIMIT_REACHED")},
        )
        self.assertEqual(
            self._skipped_reasons(loser_result),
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


class CampaignDailyLimitFixtureSafetyTests(unittest.TestCase):
    def test_scoped_url_preserves_pinned_loopback_and_refuses_overrides(self):
        schema = "mjobs_campaign_cap_pg_" + "a" * 32
        application_name = "mjobs-campaign-cap-pg-test"
        for host, expected in (
            ("localhost", "127.0.0.1"),
            ("127.0.0.1", "127.0.0.1"),
            ("[::1]", "::1"),
        ):
            with self.subTest(host=host):
                base = disposable_url(
                    f"postgresql://mjobs@{host}/mjobs_test", env={},
                )
                self.assertEqual(
                    (base.host, base.port, base.query.get("hostaddr")),
                    (expected, 5432, expected),
                )
                scoped = _scoped_postgres_url(base, schema, application_name)
                self.assertEqual(
                    (scoped.host, scoped.port, scoped.query.get("hostaddr")),
                    (expected, 5432, expected),
                )
                self.assertEqual(
                    scoped.query.get("application_name"), application_name,
                )
                self.assertIn(
                    "-csearch_path=" + schema, scoped.query.get("options", ""),
                )
        explicit = disposable_url(
            "postgresql://mjobs@127.0.0.1:6543/mjobs_test", env={},
        )
        scoped_explicit = _scoped_postgres_url(
            explicit, schema, application_name,
        )
        self.assertEqual(scoped_explicit.port, 6543)
        self.assertEqual(scoped_explicit.query.get("hostaddr"), "127.0.0.1")
        for name in (
            "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGSERVICE",
            "PGSERVICEFILE", "PGOPTIONS",
        ):
            with self.subTest(override=name), patch.dict(
                os.environ, {name: "synthetic-override"}, clear=True,
            ):
                with self.assertRaisesRegex(
                    ValueError, "Inherited PostgreSQL endpoint/options overrides",
                ):
                    disposable_url("postgresql+psycopg://mjobs@localhost/mjobs_test")


class CampaignDailyLimitBlockerChainTests(unittest.TestCase):
    def test_soft_blocker_chain_to_exact_fence_is_bounded(self):
        fence, first, second = 101, 202, 303
        direct = {first: (fence,), second: (first,)}
        self.assertTrue(_blocker_chain_reaches_fence(first, fence, direct))
        self.assertTrue(_blocker_chain_reaches_fence(second, fence, direct))
        self.assertFalse(
            _blocker_chain_reaches_fence(second, fence, direct, max_depth=1),
        )
        cycle = {first: (second,), second: (first,)}
        self.assertFalse(_blocker_chain_reaches_fence(second, fence, cycle))
        self.assertFalse(_blocker_chain_reaches_fence(fence, fence, direct))


if __name__ == "__main__":
    unittest.main()
