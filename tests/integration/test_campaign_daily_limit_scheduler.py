"""Synthetic SQLite proof that saved-search campaigns enforce daily limits."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import delete, select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.campaign_configuration import effective_campaign_limits
from services.discovery import scheduler as scheduler_module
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

    def _mutate_receipt_scheduled_for(self, search_id, value):
        with self.store.engine.begin() as connection:
            receipt = connection.execute(select(
                m.audit.c.id, m.audit.c.payload,
            ).where(
                m.audit.c.action == "SEARCH_PROFILE_SCHEDULE_ENQUEUED",
                m.audit.c.entity_id == search_id,
            )).mappings().one()
            payload = dict(receipt["payload"])
            payload["scheduled_for"] = value
            connection.execute(update(m.audit).where(
                m.audit.c.id == receipt["id"],
            ).values(payload=payload))

    def test_campaign_daily_limit_allows_one_then_denies_and_rolls_after_inclusive_24_hours(self):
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

        exact_boundary = schedule_due_search_profiles(
            self.store, self.at + timedelta(days=1), global_limits={"daily": 5},
        )
        self.assertEqual(exact_boundary["scheduled"], [])
        self.assertIn(
            ("daily-one", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(exact_boundary),
        )

        rolled = schedule_due_search_profiles(
            self.store, self.at + timedelta(days=1, seconds=1),
            global_limits={"daily": 5},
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

    def test_mutable_operation_state_timestamps_are_not_counted(self):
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
                state="COMPLETED", error=None, updated_at=self.at.isoformat(),
                completed_at=self.at.isoformat(), started_at=self.at.isoformat(),
                last_attempt_at=self.at.isoformat(),
            ))

        result = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(result["scheduled"]), 1)
        self.assertEqual(len(self._operations()), 2)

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

        with self.store.engine.begin() as connection:
            connection.execute(delete(m.operations).where(
                m.operations.c.id == operation_id,
            ))
        receipt_only = schedule_due_search_profiles(
            self.store, self.at + timedelta(minutes=18),
        )
        self.assertEqual(receipt_only["scheduled"], [])
        self.assertIn(
            ("scheduled-active", "CAMPAIGN_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(receipt_only),
        )
        self.assertEqual(len(self._operations()), 0)

    def test_malformed_naive_and_future_admission_stamps_fail_closed(self):
        for label, value in (
            ("naive", "2026-10-08T12:00:00"),
            ("malformed", "not-a-timestamp"),
            ("future", "2026-10-09T12:00:00+00:00"),
        ):
            with self.subTest(case=label):
                profile_id = f"stamp-profile-{label}"
                self.store.save_profile({
                    **PROFILE, "id": profile_id, "name": f"Stamp profile {label}",
                    "email": f"{label}@example.test",
                })
                source_a = configure_source(
                    self.store, f"stamp-source-a-{label}",
                    poll_interval=300, jitter_seconds=0,
                )
                source_b = configure_source(
                    self.store, f"stamp-source-b-{label}",
                    poll_interval=300, jitter_seconds=0,
                )
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.job_sources).where(
                        m.job_sources.c.id.in_([source_a, source_b]),
                    ).values(
                        last_attempt="2026-10-08T11:55:00+00:00", jitter_seconds=0,
                    ))
                bad_search = f"stamp-a-{label}"
                other_search = f"stamp-b-{label}"
                self._save_search(
                    bad_search, profile_id=profile_id, source_ids=[source_a],
                    limits={"daily": 5},
                )
                self._save_search(
                    other_search, profile_id=profile_id, source_ids=[source_b],
                    limits={"daily": 5},
                )
                first = schedule_due_search_profiles(
                    self.store, self.at, global_limits={"daily": 1},
                )
                self.assertEqual(
                    [row["search_profile_id"] for row in first["scheduled"]],
                    [bad_search],
                )
                self._mutate_receipt_scheduled_for(bad_search, value)
                later = schedule_due_search_profiles(
                    self.store, self.at + timedelta(minutes=6),
                    global_limits={"daily": 1},
                )
                self.assertEqual(later["scheduled"], [])
                self.assertIn(
                    (other_search, "GLOBAL_LIMIT_HISTORY_INVALID"),
                    self._skipped_reasons(later),
                )

    def test_zero_denies_all_and_above_100_global_limits_are_valid(self):
        self.assertEqual(effective_campaign_limits(
            {}, {"hourly": 0, "daily": 150},
        )["daily"], 150)
        self.assertEqual(effective_campaign_limits(
            {"daily": None}, {"daily": 0},
        )["daily"], 0)

        self._save_search("zero-daily", limits={"daily": 5})
        denied_daily = schedule_due_search_profiles(
            self.store, self.at, global_limits={"daily": 0},
        )
        self.assertEqual(denied_daily["scheduled"], [])
        self.assertIn(
            ("zero-daily", "GLOBAL_DAILY_LIMIT_REACHED"),
            self._skipped_reasons(denied_daily),
        )

        self._save_search(
            "zero-hourly", source_ids=[self.source_b], limits={"daily": 5},
        )
        denied_hourly = schedule_due_search_profiles(
            self.store, self.at, global_limits={"hourly": 0, "daily": 150},
        )
        self.assertEqual(denied_hourly["scheduled"], [])
        self.assertIn(
            ("zero-hourly", "GLOBAL_HOURLY_LIMIT_REACHED"),
            self._skipped_reasons(denied_hourly),
        )

        self._save_search(
            "large-global", source_ids=[self.source_b],
            limits={"daily": 100},
        )
        allowed = schedule_due_search_profiles(
            self.store, self.at, global_limits={"daily": 150},
        )
        self.assertIn(
            "large-global",
            {row["search_profile_id"] for row in allowed["scheduled"]},
        )

    def test_real_loop_and_tick_receive_established_global_caps(self):
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/15",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_SCHEDULER_TICK_SECONDS": "5",
            "MJOBS_SUBMISSION_HOURLY_LIMIT": "0",
            "MJOBS_SUBMISSION_DAILY_LIMIT": "150",
            "MJOBS_SUBMISSION_COMPANY_LIMIT": "7",
        }
        expected_limits = {"hourly": 0, "daily": 150, "company": 7}
        store, redis = Mock(), Mock()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(scheduler_module, "Store", return_value=store) as create_store, \
                patch.object(scheduler_module.Redis, "from_url", return_value=redis), \
                patch.object(scheduler_module, "scheduler_tick",
                             side_effect=SystemExit(0)) as tick:
            with self.assertRaises(SystemExit):
                scheduler_module.run_forever()
        create_store.assert_called_once_with(self.store.url)
        tick.assert_called_once_with(
            store, redis, interval_seconds=5, global_limits=expected_limits,
        )

        tick_store, tick_redis = object(), object()
        with patch.dict(os.environ, environment, clear=True), \
                patch.object(scheduler_module, "schedule_due_sources",
                             return_value={}) as schedule, \
                patch.object(scheduler_module, "publish_scheduler_heartbeat"):
            scheduler_module.scheduler_tick(tick_store, tick_redis, at=self.at)
        schedule.assert_called_once_with(
            tick_store, self.at, global_limits=expected_limits,
        )

        invalid_environment = {
            **environment, "MJOBS_SUBMISSION_DAILY_LIMIT": "not-a-number",
        }
        with patch.dict(os.environ, invalid_environment, clear=True), \
                patch.object(scheduler_module, "Store") as create_store, \
                patch.object(scheduler_module.Redis, "from_url") as create_redis:
            with self.assertRaises(ValueError):
                scheduler_module.run_forever()
        create_store.assert_not_called()
        create_redis.assert_not_called()

    def test_company_limit_does_not_invent_a_discovery_admission_unit(self):
        # MJ-REQ-151 defines the company cap as applications per company per
        # day; a discovery source run has no single company attribution, so
        # scheduler admission neither blocks nor invents one.
        self._save_search("company-only", limits={"company": 1})
        result = schedule_due_search_profiles(
            self.store, self.at, global_limits={"company": 0},
        )
        self.assertEqual(
            [row["search_profile_id"] for row in result["scheduled"]],
            ["company-only"],
        )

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
