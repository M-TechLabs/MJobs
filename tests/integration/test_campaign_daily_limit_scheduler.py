"""Synthetic SQLite proof that saved-search campaigns enforce daily limits."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading
import unittest

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE


class CampaignDailyLimitSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-daily-limit-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'campaign-daily.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Fixture",
            "email": "other@example.test",
        })
        self.source_a = configure_source(
            self.store, "campaign-daily-source-a", poll_interval=300, jitter_seconds=0,
        )
        self.source_b = configure_source(
            self.store, "campaign-daily-source-b", poll_interval=300, jitter_seconds=0,
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).values(
                last_attempt="2026-10-08T11:55:00+00:00", jitter_seconds=0,
            ))
        self.at = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _save_search(self, search_id, *, profile_id="fixture", source_ids=None,
                     limits=None, interval_seconds=300):
        data = {
            "id": search_id,
            "profile_id": profile_id,
            "name": f"Campaign {search_id}",
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": list(source_ids or [self.source_a]),
            "scheduler": {"enabled": True, "interval_seconds": interval_seconds},
        }
        if limits is not None:
            data["campaign_configuration"] = {
                "automation_policy": {"allow_scheduled_discovery": True},
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "limits": limits,
            }
        return save_search_profile(self.store, data)

    def _operations(self):
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings()
            return [dict(row) for row in rows]

    def _complete_discoveries(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            ).values(state="COMPLETED"))

    def _skipped_reasons(self, result):
        return {
            (row.get("search_profile_id"), row["reason"])
            for row in result["skipped"]
        }

    def test_campaign_daily_limit_allows_one_then_denies_and_rolls_after_24_hours(self):
        self._save_search("daily-one", limits={"daily": 1})
        # Campaign daily=1 is stricter than the global daily=5 allowance.
        first = schedule_due_search_profiles(
            self.store, self.at, global_limits={"daily": 5},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in first["scheduled"]],
            ["daily-one"],
        )
        self._complete_discoveries()

        same_day = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6), global_limits={"daily": 5},
        )
        self.assertEqual(same_day["scheduled"], [])
        self.assertIn(
            ("daily-one", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(same_day),
        )

        # Crossing UTC midnight is not a rollover: the window is a rolling
        # 24-hour duration, not an inferred calendar-day boundary.
        next_utc_day = schedule_due_search_profiles(
            self.store,
            datetime(2026, 10, 9, 0, 0, 1, tzinfo=timezone.utc),
            global_limits={"daily": 5},
        )
        self.assertEqual(next_utc_day["scheduled"], [])
        self.assertIn(
            ("daily-one", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(next_utc_day),
        )
        self.assertEqual(len(self._operations()), 1)

        rolled = schedule_due_search_profiles(
            self.store, self.at + timedelta(days=1), global_limits={"daily": 5},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in rolled["scheduled"]],
            ["daily-one"],
        )
        self.assertEqual(len(self._operations()), 2)

    def test_campaign_daily_limit_is_independent_across_career_profiles(self):
        self._save_search(
            "fixture-daily", profile_id="fixture",
            source_ids=[self.source_a], limits={"daily": 1},
        )
        self._save_search(
            "other-daily", profile_id="other",
            source_ids=[self.source_b], limits={"daily": 1},
        )

        first = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(
            {row["search_profile_id"] for row in first["scheduled"]},
            {"fixture-daily", "other-daily"},
        )
        self._complete_discoveries()

        second = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6),
        )
        self.assertEqual(second["scheduled"], [])
        self.assertEqual(self._skipped_reasons(second), {
            ("fixture-daily", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            ("other-daily", "CAMPAIGN_DAILY_LIMIT_REACHED"),
        })
        self.assertEqual(len(self._operations()), 2)

    def test_stricter_global_daily_limit_spans_campaigns_within_one_profile_only(self):
        self._save_search(
            "global-fixture-a", profile_id="fixture",
            source_ids=[self.source_a], limits={"daily": 5},
        )
        self._save_search(
            "global-fixture-b", profile_id="fixture",
            source_ids=[self.source_b], limits={"daily": 5},
        )
        self._save_search(
            "global-other", profile_id="other",
            source_ids=[self.source_b], limits={"daily": 5},
        )

        first = schedule_due_search_profiles(
            self.store, self.at, global_limits={"daily": 1},
        )
        self.assertEqual(
            {row["search_profile_id"] for row in first["scheduled"]},
            {"global-fixture-a", "global-other"},
        )
        self.assertIn(
            ("global-fixture-b", "GLOBAL_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(first),
        )
        self._complete_discoveries()

        second = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6), global_limits={"daily": 1},
        )
        self.assertEqual(second["scheduled"], [])
        self.assertEqual(self._skipped_reasons(second), {
            ("global-fixture-a", "GLOBAL_DAILY_LIMIT_REACHED"),
            ("global-fixture-b", "GLOBAL_DAILY_LIMIT_REACHED"),
            ("global-other", "GLOBAL_DAILY_LIMIT_REACHED"),
        })
        self.assertEqual(len(self._operations()), 2)

    def test_existing_queued_and_running_work_consumes_daily_limit(self):
        self._save_search(
            "active-daily", source_ids=[self.source_a, self.source_b],
            limits={"daily": 1},
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id="existing-queued-discovery", kind="DISCOVER", entity_id="fixture",
                params={
                    "source_id": self.source_a,
                    "profile_ids": ["fixture"],
                    "search_profile_id": "active-daily",
                },
                state="QUEUED", error=None, updated_at=self.at.isoformat(),
            ))

        queued = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(queued["scheduled"], [])
        self.assertIn(
            ("active-daily", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(queued),
        )
        self.assertEqual(len(self._operations()), 1)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "existing-queued-discovery",
            ).values(state="RUNNING"))
        running = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6),
        )
        self.assertEqual(running["scheduled"], [])
        self.assertIn(
            ("active-daily", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(running),
        )
        self.assertEqual(len(self._operations()), 1)

        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == "existing-queued-discovery",
            ).values(state="COMPLETED"))
        completed = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=12),
        )
        self.assertEqual(completed["scheduled"], [])
        self.assertIn(
            ("active-daily", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(completed),
        )
        self.assertEqual(len(self._operations()), 1)

    def test_scheduler_created_queued_and_running_work_consumes_daily_limit(self):
        self._save_search(
            "scheduled-active", source_ids=[self.source_a, self.source_b],
            limits={"daily": 1},
        )
        first = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(first["scheduled"]), 1)
        operation_id = first["scheduled"][0]["operation_id"]

        queued = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=6),
        )
        self.assertEqual(queued["scheduled"], [])
        self.assertIn(
            ("scheduled-active", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(queued),
        )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(state="RUNNING"))
        running = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=12),
        )
        self.assertEqual(running["scheduled"], [])
        self.assertIn(
            ("scheduled-active", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(running),
        )
        self.assertEqual(len(self._operations()), 1)

    def test_concurrent_scheduler_ticks_admit_only_one_campaign_run(self):
        self._save_search(
            "concurrent-daily", source_ids=[self.source_a, self.source_b],
            limits={"daily": 1},
        )
        stores = [Store(self.store.url), Store(self.store.url)]
        for store in stores:
            store.bind_workspace_mode("FIXTURE")
        barrier = threading.Barrier(2)

        def tick(store):
            barrier.wait(timeout=5)
            return schedule_due_search_profiles(store, self.at)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result(timeout=15)
                           for future in [pool.submit(tick, store) for store in stores]]
        finally:
            for store in stores:
                store.engine.dispose()

        scheduled = [row for result in results for row in result["scheduled"]]
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(len(self._operations()), 1)
        reasons = [row["reason"] for result in results for row in result["skipped"]]
        self.assertTrue(any("LIMIT_REACHED" in reason for reason in reasons), reasons)


if __name__ == "__main__":
    unittest.main()
